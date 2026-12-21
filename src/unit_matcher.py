"""Relate possible house numbers and types, retaining competing assignments."""

from collections import Counter, defaultdict

from shapely import STRtree
from shapely.geometry import LineString, Point

from .database_manager import encode


def save_pairs(db, page_id, entries, assignment, regions, walls, cfg):
    types = [(i, c) for i, c in entries if c.kind == "UNIT_TYPE"]
    type_index = STRtree([Point(*c.center) for _, c in types])
    wall_index = STRtree(walls)
    boundaries = {r.key: r.state for r in regions}
    ids = [
        (i, c)
        for i, c in entries
        if c.kind == "UNIT_ID"
        or (
            "UNIT_ID" in c.categories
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
        nearby_types = type_index.query(
            Point(*number.center), predicate="dwithin", distance=cfg["link_distance_pt"]
        )
        for k in sorted(set(nearby_types) | set(type_positions[assignment[i]])):
            j, family = types[k]
            a, b = assignment[i], assignment[j]
            line = LineString([number.center, family.center])
            crossing = any(line.crosses(walls[m]) for m in wall_index.query(line))
            evidence = {
                "same_region": a is not None and a == b,
                "wall_crossing": crossing,
                "different_regions": bool(a and b and a != b),
                "source_neighbor": bool(neighbors.intersection(family.ids)),
                "same_block": number.obj.block == family.obj.block,
                "duplicate_number_on_page": occurrences[number.value.casefold()] > 1,
                "conflicting_types": len(by_region[a]) > 1,
                "legend_risk": "LEGEND" in number.categories or "LEGEND" in family.categories,
            }
            if crossing or evidence["different_regions"]:
                decision = "BLOCKED"
            elif (
                a == b
                and boundaries.get(a) == "CLOSED"
                and (evidence["source_neighbor"] or evidence["same_block"])
                and not any(
                    evidence[key]
                    for key in ("duplicate_number_on_page", "conflicting_types", "legend_risk")
                )
            ):
                decision = "PROVISIONAL"
            else:
                decision = "UNRESOLVED"
            plausible.append((i, j, decision, evidence))
    degree = Counter()
    for i, j, status, _ in plausible:
        if status != "BLOCKED":
            degree.update((i, j))
    for i, j, decision, evidence in plausible:
        if max(degree[i], degree[j]) > 1 and decision == "PROVISIONAL":
            decision = "UNRESOLVED"
            evidence["competing_associations"] = True
        db.execute(
            "INSERT INTO spatial_pairs VALUES (?,?,?,?,?)",
            (page_id, i, j, decision, encode(evidence)),
        )
