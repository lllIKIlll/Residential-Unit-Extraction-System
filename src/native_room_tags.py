"""Read repeated room labels from the native text of architectural floor plans."""

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, replace

from .candidate_detector import AREA_LABEL, Candidate, Part, _bounds
from .floor_detector import NUMBERED_PLAN_TITLE
from .models import Location, TextObject

from .text_extractor import normalize

PLAN_TITLE = re.compile(r"FLOOR PLAN\s*[-–—]\s*LEVEL\s+([0-9]{1,3})(\s*\(TYPICAL\))?", re.I)
ROOM_TYPES = {"STUDIO", "TWIN ROOM", "ACCESS"}
NUMBER_FIRST_TYPES = {"STUDIO", "DDA STUDIO", "TWIN SHARE", "ENSUITE"}
CODED_STUDIO = r"STUDIO [A-Z][0-9]{0,2}(?:-(?:M|[0-9]{1,2}))?"
ARRANGEMENT_ROOM_TYPE = re.compile(rf"{CODED_STUDIO}|DDA STUDIO|TWIN [A-Z]|[1-9][0-9]?B CLUSTER", re.I)
DOTTED_ROOM_NUMBER = re.compile(r"(?P<floor>[0-9]{1,3})\.(?P<suffix>[0-9]{2,3})")
DOTTED_ROOM_TYPE = re.compile(
    r"STUDIO(?: [A-Z])?|ENSUITE(?: [A-Z]| ROOM)?|"
    r"TWIN SHARE(?: (?:STUDIO(?: [A-Z])?|ENSUITE))?|"
    r"(?:DELUXE|DDA) STUDIO(?: \((?:ADAPTABLE|ADAPTED)\))?", re.I
)


@dataclass(frozen=True)
class NumberFirstTag:
    number_indices: tuple[int, ...]
    family_indices: tuple[int, ...]
    number: str
    plan_floor: str
    floor_agrees: bool
    conflicting_types: bool = False


def _aligned(family, number, rotation):
    """Check reading direction and line spacing in the source coordinate system."""
    if not family.visible or not number.visible:
        return False
    next_line = (family.block == number.block and family.line + 1 == number.line)
    next_block = (family.block + 1 == number.block and number.line == 0)
    if not (next_line or next_block):
        return False
    return _stacked(family, family.bbox, number, rotation)


def _stacked(first: TextObject, box: tuple, second: TextObject, rotation: int, *,
             either_side: bool = False) -> bool:
    x, y = first.direction
    u, v = second.direction
    angle = abs((math.degrees(math.atan2(y, x)) + rotation + 90) % 180 - 90)
    em = min(first.size, second.size)
    dx, dy = [(second.bbox[k] + second.bbox[k + 2] - box[k] - box[k + 2]) / 2
              for k in (0, 1)]
    across = dy*x - dx*y
    return (em > 0 and angle <= 15 and x*u + y*v >= 0.98
            and abs(dx*x + dy*y) <= em
            and 0.4*em <= (abs(across) if either_side else across) <= 1.8*em)


def describe(objects, lines, location, rotation):
    """Require a unique plan title and several identical native tag layouts."""
    titles = {
        (str(int(title[1])), bool(title[2]))
        for text in lines.values() if (title := PLAN_TITLE.fullmatch(normalize(text)))
    }
    if len(titles) != 1:
        return {}
    floor, typical = next(iter(titles))
    if (not floor.isdecimal() or int(floor) < 1
            or (location.floor != floor and not (typical and location.floor is None))
            or (location.floor is not None and location.confidence is None)):
        return {}
    if typical and any("冲突" in reason or "多个" in reason for reason in location.issues):
        return {}
    tags = {}
    for i, (family, number) in enumerate(zip(objects, objects[1:])):
        if (family.normalized.upper() not in ROOM_TYPES
                or not re.fullmatch(r"\d{3,5}", number.normalized)
                or number.normalized[-2:] == "00" or not _aligned(family, number, rotation)):
            continue
        tags[i + 1] = (i, floor, str(int(number.normalized[:-2])) == floor)
    counts = Counter(objects[i].normalized for i in tags)
    tags = {i: tag for i, tag in tags.items() if counts[objects[i].normalized] == 1}
    if sum(objects[family].normalized.upper() == "STUDIO" and matches
           for family, _, matches in tags.values()) < 3:
        return {}
    return tags


def _number_fragments(first: TextObject, second: TextObject) -> bool:
    """Allow a tight digit split on one source line, including a one-digit floor."""
    x, y = first.direction
    u, v = second.direction
    em = min(first.size, second.size)
    ax, ay = first.characters[0]["origin"]
    bx, by = second.characters[0]["origin"]
    along, across = (bx-ax)*x + (by-ay)*y, (by-ay)*x - (bx-ax)*y
    right = max(x*px + y*py for px in first.bbox[::2] for py in first.bbox[1::2])
    gap = bx*x + by*y - right
    return (em > 0 and max(first.size, second.size) <= 1.15 * em
            and x*u + y*v >= 0.98 and along > 0 and abs(across) <= 0.15 * em
            and -0.10 * em <= gap <= 0.35 * em)


