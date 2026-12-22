"""Resolve duplicate revisions and generate traceable typical-floor review rows."""

import re
from collections import defaultdict
from dataclasses import dataclass, replace

from .floor_review import revision_groups, revision_keys

TYPICAL_NUMBER = re.compile(r"(?P<floor>\d+)\.(?P<suffix>\d+[A-Z]?)", re.I)


@dataclass(frozen=True)
class Pair:
    page_id: int
    number: str
    family: str
    status: str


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
    registered = set(registered)
    per_page = defaultdict(list)
    for pair in _deduplicate(pairs, pages, registered_sources):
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
            if (building, literal_floor, pair.number.casefold()) not in registered:
                yield pair, pair.number, pair.status
        if not template:
            continue
        for member in members[1:]:
            target = str(member)
            if any(other is None or building is None or other == building for other in direct[target]):
                continue
            if any(other["page_id"] != pid and (
                building is None or other["building_id"] in (None, building)
            ) for other in ranges[target]):
                continue
            for pair, label in zip(group, labels, strict=True):
                number = f'{target.zfill(len(label["floor"]))}.{label["suffix"]}'
                if (building, target, number.casefold()) not in registered:
                    yield pair, number, (
                        f'典型层展开待核：{evidence["coverage"]} 层，'
                        f'原图 {pair.number}；{pair.status}'
                    )
