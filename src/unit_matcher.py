"""Relate possible house numbers and types, retaining competing assignments."""

import re
from collections import Counter, defaultdict

from shapely import STRtree
from shapely.geometry import LineString, Point

from .candidate_detector import NUMBERED_DWELLING_TYPE
from .database_manager import encode
from .room_number import ROOM_LABEL, ROOM_TAG


def _family(candidate):
    return candidate.kind == "UNIT_TYPE" or (
        "UNIT_TYPE" in candidate.categories
        and bool(candidate.categories.intersection({"ROOM_DESCRIPTOR", "DWELLING_TYPE_WORD", "ROOM_FEATURE"}))
    )


def _label_group(number, family, source_neighbor, descriptor):
    """A short aligned stack needs independently recognizable text roles."""
    if number.hints.get("page_review") or family.hints.get("page_review"):
        return False
    x, y = number.obj.direction
    u, v = family.obj.direction
    consecutive = (number.obj.block == family.obj.block
                   and abs(number.obj.line - family.obj.line) == 1)
    custom = number.hints.get("style_unit_number") and family.hints.get("style_unit_type")
    if custom and not consecutive:
        return False
    start = number.parts[0].chars[0]["origin"] if custom else number.center
    end = family.parts[0].chars[0]["origin"] if custom else family.center
    dx, dy = (b - a for a, b in zip(start, end, strict=True))
    em = min(number.obj.size, family.obj.size)
    if (em <= 0 or x*u + y*v < 0.98 or abs(dx*x + dy*y) > em
            or not 0.4 * em <= abs(dy*x - dx*y) <= 1.8 * em):
        return False
    if custom:
        return not (number.hints.get("qualified_noise") or family.hints.get("qualified_noise"))
    if family.kind == "UNIT_TYPE":
        return (consecutive and (number.explicit or source_neighbor)) or (
            source_neighbor and ROOM_LABEL.fullmatch(number.value) is not None
            and dy*x - dx*y > 0 and not number.hints.get("qualified_noise")
        )
    if NUMBERED_DWELLING_TYPE.fullmatch(family.label):
        return consecutive and descriptor and bool(ROOM_TAG.fullmatch(number.value))
    if ROOM_TAG.fullmatch(number.value) and consecutive and descriptor:
        return True
    if "ROOM_FEATURE" in family.categories:
        return False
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
    guest_types = {
        c.ids[0]: (i, c) for i, c in entries if c.hints.get("guest_room_number_text_id")
    }
    for i, c in entries:
        tag = c.hints.get("guest_room_tag")
        family = guest_types.get(tag["type_text_id"]) if tag else None
        if not family or "LEGEND" in c.categories or "LEGEND" in family[1].categories:
            continue
        j, family_label = family
        evidence = {
            "guest_room_tag": tag,
            "source_neighbor": True,
            "distance_pt": round(Point(*c.center).distance(Point(*family_label.center)), 3),
            "manual_review_reasons": ["按 GUEST ROOM 三行原文配对"],
        }
        db.execute("INSERT INTO spatial_pairs VALUES (?,?,?,?,?)",
                   (page_id, i, j, "MANUAL_REVIEW", encode(evidence)))

    swatches = {c.ids[0]: cid for cid, c in entries if c.hints.get("apartment_colour_swatch")}
    for cid, number in entries:
        if colour := number.hints.get("apartment_colour_match"):
            family = swatches.get(colour["legend_text_id"])
            if family is not None:
                evidence = {"apartment_colour_match": colour,
                            "manual_review_reasons": ["图例色块与户内卧室编号相符"]}
                db.execute("INSERT INTO spatial_pairs VALUES (?,?,?,?,?)",
                           (page_id, cid, family, "MANUAL_REVIEW", encode(evidence)))

    def native_family(candidate):
        return candidate.hints.get("image_backed_room_family") or candidate.hints.get("native_room_family")

    native_families = {c.ids[0]: cid for cid, c in entries if native_family(c)}
    for cid, c in entries:
        key = "native_room_tag" if c.hints.get("native_room_tag") else "image_backed_room_tag"
        tag = c.hints.get(key)
        family = native_families.get(tag["type_text_id"]) if tag else None
        if family is not None:
            reasons = []
            if not tag["number_floor_agrees"]:
                reasons.append("房号前缀与图示楼层不符")
            if tag.get("conflicting_types"):
                reasons.append("同一房号存在不同房型")
            status = "UNRESOLVED" if reasons else "MANUAL_REVIEW"
            if not reasons:
                reasons.append("按同组原生房号与房型配对" if key == "native_room_tag"
                               else "图像底图上的原生房号与房型标注")
            db.execute("INSERT INTO spatial_pairs VALUES (?,?,?,?,?)",
                       (page_id, cid, family, status,
                        encode({key: tag, "manual_review_reasons": reasons})))

    types = [(i, c) for i, c in entries if _family(c)
             and not c.hints.get("guest_room_number_text_id")
             and not c.hints.get("apartment_colour_swatch")
             and not c.hints.get("native_room_family_fragment")
             and not native_family(c)]
    type_index = STRtree([Point(*c.center) for _, c in types])
    wall_index = STRtree(walls)
    boundaries = {r.key: r.state for r in regions}
    ids = [
        (i, c)
        for i, c in entries
        if not c.hints.get("ffe_room_tag_required") and not c.hints.get("apartment_area_tag")
        and not c.hints.get("image_backed_room_tag")
        and not c.hints.get("native_room_tag")
        and (c.kind == "UNIT_ID" or (
            "UNIT_ID" in c.categories and not _family(c)
            and (c.hints.get("neighbors") or c.hints.get("residential_context")
                 or c.hints.get("style_unit_number"))
        ))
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
                       if n["kind"] in ("ROOM_DESCRIPTOR", "DWELLING_TYPE_WORD", "ROOM_FEATURE") for text in n["ids"]}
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
            if (evidence["label_group"] and not evidence["same_block"]
                    and ROOM_LABEL.fullmatch(number.value)):
                evidence["cross_block_room_label"] = True
            evidence["distance_pt"] = round(line.length, 3)
            evidence["label_separator"] = (
                len(crossings) == 1 and evidence["label_group"]
                and "ROOM_DESCRIPTOR" in family.categories
                and _label_separator(crossings[0], number)
            )
            dim = number.hints.get("dimension", {})
            dimension_chain = (
                not number.explicit and number.value.isdecimal()
                and dim.get("marks", 0) >= 2 and not dim.get("ambiguous_line", True)
                and bool(dim.get("aligned_text_ids")) and not evidence["same_block"]
                and not evidence["label_group"]
            )
            if dimension_chain and not crossings and not evidence["different_regions"]:
                evidence["dimension_chain"] = True
                decision = "UNRESOLVED"
            elif (crossings and not evidence["label_separator"]) or evidence["different_regions"]:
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
            elif evidence.get("cross_block_room_label"):
                decision = (
                    "UNRESOLVED" if any(evidence[key] for key in (
                        "duplicate_number_on_page", "conflicting_types", "legend_risk",
                    )) else "LABEL_GROUP"
                )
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