def _number_first_floor(lines: dict[str, str], location: Location) -> tuple[str | None, bool]:
    titles = {str(int(m[1])) for text in lines.values()
              if (m := NUMBERED_PLAN_TITLE.fullmatch(normalize(text)))}
    if any("冲突" in reason or "多个" in reason for reason in location.issues) or len(titles) > 1:
        return None, False
    explicit_floor = next(iter(titles), None)
    arrangement = any(re.fullmatch(r"GENERAL ARRANGEMENT PLANS?", normalize(text), re.I)
                      for text in lines.values())
    if (arrangement and location.source == "PDF_TITLE" and location.confidence is not None
            and (location.floor or "").isdecimal() and explicit_floor in (None, location.floor)):
        return location.floor, True
    if explicit_floor and location.floor in (None, explicit_floor):
        return explicit_floor, False
    return None, False


def _arrangement_floors(location: Location) -> set[str]:
    """Use only a resolved single title or an explicit range on the drawing."""
    if any("冲突" in reason or "多个" in reason for reason in location.issues):
        return set()
    titles = [entry for entry in location.evidence["lines"].values() if entry.get("arrangement_title")]
    if not titles:
        return set()
    if location.source == "PDF_TITLE" and location.confidence is not None:
        return {location.floor} if (location.floor or "").isdecimal() else set()
    if location.evidence.get("coverage_source") == "PDF_TITLE" and any(
            title["members"] == location.evidence["members"] for title in titles):
        return set(map(str, location.evidence["members"]))
    return set()


def _dotted_family(objects: list[TextObject], index: int, source_lines: dict,
                   rotation: int) -> tuple[int, ...]:
    """Choose the longest recognized type in up to three stacked source lines."""
    number = previous = objects[index]
    indices = []
    best = ()
    for offset in range(1, 4):
        row = source_lines.get((number.block, number.line + offset), ())
        if len(row) != 1:
            break
        family_index = row[0]
        obj = objects[family_index]
        if not _stacked(previous, previous.bbox, obj, rotation):
            break
        indices.append(family_index)
        if DOTTED_ROOM_TYPE.fullmatch(" ".join(objects[i].normalized for i in indices)):
            best = tuple(indices)
        previous = obj
    return best


def describe_number_first(objects: list[TextObject], lines: dict[str, str], location: Location,
                          rotation: int) -> list[NumberFirstTag]:
    """Recover numbers immediately preceding types in the native text stream."""
    floor, dotted = _number_first_floor(lines, location)
    arrangement_floors = _arrangement_floors(location)
    supported_floors = arrangement_floors or ({floor} if floor and floor != "0" else set())
    if not supported_floors:
        return []
    source_lines = defaultdict(list)
    for i, obj in enumerate(objects):
        if obj.visible and obj.normalized.strip():
            source_lines[obj.block, obj.line].append(i)
    tags = []
    families = defaultdict(set)
    for (block, line), number_indices in source_lines.items():
        numbers = [objects[i] for i in number_indices]
        number = "".join(n.normalized for n in numbers)
        if dotted:
            match = DOTTED_ROOM_NUMBER.fullmatch(number) if len(numbers) == 1 else None
            if not match or int(match["suffix"]) == 0:
                continue
            family_indices = _dotted_family(objects, number_indices[0], source_lines, rotation)
            if not family_indices:
                continue
            prefix = match["floor"]
        else:
            family_indices = tuple(source_lines.get((block, line + 1), ()))
            if len(family_indices) != 1 or not 1 <= len(numbers) <= 2:
                continue
            family = objects[family_indices[0]]
            valid_family = (ARRANGEMENT_ROOM_TYPE.fullmatch(family.normalized) if arrangement_floors
                            else family.normalized.upper() in NUMBER_FIRST_TYPES)
            if (not valid_family
                    or not re.fullmatch(r"[0-9]{3,5}", number) or number[-2:] == "00"):
                continue
            if len(numbers) == 2 and (not all(re.fullmatch(r"[0-9]{1,3}", n.normalized) for n in numbers)
                                      or not _number_fragments(*numbers)):
                continue
            box = tuple(fn(n.bbox[i] for n in numbers) for i, fn in enumerate((min, min, max, max)))
            if not _stacked(numbers[0], box, family, rotation, either_side=True):
                continue
            prefix = number[:-2]
        family_name = " ".join(objects[i].normalized.upper() for i in family_indices)
        printed_floor = str(int(prefix))
        agrees = printed_floor in supported_floors
        plan_floor = printed_floor if agrees else ", ".join(sorted(supported_floors, key=int))
        tags.append(NumberFirstTag(tuple(number_indices), family_indices, number, plan_floor, agrees))
        families[number].add(family_name)
    studio_anchor = re.compile(CODED_STUDIO if arrangement_floors and not dotted
                               else r"STUDIO(?: [A-Z])?" if dotted else r"STUDIO")
    studio_numbers = {t.number for t in tags if t.floor_agrees and len(families[t.number]) == 1
                      and studio_anchor.fullmatch(next(iter(families[t.number])))}
    if len(studio_numbers) < 3:
        return []
    return [replace(t, conflicting_types=True) if len(families[t.number]) > 1 else t for t in tags]


