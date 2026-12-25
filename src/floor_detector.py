"""Identify floor titles and their documented scope, retaining conflicting sources."""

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
ADDRESS_LEVEL = re.compile(
    r"^LEVEL\s*\d+(?:\s*,\s*|\s+)(?:\d+|ONE)\s+.+?\b(?:STREET|ROAD|PLACE|AVENUE|"
    r"PARADE|LANE|P\.?\s*O\.?\s+BOX)\b"
)
NON_TITLE = re.compile(r"\b(?:UNIT|TYPE|DIM|DOOR|WINDOW|STAIR|CORRIDOR|DETAIL|LEGEND|DRAWING NO|SHEET NO|SEE|REFER TO)\b|详图|图例|参见|图号")


# Accept complete title expressions only. Sheet numbers and dimension ranges
# have no floor marker and must never create a coverage claim.
SCOPE_TITLE = re.compile(
    r"(?:(?:TYPICAL|REPEATED|标准层|典型层)\s*)?"
    r"(?:(?P<prefix>LEVELS?|FLOORS?)\s*)?"
    r"(?P<body>\d{1,3}(?:ST|ND|RD|TH)?(?:\s*(?:/F|楼|层))?"
    r"(?:\s*(?:[-–—~至、,&]|\bTO\b|\bAND\b)\s*(?:LEVEL\s*)?"
    r"\d{1,3}(?:ST|ND|RD|TH)?(?:\s*(?:/F|楼|层))?)*)"
    r"\s*(?P<suffix>FLOORS?|LEVELS?)?\s*(?:FLOOR\s+PLAN|PLAN|平面图)?"
    r"(?:\s*[-–:]?\s*(?:TYPICAL|REPEATED|标准层|典型层|SUBPENTHOUSE|PENTHOUSE))?"
)
NAMED_FLOORS = {
    "GROUND": "G", "LOWER GROUND": "LG", "UPPER GROUND": "UG",
    "MEZZANINE": "M", "ROOF": "ROOF", "ROOF TERRACE": "ROOF",
}
NAMED_TITLE = re.compile(
    r"(?:LEVEL\s+)?(?P<name>LOWER GROUND|UPPER GROUND|GROUND|MEZZANINE|ROOF TERRACE|ROOF)"
    r"(?:\s+(?:FLOOR|LEVEL))?(?:\s+PLAN|(?:\s+|\s*[-–—:]\s*)GENERAL ARRANGEMENT PLAN)?"
)
BASEMENT_TITLE = re.compile(
    r"(?:(?:BASEMENT\s*(?:LEVEL\s*)?|LEVEL\s+B\s*)\d{1,3}(?:\s*(?:/F|FLOOR PLAN|PLAN))?"
    r"|B\d{1,3}\s*(?:/F|FLOOR PLAN|PLAN)|地下\s*\d{1,3}\s*[楼层](?:平面图)?)"
)
CHINESE_LEVEL = re.compile(
    r"(?P<basement>地下)?第?\s*(?P<number>[一二两三四五六七八九]?十[一二三四五六七八九]?"
    r"|[一二两三四五六七八九])\s*[楼层](?:平面图)?"
)


def _chinese_floor(title: str) -> str | None:
    match = CHINESE_LEVEL.fullmatch(title)
    if not match:
        return None
    digits = dict(zip("一二两三四五六七八九", (1, 2, 2, 3, 4, 5, 6, 7, 8, 9), strict=True))
    tens, separator, units = match["number"].partition("十")
    value = (10 * digits.get(tens, 1) + digits.get(units, 0)) if separator else digits[tens]
    return f'{"B" if match["basement"] else ""}{value}'


