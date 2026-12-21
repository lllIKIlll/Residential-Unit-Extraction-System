"""Preliminary page metadata. No expansion of ranges or inferred storeys."""

import re
from pathlib import Path

from .models import Location, Settings
from .text_extractor import normalize

ORDINALS = "FIRST SECOND THIRD FOURTH FIFTH SIXTH SEVENTH EIGHTH NINTH TENTH ELEVENTH TWELFTH".split()
FLOOR = re.compile(
    r"(?<![A-Z0-9])(?:LEVEL\s*(?P<level>\d+)|(?P<slash>\d+)\s*/\s*F"
    r"|(?P<num>\d+)(?:ST|ND|RD|TH)\s+FLOOR\s+PLAN"
    r"|(?P<word>" + "|".join(ORDINALS) + r")\s+FLOOR\s+PLAN"
    r"|(?P<ground>GROUND)\s+FLOOR(?:\s+PLAN)?"
    r"|BASEMENT\s*(?P<basement>\d+)|第?\s*(?P<cn>\d+)\s*[楼层](?:平面图)?)"
    r"(?![A-Z0-9.]|\s*栋)"
)
BUILDING = re.compile(r"\b(?:TOWER|BLOCK|BUILDING)\s+([A-Z0-9]+)\b|([A-Z0-9]+)\s*[栋幢]")
MULTI = re.compile(
    r"\b(?:LEVELS|FLOORS)\b|"
    r"(?<!\d)\d+\s*(?:/F|楼|层)?\s*(?:[-–—~至、,&/]|TO|AND)\s*(?:LEVEL\s*)?\d+"
)
HEADER = re.compile(r"FLOOR\s*PLAN|平面图|\b(?:LEGEND|SCALE|REVISION|DRAWING NO|SHEET NO|DETAIL|TITLE)\b|图例|比例尺|图号|详图")
NON_TITLE = re.compile(r"\b(?:UNIT|TYPE|DIM|DOOR|WINDOW|STAIR|CORRIDOR|DETAIL|LEGEND|DRAWING NO|SHEET NO|SEE|REFER TO)\b|详图|图例|参见|图号")


def _code(match: re.Match) -> str:
    if match["ground"]:
        return "G"
    if match["word"]:
        return str(ORDINALS.index(match["word"]) + 1)
    value = match.group(match.lastgroup).lstrip("0") or "0"
    return ("B" if match["basement"] else "") + value


def _parse(text: str, settings: Settings, filename: bool = False) -> dict:
    upper = normalize(text).upper().replace("_", " ")
    if filename:
        upper = re.sub(r"(?<!\d)-|-(?!\d)", " ", upper)
    # General nouns after BUILDING / TOWER are not reliable identifiers.
    # Preserve names and multi-letter codes for review rather than guessing.
    labels = {a or b for a, b in BUILDING.findall(upper)}
    buildings = sorted(label for label in labels
                       if len(label) == 1 or any(c.isdigit() for c in label))
    ambiguous = sorted(labels.difference(buildings))
    matches = list(FLOOR.finditer(upper))
    title = bool(HEADER.search(upper)) or any(term.upper() in upper for term in settings.header_terms)
    typical = any(term.upper() in upper for term in settings.typical_terms)
    floor_context = bool(matches) or "LEVELS" in upper or "FLOORS" in upper
    multi = (typical and not NON_TITLE.search(upper)) or (
        floor_context and bool(MULTI.search(upper)))
    # Reject embedded references such as "SEE LEVEL 9" and drawing numbers.
    remainder = BUILDING.sub("", FLOOR.sub("", upper)).strip(" :-/")
    explicit = filename or "FLOOR PLAN" in upper or "平面图" in upper or not remainder
    floors = sorted({_code(m) for m in matches}) if explicit and not NON_TITLE.search(upper) else []
    return dict(text=text, floors=floors, buildings=buildings, multi=multi, header=title,
                unconfirmed_building_terms=ambiguous)


def detect(lines: dict[str, str], path: Path, settings: Settings) -> Location:
    """Prefer page titles while preserving ambiguity and the filename fallback."""
    page = {}
    for key, text in lines.items():
        info = _parse(text, settings)
        # Bare BASEMENT is also a common legend heading. Require title context
        # in the same native block and never infer a basement number.
        block, sep, line = key.partition(":")
        level_word = normalize(text).upper()
        if sep and line.isdecimal() and level_word in {"BASEMENT", "GROUND"}:
            previous = lines.get(f"{block}:{int(line) - 1}", "")
            title = normalize(previous).upper()
            if re.search(r"\bPLAN\s*[-:–—]?$", title) and not NON_TITLE.search(title):
                if level_word == "GROUND":
                    info["floors"] = ["G"]
                else:
                    info["unnumbered_basement"] = True
                info["header"] = True
                info["preceding_title"] = previous
        if any(info[k] for k in ("floors", "buildings", "multi", "header",
                                 "unconfirmed_building_terms")):
            page[key] = info
    name = _parse(path.stem, settings, True)
    evidence = {"lines": page, "filename": name}
    issues = []
    if any(v["unconfirmed_building_terms"] for v in [*page.values(), name]):
        issues.append("楼栋前缀后为多字母词，保留原文待复核")
    floors = {f for info in page.values() for f in info["floors"]}
    towers = {b for info in page.values() for b in info["buildings"]}
    if not towers:
        towers.update(name["buildings"])
    elif name["buildings"] and set(name["buildings"]) != towers:
        issues.append("楼栋与文件名冲突")
    if len(towers) > 1:
        issues.append("多个楼栋，需分区复核")
    building = next(iter(towers)) if len(towers) == 1 else None
    floor = source = confidence = None
    if name["multi"] or any(info["multi"] for info in page.values()):
        issues.append("典型层或范围图，禁止自动展开")
    elif any(v.get("unnumbered_basement") for v in page.values()):
        issues.append("图名标注 BASEMENT，地下层序号未明确")
    elif len(floors) > 1:
        issues.append("多个楼层标题，需分区复核")
    elif floors:
        floor = next(iter(floors))
        source, confidence = "PDF_TITLE", settings.title_confidence
        if name["floors"] and name["floors"] != [floor]:
            issues.append("楼层标题与文件名冲突")
            confidence = None
    elif len(name["floors"]) == 1:
        floor, source, confidence = name["floors"][0], "FILENAME", settings.filename_confidence
    else:
        issues.append("楼层无法唯一确定")
    return Location(floor, building, source, confidence, evidence, issues)