def _source_candidate(items: list[tuple[int, TextObject]], by_id: dict[int, Candidate],
                      indices: tuple[int, ...], role: str) -> Candidate | None:
    source = [items[i] for i in indices]
    primary = by_id.get(source[0][0])
    if primary is None:
        return None
    if len(source) == 1:
        return primary if primary.label == source[0][1].normalized else None
    parts = [Part(tid, obj, 0, len(obj.characters)) for tid, obj in source]
    separator = "" if role == "UNIT_ID" else " "
    label = separator.join(obj.normalized for _, obj in source)
    return Candidate(parts, label, label, "UNKNOWN", {role}, _bounds(parts), primary.style)


def describe_area_first(objects: list[TextObject], location: Location,
                        rotation: int) -> list[NumberFirstTag]:
    """Read native area, apartment type and building-prefixed room stacks."""
    floor = location.floor
    if location.source != "PDF_TITLE" or location.confidence is None or not (floor or "").isdecimal():
        return []
    tags = []
    families = defaultdict(set)
    for index, (area, family, number) in enumerate(zip(objects, objects[1:], objects[2:])):
        if not (area.visible and family.visible and number.visible
                and area.block == family.block == number.block
                and (family.line, number.line) == (area.line + 1, area.line + 2)
                and AREA_LABEL.fullmatch(area.normalized)
                and re.fullmatch(r"(?:STUDIO|[1-9] BED) APT", family.normalized, re.I)):
            continue
        match = re.fullmatch(r"[A-Z](\d{1,3})\.(\d{2}[A-Z]?)", number.normalized, re.I)
        if not match:
            continue
        if not any(_stacked(a, a.bbox, family, rotation) and _stacked(family, family.bbox, b, rotation)
                   for a, b in ((area, number), (number, area))):
            continue
        tags.append(NumberFirstTag((index + 2,), (index + 1,), number.normalized, floor,
                                   str(int(match[1])) == floor))
        families[number.normalized].add(family.normalized.upper())
    if len({tag.number for tag in tags if tag.floor_agrees}) < 3:
        return []
    return [replace(tag, conflicting_types=len(families[tag.number]) > 1) for tag in tags]


def attach_number_first(candidates: list[Candidate], items: list[tuple[int, TextObject]],
                        tags: list[NumberFirstTag]) -> None:
    """Keep every original fragment and the exact room type as review evidence."""
    by_id = {c.ids[0]: c for c in candidates if len(c.parts) == 1}
    for tag in tags:
        family = _source_candidate(items, by_id, tag.family_indices, "UNIT_TYPE")
        number = _source_candidate(items, by_id, tag.number_indices, "UNIT_ID")
        if family is None or number is None or number.label != tag.number:
            continue
        if len(number.parts) > 1:
            candidates.append(number)
        if len(family.parts) > 1:
            candidates.append(family)
            for tid in family.ids:
                if source := by_id.get(tid):
                    source.hints["native_room_family_fragment"] = True
        number.categories.add("UNIT_ID")
        family.categories.add("UNIT_TYPE")
        family.status = number.status = "REVIEW"
        family.exclusion = number.exclusion = None
        family.hints["native_room_family"] = True
        number.hints["native_room_tag"] = {
            "type_text_id": family.ids[0], "plan_floor": tag.plan_floor,
            "number_floor_agrees": tag.floor_agrees, "conflicting_types": tag.conflicting_types,
        }
        number.positive.append("同一图签楼层反复出现对齐的原生房号与房型")


def attach(candidates, items, tags):
    """Retain only the original spans forming each validated native tag."""
    by_id = {c.ids[0]: c for c in candidates if len(c.parts) == 1}
    for number_index, (family_index, floor, matches) in tags.items():
        number_id, number_obj = items[number_index]
        family_id, family_obj = items[family_index]
        number, family = by_id.get(number_id), by_id.get(family_id)
        if (number is None or family is None or number.label != number_obj.normalized
                or family.label != family_obj.normalized):
            continue
        number.status = family.status = "REVIEW"
        number.categories.add("UNIT_ID")
        family.categories.add("UNIT_TYPE")
        family.hints["image_backed_room_family"] = True
        number.hints["image_backed_room_tag"] = {
            "type_text_id": family_id, "plan_floor": floor, "number_floor_agrees": matches,
        }
        number.positive.append("原生房号与房型文字形成对齐的重复标注")
        if not matches:
            number.negative.append("房号前缀与图示楼层不符")