DRAWING_PREFIX = re.compile(r"^(?!(?:LEVELS?|FLOORS?|BASEMENT)-)(?P<drawing>[A-Z]{1,6}(?:-\d+){1,4})(?:\s*[_–—]\s*|\s+-\s+|\s+)", re.I)
GLOSSARY_FLOOR_LABELS = {
    "TYPICAL": {"TYP"}, "LOWER GROUND": {"LG"}, "UPPER GROUND": {"UG"},
    "GROUND FLOOR": {"GF"}, "GROUND LEVEL": {"GL"}, "MEZZANINE": {"MZ", "MEZZ"},
    "ROOF LEVEL": {"RL", "RF"},
}


ARRANGEMENT_PLAN = re.compile(
    r"\bLEVELS?\s+(?P<scope>GROUND|\d{1,3}(?:\s*[-–—]\s*\d{1,3})?)"
    r"(?:\s+WITH COMMUNAL)?\s*[-–—:]?\s*GENERAL ARRANGEMENT PLAN", re.I
)


FFE_PLAN = re.compile(
    r"FFE (?:FLOOR )?PLAN\s*[-–—]\s*(?P<level>BL|GL|L\s*\d{1,3})"
    r"(?:\s*[-–—]\s*(?:(?:OVERALL|(?:PART )?ZONE [A-Z0-9]+))?)?", re.I
)
LEVEL_PLAN_TITLE = re.compile(r"(?:FLOOR )?PLAN\s*[-–—]\s*LEVEL\s+(\d{1,3})", re.I)


def ffe_level(text):
    """Read floor codes only in standalone furniture plan titles."""
    match = FFE_PLAN.fullmatch(normalize(text))
    if not match:
        return None
    token = match["level"].upper()
    floor = {"BL": "B", "GL": "G"}.get(token)
    return (floor, token) if floor else (str(int(token[1:])), token[0] + str(int(token[1:])))


def _scope(title: str) -> tuple[str | None, list[int]]:
    match = SCOPE_TITLE.fullmatch(title.strip())
    if not match or not (match["prefix"] or match["suffix"]
                         or re.search(r"/F|楼|层|FLOOR", title)):
        return None, []
    body = match["body"]
    tokens = list(re.finditer(r"\d+", body))
    floors = set()
    previous = None
    for token in tokens:
        number = int(token[0])
        if previous and re.search(r"[-–—~至]|TO", body[previous.end():token.start()]):
            start = int(previous[0])
            if number < start:
                return None, []
            floors.update(range(start, number + 1))
        floors.add(number)
        previous = token
    groups = []
    for n in sorted(floors):
        if groups and groups[-1][-1] == n - 1:
            groups[-1].append(n)
        else:
            groups.append([n])
    label = ", ".join(str(g[0]) if len(g) == 1 else f"{g[0]}-{g[-1]}" for g in groups)
    return label, sorted(floors)


def _code(match: re.Match) -> str:
    if match["ground"]:
        return "G"
    if match["word"]:
        return str(ORDINALS.index(match["word"]) + 1)
    value = match.group(match.lastgroup).lstrip("0") or "0"
    return ("B" if match["basement"] else "") + value


