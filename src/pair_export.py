"""Resolve duplicate revisions and generate traceable typical-floor review rows."""

import re
from collections import defaultdict
from dataclasses import dataclass, replace

from .floor_review import is_secondary_plan, revision_groups, revision_keys
from .room_number import covered_numbers
from .unpaired_export import unit_scope


TYPICAL_NUMBER = re.compile(r"(?P<floor>\d+)\.(?P<suffix>\d+[A-Z]?)", re.I)


@dataclass(frozen=True)
class Pair:
    page_id: int
    number: str
    family: str
    status: str
    decision: str = ""


def _deduplicate(pairs, pages, registered_sources):
    by_page = {p["page_id"]: p for p in pages}
    ranks = {}
    for drawing, group in revision_groups(pages).items():
        keys = revision_keys(group)
        if keys and len(set(keys)) == len(keys) and len(group) > 1:
            for (page, _, _), key in zip(group, keys, strict=True):
                ranks[page["page_id"]] = (drawing, key, max(keys))
    confirmed_groups = {
        (ranks[page_id][0], number) for page_id, number in registered_sources if page_id in ranks
    }
    groups = defaultdict(list)
    for pair in pairs:
        page = by_page[pair.page_id]
        if page["non_plan_title"] and not (page["floor_id"] or page["floor_evidence"].get("coverage")):
            continue
        rank = ranks.get(pair.page_id)
        key = (rank[0], pair.number.casefold()) if rank else (pair.page_id, pair.number.casefold())
        if key not in confirmed_groups:
            groups[key].append(pair)
    for group in groups.values():
        chosen = max(group, key=lambda pair: ranks[pair.page_id][1]) if group[0].page_id in ranks else group[0]
        rank = ranks.get(chosen.page_id)
        if rank:
            if rank[1] == rank[2]:
                status = "按文件名选用较新修订"
            else:
                status = "仅较早修订有此配对，待核"
            others = sorted({p.family for p in group if p.family.casefold() != chosen.family.casefold()})
            if others:
                status += "，其他修订房型 " + " / ".join(others)
            chosen = replace(chosen, status=f"{chosen.status}；{status}")
        yield chosen


def _merge_repeated_pages(pairs, by_page):
    """Collapse exact label pairs across a PDF, retaining known separate scopes."""
    repeated = defaultdict(list)
    for pair in pairs:
        page = by_page[pair.page_id]
        key = (
            page.get("file_id", page["file_name"]),
            tuple(page["floor_evidence"].get("members", [])),
            pair.number.casefold(),
            pair.family.casefold(),
        )
        repeated[key].append(pair)

    for group in repeated.values():
        if len(group) == 1:
            yield group[0]
            continue
        scopes = {
            pair.page_id: (
                by_page[pair.page_id]["building_id"],
                by_page[pair.page_id]["floor_id"]
                if by_page[pair.page_id].get("floor_confidence") is not None else None,
            )
            for pair in group
        }
        buildings = {building for building, _ in scopes.values() if building is not None}
        floors = {floor for _, floor in scopes.values() if floor is not None}
        partitions = defaultdict(list)
        for pair in group:
            scope = scopes[pair.page_id] if len(buildings) > 1 or len(floors) > 1 else None
            partitions[scope].append(pair)
        for matches in partitions.values():
            chosen = max(
                matches,
                key=lambda pair: (
                    pair.decision in ("PROVISIONAL", "LABEL_GROUP"),
                    scopes[pair.page_id][1] is not None,
                    -by_page[pair.page_id]["page_number"],
                ),
            )
            pages = sorted({by_page[pair.page_id]["page_number"] for pair in matches})
            if len(pages) > 1:
                locations = "、".join(map(str, pages))
                chosen = replace(chosen, status=f"{chosen.status}；跨页合并，见第 {locations} 页")
            yield chosen


