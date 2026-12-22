"""Relate possible house numbers and types, retaining competing assignments."""

import re
from collections import Counter, defaultdict

from shapely import STRtree
from shapely.geometry import LineString, Point

from .database_manager import encode


def _family(candidate):
    return candidate.kind == "UNIT_TYPE" or (
        "UNIT_TYPE" in candidate.categories
        and bool(candidate.categories.intersection({"ROOM_DESCRIPTOR", "DWELLING_TYPE_WORD"}))
    )


def _label_group(number, family, source_neighbor, descriptor):
    """A short aligned stack needs independently recognizable text roles."""
    if number.hints.get("page_review") or family.hints.get("page_review"):
        return False
    x, y = number.obj.direction
    u, v = family.obj.direction
    dx, dy = (b - a for a, b in zip(number.center, family.center, strict=True))
    em = min(number.obj.size, family.obj.size)
    if (em <= 0 or x*u + y*v < 0.98 or abs(dx*x + dy*y) > em
            or not 0.4 * em <= abs(dy*x - dx*y) <= 1.8 * em):
        return False
    consecutive = (number.obj.block == family.obj.block
                   and abs(number.obj.line - family.obj.line) == 1)
    if family.kind == "UNIT_TYPE":
        return consecutive and (number.explicit or source_neighbor)
    return bool(descriptor and re.fullmatch(
        r"(?:[A-Z]{1,3}\d*[-/])?[A-Z]{0,3}\d+(?:[./-]\d+)?[A-Z]?",
        number.value, re.I,
    ))


def _label_separator(segment, number):
    """Detect an underline limited to the width and baseline of the numeric text."""
    x, y = number.obj.direction
    width = abs(x) * (number.box[2] - number.box[0]) + abs(y) * (number.box[3] - number.box[1])
    a, b = segment.coords
    along = [((px - number.center[0]) * x + (py - number.center[1]) * y) for px, py in (a, b)]
    return (0.85 * width <= segment.length <= 1.15 * width
            and abs(abs(along[1] - along[0]) - segment.length) < 0.05 * segment.length
            and abs(sum(along) / 2) <= 0.12 * width)


def save_pairs(db, page_id, entries, assignment, regions, walls, cfg):
    types = [(i, c) for i, c in entries if _family(c)]
    type_index = STRtree([Point(*c.center) for _, c in types])
    wall_index = STRtree(walls)
    boundaries = {r.key: r.state for r in regions}
    ids = [
        (i, c)
        for i, c in entries
        if c.kind == "UNIT_ID"
        or (
            "UNIT_ID" in c.categories and not _family(c)
            and (c.hints.get("neighbors") or c.hints.get("residential_context"))
        )
    ]
    occurrences = Counter(c.value.casefold() for _, c in ids)
    by_region = defaultdict(set)
    type_positions = defaultdict(list)
    for index, (j, c) in enumerate(types):
        if assignment[j]:
            by_region[assignment[j]].add(c.value.casefold())
            type_positions[assignment[j]].append(index)
    plausible = []
    for i, number in ids:
        neighbors = {text for n in number.hints.get("neighbors", []) for text in n["ids"]}
        descriptors = {text for n in number.hints.get("residential_context", [])
                       if n["kind"] in ("ROOM_DESCRIPTOR", "DWELLING_TYPE_WORD") for text in n["ids"]}
        nearby_types = type_index.query(
            Point(*number.center), predicate="dwithin", distance=cfg["link_distance_pt"]
        )
        for k in sorted(set(nearby_types) | set(type_positions[assignment[i]])):
            j, family = types[k]
            a, b = assignment[i], assignment[j]
            line = LineString([number.center, family.center])
            crossings = [walls[m] for m in wall_index.query(line) if line.crosses(walls[m])]
            evidence = {
                "same_region": a is not None and a == b,
                "wall_crossing": bool(crossings),
                "different_regions": bool(a and b and a != b),
                "source_neighbor": bool(neighbors.intersection(family.ids)),
                "same_block": number.obj.block == family.obj.block,
                "duplicate_number_on_page": occurrences[number.value.casefold()] > 1,
                "conflicting_types": len(by_region[a]) > 1,
                "legend_risk": "LEGEND" in number.categories or "LEGEND" in family.categories,
            }
            evidence["label_group"] = _label_group(
                number, family, evidence["source_neighbor"], bool(descriptors.intersection(family.ids))
            )
            evidence["distance_pt"] = round(line.length, 3)
            evidence["label_separator"] = (
                len(crossings) == 1 and evidence["label_group"]
                and "ROOM_DESCRIPTOR" in family.categories
                and _label_separator(crossings[0], number)
            )
            if (crossings and not evidence["label_separator"]) or evidence["different_regions"]:
                decision = "BLOCKED"
            elif (
                family.kind == "UNIT_TYPE"
                and a == b
                and boundaries.get(a) == "CLOSED"
                and (evidence["source_neighbor"] or evidence["same_block"])
                and not any(
                    evidence[key]
                    for key in ("duplicate_number_on_page", "conflicting_types", "legend_risk")
                )
            ):
                decision = "PROVISIONAL"
            elif evidence["label_group"] and not evidence["legend_risk"]:
                decision = "LABEL_GROUP"
            else:
                decision = "UNRESOLVED"
            plausible.append((i, j, decision, evidence))
    strong_degree = Counter()
    strong_numbers = defaultdict(set)
    values = {i: c.value.casefold() for i, c in ids}
    for i, j, status, evidence in plausible:
        if status in ("LABEL_GROUP", "PROVISIONAL") and evidence["label_group"]:
            strong_degree.update((i, j))
            strong_numbers[values[i]].add(i)
    degree = Counter()
    for i, j, status, _ in plausible:
        if status != "BLOCKED":
            degree.update((i, j))
    for i, j, decision, evidence in plausible:
        if evidence["label_group"] and decision in ("LABEL_GROUP", "PROVISIONAL") and (
            max(strong_degree[i], strong_degree[j]) > 1 or len(strong_numbers[values[i]]) > 1
        ):
            decision = "UNRESOLVED"
            evidence["competing_associations"] = True
        if not evidence["label_group"] and max(degree[i], degree[j]) > 1 and decision == "PROVISIONAL":
            decision = "UNRESOLVED"
            evidence["competing_associations"] = True
        db.execute(
            "INSERT INTO spatial_pairs VALUES (?,?,?,?,?)",
            (page_id, i, j, decision, encode(evidence)),
        )