def _parse(text: str, settings: Settings, filename: bool = False) -> dict:
    upper = normalize(text).upper()
    floor_name = DRAWING_PREFIX.sub("", upper) if filename else upper
    named = NAMED_TITLE.fullmatch(floor_name)
    upper = floor_name.replace("_", " ")
    if filename:
        upper = re.sub(r"(?<=\d)\s*-\s*(?=\d)", "-", upper)
        upper = re.sub(r"(?<!\d)-|-(?!\d)", " ", upper)
    if not filename and ADDRESS_LEVEL.search(upper):
        return dict(text=text, floors=[], buildings=[], multi=False, header=False,
                    coverage=None, members=[], unconfirmed_building_terms=[],
                    address_floor_reference=True)
    # General nouns after BUILDING / TOWER are not reliable identifiers.
    # Preserve names and multi-letter codes for review rather than guessing.
    labels = {a or b for a, b in BUILDING.findall(upper)}
    buildings = sorted(label for label in labels
                       if len(label) == 1 or any(c.isdigit() for c in label))
    ambiguous = sorted(labels.difference(buildings))
    matches = list(FLOOR.finditer(upper))
    title = bool(HEADER.search(upper)) or any(term.upper() in upper for term in settings.header_terms)
    typical = any(term.upper() in upper for term in settings.typical_terms)
    floor_context = bool(matches) or bool(re.search(r"\b(?:LEVELS|FLOORS)\s*\d", upper))
    standalone_typical = upper in {term.upper() for term in settings.typical_terms}
    multi = not NON_TITLE.search(upper) and (
        (typical and (standalone_typical or floor_context or title))
        or (floor_context and bool(MULTI.search(upper))
            and (title or not re.search(r"\bGFA\b", upper)))
    )
    # Reject embedded references such as "SEE LEVEL 9" and drawing numbers.
    remainder = BUILDING.sub("", FLOOR.sub("", upper)).strip(" :-/")
    explicit = filename or "FLOOR PLAN" in upper or "平面图" in upper or not remainder
    floors = sorted({_code(m) for m in matches}) if explicit and not NON_TITLE.search(upper) else []
    furniture = ffe_level(text) if not filename else None
    if furniture:
        floors = [furniture[0]]
        title = True
    if not filename and (level_plan := LEVEL_PLAN_TITLE.fullmatch(normalize(text))):
        floors = [str(int(level_plan[1]))]
        title = True
    scope_text = BUILDING.sub("", upper).strip()
    coverage, members = _scope(scope_text)
    arrangement = (ARRANGEMENT_PLAN.search(scope_text) if filename
                   else ARRANGEMENT_PLAN.fullmatch(scope_text))
    if arrangement and arrangement.end() == len(scope_text):
        if arrangement["scope"].upper() == "GROUND":
            floors = ["G"]
        else:
            coverage, members = _scope(f'LEVEL {arrangement["scope"]}')
            floors = []
        title = not filename
        multi = len(members) > 1
    else:
        arrangement = None
    basement = BASEMENT_TITLE.fullmatch(scope_text)
    if chinese := _chinese_floor(scope_text):
        floors = [chinese]
    elif basement:
        floors = [f'B{int(re.search(r"[0-9]+", scope_text)[0])}']
    elif filename and (code := re.fullmatch(r"B(\d{1,3})", floor_name)):
        floors = [f"B{int(code[1])}"]
    if named and floor_name != named["name"]:
        floors = [NAMED_FLOORS[named["name"]]]
        title = True
    elif named and named["name"] not in {"GROUND", "ROOF"}:
        floors = [NAMED_FLOORS[named["name"]]]
    if coverage:
        floors = [coverage] if len(members) == 1 else []
        multi = typical or len(members) > 1
    elif scope_text in {"G/F FLOOR PLAN", "屋顶平面图"}:
        floors = ["G" if scope_text.startswith("G/") else "ROOF"]
    return dict(text=text, floors=floors, buildings=buildings, multi=multi, header=title,
                coverage=coverage, members=members,
                unconfirmed_building_terms=ambiguous,
                **({"arrangement_title": True} if arrangement else {}),
                **({"ffe_floor_code": furniture[1]} if furniture else {}))


NUMBERED_PLAN_TITLE = LEVEL_PLAN_TITLE


def plan_title_floor(lines):
    """Return floor codes from complete, standalone architectural plan titles."""
    pattern = re.compile(r"LEVEL\s+\d+\s+(?:FLOOR\s+)?PLAN")
    floors = set()
    for line in lines.values():
        title = normalize(line["text"]).upper()
        if (line.get("ffe_floor_code") or line.get("drawing_title_reference") or pattern.fullmatch(title)
                or NUMBERED_PLAN_TITLE.fullmatch(title)
                or ARRANGEMENT_PLAN.fullmatch(title)
                or (title.endswith(("PLAN", "平面图"))
                    and (NAMED_TITLE.fullmatch(title) or BASEMENT_TITLE.fullmatch(title)))):
            floors.update(line["floors"])
    return floors


