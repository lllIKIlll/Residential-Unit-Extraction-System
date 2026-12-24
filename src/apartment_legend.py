"""Link numbered apartment labels to vector plan fills and their legend entries."""

import math
import re
from collections import Counter, defaultdict

from shapely import STRtree
from shapely.geometry import Polygon, box

from .candidate_detector import AREA_LABEL, Candidate
from .models import Location, TextObject
from .text_extractor import normalize, visible_lines

APARTMENT_TYPE = re.compile(r"(?P<beds>[1-9]) BED\+? APARTMENT", re.I)
BEDROOM = re.compile(r"B([1-9])", re.I)
# Small PDF export colour shifts are allowed only with corroborating bedroom labels.
MAX_RGB_DISTANCE = 30
MIN_RGB_SEPARATION = 8


def _fill_shape(path):
    """Read closed polygon rings, preserving holes in even-odd fills."""
    rings, points = [], []
    for item in path["items"]:
        if item[0] == "re" and not points:
            rings.append(box(*item[1]))
            continue
        if item[0] != "l":
            return None
        _, start, end = item
        if points and points[-1] != start:
            return None
        if not points:
            points.append(start)
        points.append(end)
        if points[0] == points[-1]:
            if len(points) < 4:
                return None
            ring = Polygon(points)
            if not ring.is_valid:
                return None
            rings.append(ring)
            points = []
    if points or not rings or (len(rings) > 1 and not path.get("even_odd")):
        return None
    filled = rings[0]
    for ring in rings[1:]:
        filled = filled.symmetric_difference(ring)
    return filled if not filled.is_empty else None


def _swatches(candidates, fills):
    """Require multiple distinct, aligned coloured rectangles beside apartment types."""
    swatches = []
    for label in candidates:
        x, y = label.box[0], label.center[1]
        em = label.obj.size
        near = []
        for path, rgb in fills:
            a, b, c, d = path["rect"]
            if (0 < x-c <= 4*em and abs(y-(b+d)/2) <= 0.45*em
                    and 0.75*em <= c-a <= 3*em and 0.75*em <= d-b <= 3*em):
                shape = _fill_shape(path)
                if shape is not None and math.isclose(shape.area, (c-a)*(d-b), rel_tol=0.02):
                    near.append((a, label, path["seqno"], rgb))
        if len(near) == 1:
            swatches.append(near[0])
    if (len(swatches) < 2 or len({rgb for _, _, _, rgb in swatches}) != len(swatches)
            or len({c.label.casefold() for _, c, _, _ in swatches}) != len(swatches)
            or max(s[0] for s in swatches)-min(s[0] for s in swatches) > 2):
        return []
    return [(c, seq, rgb) for _, c, seq, rgb in swatches]


def identify(page, items: list[tuple[int, TextObject]], candidates: list[Candidate],
             location: Location) -> None:
    """Attach evidence only when the label, apartment fill and bedroom count agree."""
    if (location.source != "PDF_TITLE" or location.confidence is None
            or not location.floor or not location.floor.isdecimal()):
        return
    legend = [c for c in candidates if c.status == "REVIEW" and APARTMENT_TYPE.fullmatch(c.label)]
    if len(legend) < 2 or any(c.obj.direction[0] < 0.98 for c in legend):
        return
    fills = []
    for path in page.get_cdrawings():
        fill = path.get("fill")
        if fill and len(fill) == 3 and path["fill_opacity"] >= 0.98 and max(fill)-min(fill) > 0.035:
            fills.append((path, tuple(round(255*c) for c in fill)))
    palette = _swatches(legend, fills)
    if not palette:
        return

    areas = {(c.obj.block, c.obj.line): c for c in candidates if AREA_LABEL.fullmatch(c.label)}
    lines = visible_lines([obj for _, obj in items])
    units = []
    for c in candidates:
        code = c.value
        area = areas.get((c.obj.block, c.obj.line + 1))
        if (c.status != "REVIEW" or c.hints.get("qualified_noise") or not area
                or not re.fullmatch(r"\d{3,5}", code) or c.label != code
                or int(code[:-2]) != int(location.floor) or code[-2:] == "00"
                or c.obj.direction[0] < 0.98):
            continue
        if (AREA_LABEL.fullmatch(normalize(lines.get(f"{area.obj.block}:{area.obj.line}", "")))
                and abs(c.center[0]-area.center[0]) <= c.obj.size
                and 0.4*c.obj.size <= area.center[1]-c.center[1] <= 2*c.obj.size):
            units.append((c, area, box(*c.box)))
    counts = Counter(c.value for c, _, _ in units)
    unit_boxes = STRtree([shape for _, _, shape in units])
    bedrooms = [(tid, obj, int(m[1])) for tid, obj in items if obj.visible
                and (m := BEDROOM.fullmatch(obj.normalized))]
    bedroom_boxes = STRtree([box(*obj.bbox) for _, obj, _ in bedrooms])
    options = defaultdict(list)
    for path, rgb in fills:
        if min(math.dist(rgb, color) for _, _, color in palette) > MAX_RGB_DISTANCE:
            continue
        if not unit_boxes.query(box(*path["rect"]), predicate="covers").size:
            continue
        fill_shape = _fill_shape(path)
        if fill_shape is None:
            continue
        inside = unit_boxes.query(fill_shape, predicate="covers")
        if len(inside) != 1:
            continue
        index = inside[0]
        _, area, _ = units[index]
        if not fill_shape.covers(box(*area.box)):
            continue
        inside_beds = [bedrooms[k] for k in bedroom_boxes.query(fill_shape, predicate="covers")]
        codes = sorted(n for _, _, n in inside_beds)
        if not codes or codes != list(range(1, len(codes)+1)):
            continue
        distances = sorted(
            [(math.dist(rgb, color), label, seq, color) for label, seq, color in palette
             if int(APARTMENT_TYPE.fullmatch(label.label)["beds"]) == len(codes)],
            key=lambda item: item[0],
        )
        if (not distances or distances[0][0] > MAX_RGB_DISTANCE
                or (len(distances) > 1 and distances[1][0]-distances[0][0] < MIN_RGB_SEPARATION)):
            continue
        distance, label, seq, color = distances[0]
        options[index].append((label, {
            "legend_text_id": label.ids[0], "legend_path": seq, "legend_rgb": color,
            "apartment_path": path["seqno"], "apartment_rgb": rgb, "rgb_distance": round(distance, 2),
            "area_text_ids": area.ids, "bedroom_text_ids": [tid for tid, _, _ in inside_beds],
        }))

    for label, _, _ in palette:
        label.hints["apartment_colour_swatch"] = True
        label.categories.add("UNIT_TYPE")
    for index, (number, area, _) in enumerate(units):
        if counts[number.value] != 1:
            continue
        number.kind = "UNIT_ID"
        number.categories.add("UNIT_ID")
        number.positive.append("楼层前缀与同一标注块的面积一致")
        number.hints["apartment_area_tag"] = area.ids
        if len(options[index]) == 1:
            _, evidence = options[index][0]
            number.hints["apartment_colour_match"] = evidence