def _merge_secondary_drawings(pairs, by_page):
    """Attach matching annotations from auxiliary sheets to a unique floor-plan pair."""
    pairs = list(pairs)
    primary = defaultdict(list)
    auxiliary_sources = defaultdict(set)
    merged = set()
    for pair in pairs:
        page = by_page[pair.page_id]
        scope = unit_scope(page, pair.number)
        if scope and page.get("floor_confidence") is not None:
            building, floor, number = scope
            primary[number, pair.family.casefold()].append((pair, building, floor))

    for pair in pairs:
        page = by_page[pair.page_id]
        if not is_secondary_plan(page) or page["floor_evidence"].get("members"):
            continue
        floor = page["floor_id"] if page.get("floor_confidence") is not None else None
        if floor is None and page["floor_id"] is None:
            tag = TYPICAL_NUMBER.fullmatch(pair.number)
            floor = str(int(tag["floor"])) if tag else None
        building = page["building_id"]
        same_pair = primary[pair.number.casefold(), pair.family.casefold()]
        matches = [
            candidate for candidate, other_building, other_floor in same_pair
            if floor == other_floor and (building is None or building == other_building)
            and by_page[candidate.page_id]["file_name"] != page["file_name"]
        ]
        if len(matches) == 1:
            auxiliary_sources[matches[0]].add((page["file_name"], page["page_number"]))
            merged.add(pair)

    for pair in pairs:
        if pair in merged:
            continue
        if sources := auxiliary_sources.get(pair):
            refs = "、".join(f"{name} 第 {page} 页" for name, page in sorted(sources))
            pair = replace(pair, status=f"{pair.status}；已合并辅助图重复标注，见 {refs}")
        yield pair


def rows(pairs, pages, registered=(), registered_sources=()):
    """Return observed and derived review rows without changing the register."""
    by_page = {page["page_id"]: page for page in pages}
    direct = defaultdict(set)
    ranges = defaultdict(list)
    for page in pages:
        if page["floor_id"] is not None:
            direct[str(page["floor_id"])].add(page["building_id"])
        for member in page["floor_evidence"].get("members", []):
            ranges[str(member)].append(page)
    def has_other_plan(target, pid, building):
        if any(b is None or building is None or b == building for b in direct[target]):
            return True
        return any(p["page_id"] != pid and (building is None or p["building_id"] in (None, building))
                   for p in ranges[target])

    registered = set(registered)
    per_page = defaultdict(list)
    unique = _deduplicate(pairs, pages, registered_sources)
    unique = _merge_secondary_drawings(unique, by_page)
    for pair in _merge_repeated_pages(unique, by_page):
        per_page[pair.page_id].append(pair)
    for pid, group in per_page.items():
        page = by_page[pid]
        evidence = page["floor_evidence"]
        building = page["building_id"]
        floor = page["floor_id"]
        members = evidence.get("members", [])
        labels = [TYPICAL_NUMBER.fullmatch(pair.number) for pair in group]
        template = (
            evidence.get("coverage_source") == "PDF_TITLE"
            and len(members) > 1 and len(labels) >= 2 and all(labels)
            and all(int(label["floor"]) == members[0] for label in labels)
            and len({label["suffix"].casefold() for label in labels}) == len(labels)
            and not any("冲突" in reason for reason in page["review_reasons"])
        )
        literal_floor = str(members[0]) if template else floor
        for pair in group:
            scoped = covered_numbers(pair.number, members)
            if (scoped and evidence.get("coverage_source") == "PDF_TITLE"
                    and not any("冲突" in reason for reason in page["review_reasons"])):
                for member, number in scoped:
                    target = str(member)
                    if has_other_plan(target, pid, building):
                        continue
                    if (building, target, number.casefold()) not in registered:
                        yield pair, number, target, f'典型层展开待核：{evidence["coverage"]} 层，原图 {pair.number}；{pair.status}'
                continue
            if (building, literal_floor, pair.number.casefold()) not in registered:
                detected = floor if page.get("floor_confidence") is not None else None
                yield pair, pair.number, detected, pair.status
        if not template:
            continue
        for member in members[1:]:
            target = str(member)
            if has_other_plan(target, pid, building):
                continue
            for pair, label in zip(group, labels, strict=True):
                number = f'{target.zfill(len(label["floor"]))}.{label["suffix"]}'
                if (building, target, number.casefold()) not in registered:
                    yield pair, number, target, (
                        f'典型层展开待核：{evidence["coverage"]} 层，'
                        f'原图 {pair.number}；{pair.status}'
                    )