ELEVATION_DATUM = re.compile(r"(?:AHD|RL|FFL|SSL)\s*[:=]?\s*[+-]?\d+(?:\.\d+)?", re.I)


def _floor_reference(lines, block, number, label):
    """Separate schedule groups and elevation datums from page titles."""
    if (not label.endswith(("PLAN", "平面图"))
            and block.isdecimal()
            and normalize(lines.get(f"{int(block) - 1}:0", "")).upper() == "GUEST ROOM SCHEDULE"):
        return "客房明细表分组"
    preceding = lines.get(f"{block}:{number - 1}", "")
    following = lines.get(f"{block}:{number + 1}", "")
    if not following and block.isdecimal():
        following = lines.get(f"{int(block) + 1}:0", "")
    if not label.endswith(("PLAN", "平面图")) and any(ELEVATION_DATUM.fullmatch(normalize(t)) for t in (preceding, following)):
        return "标高标记"
    return None


def detect(lines: dict[str, str], path: Path, settings: Settings) -> Location:
    """Prefer page titles while preserving ambiguity and the filename fallback."""
    page = {}
    drawing = DRAWING_PREFIX.match(normalize(path.stem))
    drawing_blocks = set()
    if drawing:
        drawing_blocks = {
            int(block) for key, text in lines.items()
            if (block := key.partition(":")[0]).isdecimal()
            and normalize(text).upper() == drawing["drawing"].upper()
        }
    for key, text in lines.items():
        info = _parse(text, settings)
        # Bare BASEMENT is also a common legend heading. Require title context
        # in the same native block and never infer a basement number.
        block, sep, line = key.partition(":")
        level_word = normalize(text).upper()
        if sep and line.isdecimal():
            previous = lines.get(f"{block}:{int(line) - 1}", "")
            abbrev = normalize(previous).upper().rstrip(".:")
            if abbrev in GLOSSARY_FLOOR_LABELS.get(level_word, ()):
                info.update(floors=[], multi=False, coverage=None, members=[],
                            glossary_abbreviation=previous)
                page[key] = info
                continue
            if info["floors"] and (reference := _floor_reference(lines, block, int(line), level_word)):
                info.update(floors=[], multi=False, coverage=None, members=[], floor_reference=reference)
                page[key] = info
                continue
        if sep and line.isdecimal() and level_word.startswith("LEVEL ") and not info["header"]:
            combined = text
            for n in range(int(line) + 1, int(line) + 3):
                following = lines.get(f"{block}:{n}")
                if following is None:
                    break
                combined += " " + following
                label = normalize(combined)
                if (ARRANGEMENT_PLAN.fullmatch(label)
                        or (NAMED_TITLE.fullmatch(label.upper()) and label.upper().endswith("PLAN"))):
                    info = _parse(combined, settings)
                    break
        if sep and line.isdecimal() and re.fullmatch(r"LEVELS?|FLOORS?", level_word):
            following = lines.get(f"{block}:{int(line) + 1}", "")
            combined = _parse(f"{text} {following}", settings)
            if combined["coverage"]:
                info = combined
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
        if (block.isdecimal() and info["floors"]
                and any(int(block) + offset in drawing_blocks for offset in (-1, 0, 1))):
            info["drawing_title_reference"] = drawing["drawing"]
        if (info.get("address_floor_reference")
                or any(info[k] for k in ("floors", "buildings", "multi", "header",
                                        "unconfirmed_building_terms"))):
            page[key] = info
    name = _parse(path.stem, settings, True)
    evidence = {"lines": page, "filename": name}
    issues = []
    if any(v["unconfirmed_building_terms"] for v in [*page.values(), name]):
        issues.append("楼栋前缀后为多字母词，保留原文待复核")
    floors = {f for info in page.values() for f in info["floors"]}
    plan_floors = plan_title_floor(page)
    arrangements = [info for info in page.values() if info.get("arrangement_title")]
    arrangement_scopes = {(tuple(info["floors"]), tuple(info["members"])) for info in arrangements}
    arrangement = None
    if len(arrangement_scopes) == 1:
        title_floors, members = next(iter(arrangement_scopes))
        primary_floors = set(title_floors) | set(map(str, members))
        scoped_notes = {n for info in page.values() if info["multi"] for n in info["members"]}
        if plan_floors | set(map(str, scoped_notes)) <= primary_floors:
            arrangement = arrangements[0]
            evidence["secondary_floor_mentions"] = sorted(floors - primary_floors)
            floors = set(title_floors)
    if (not plan_floors and any(v.get("address_floor_reference") for v in page.values())
            and any(re.fullmatch(r"KEY PLAN\s*:?", normalize(text), re.I) for text in lines.values())):
        locator_floors = {
            f for info in page.values()
            if re.fullmatch(r"LEVEL\s*\d+", normalize(info["text"]), re.I)
            for f in info["floors"]
        }
        other_floors = {
            f for info in page.values()
            if not re.fullmatch(r"LEVEL\s*\d+", normalize(info["text"]), re.I)
            for f in info["floors"]
        }
        if locator_floors:
            evidence["locator_floor_mentions"] = sorted(locator_floors)
            floors = other_floors
    if len(plan_floors) == 1 and floors - plan_floors:
        evidence["secondary_floor_mentions"] = sorted(floors - plan_floors)
        floors = plan_floors
    towers = {b for info in page.values() for b in info["buildings"]}
    if not towers:
        towers.update(name["buildings"])
    elif name["buildings"] and set(name["buildings"]) != towers:
        issues.append("楼栋与文件名冲突")
    if len(towers) > 1:
        issues.append("多个楼栋，需分区复核")
    building = next(iter(towers)) if len(towers) == 1 else None
    floor = source = confidence = None
    if len(arrangement_scopes) > 1:
        issues.append("多个总布置图楼层标题，需分区复核")
    page_multi = arrangement["multi"] if arrangement else any(info["multi"] for info in page.values())
    if page_multi or (name["multi"] and not floors):
        issues.append("典型层或范围图，禁止自动展开")
    elif any(v.get("unnumbered_basement") for v in page.values()):
        issues.append("图名标注 BASEMENT，地下层序号未明确")
    elif len(floors) > 1:
        issues.append("多个楼层标题，需分区复核")
    elif floors:
        floor = next(iter(floors))
        source, confidence = "PDF_TITLE", settings.title_confidence
        if name["multi"] or (name["floors"] and name["floors"] != [floor]):
            issues.append("楼层标题与文件名冲突")
            confidence = None
    elif len(name["floors"]) == 1:
        floor, source, confidence = name["floors"][0], "FILENAME", settings.filename_confidence
    else:
        issues.append("楼层无法唯一确定")
    source_lines = [arrangement] if arrangement else page.values()
    sources = [info for info in source_lines if info["members"] and info["multi"]]
    if not sources and not floors and name["multi"] and name["members"] and not page_multi:
        sources = [name]
    scopes = {info["coverage"] for info in sources}
    if len(scopes) == 1 and not floors and not any(v.get("unnumbered_basement") for v in page.values()):
        info = sources[0]
        evidence.update(coverage=info["coverage"], members=info["members"],
                        coverage_source="FILENAME" if info is name else "PDF_TITLE")
        if info is not name and name["coverage"] and name["coverage"] != info["coverage"]:
            issues.append("楼层范围与文件名冲突")
    elif len(scopes) > 1 or (sources and floors):
        issues.append("范围与其他楼层标注并存，需分区复核")
    return Location(floor, building, source, confidence, evidence, issues)
