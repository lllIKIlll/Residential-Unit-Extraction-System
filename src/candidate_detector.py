"""Page-local hypotheses only. A candidate is never a confirmed dwelling."""

import json
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator, TypeVar

from .models import Assessment, Status, TextObject
from .recognition_style import matches_number
from .room_number import ROOM_LABEL, ROOM_TAG
from .text_extractor import normalize


def rules_from(path: Path) -> dict:
    """Load thresholds and literal vocabulary, rejecting invalid overrides early."""
    rules = json.loads(path.read_text(encoding="utf-8-sig"))
    vocabulary = {"unit_prefixes", "type_prefixes"}
    thresholds = set(
        """
        join_angle_deg baseline_em join_gap_em fragment_gap_em overlap_em neighbor_em
        column_em size_step_pt repeat_count short_label_chars angle_step_deg grid_pt
        legend_width_em legend_depth_em legend_field_em legend_row_em legend_near_em
        context_em segment_grid_pt segment_min_pt line_radius_em line_min_em line_angle_deg
        midpoint_fraction wall_min_width_pt wall_min_length_em endpoint_em tick_min_angle_deg
        tick_max_em extension_min_em alignment_em parallel_em chain_reach_em
        calibration_min_matches scale_error_fraction spacing_step_em bubble_min_em
        bubble_max_em bubble_ratio word_gap_em legend_min_fields
    """.split()
    )
    if not isinstance(rules, dict):
        raise ValueError("识别规则须为 JSON 对象")
    rules.setdefault("page_edge_fraction", 0.08)
    rules.pop("max_label_chars", None)  # Compatible with older rule files.
    thresholds.add("page_edge_fraction")
    unexpected = rules.keys() ^ (thresholds | vocabulary)
    if unexpected:
        raise ValueError(f"识别配置字段不匹配 {sorted(unexpected)}")
    for key, value in rules.items():
        if key in vocabulary:
            valid = (
                isinstance(value, list)
                and value
                and all(isinstance(x, str) and x.strip() for x in value)
            )
        else:
            valid = type(value) in (int, float) and math.isfinite(value) and value > 0
        if not valid:
            raise ValueError(f"识别配置值无效 {key}")
    if (
        rules["page_edge_fraction"] >= 0.5
        or rules["scale_error_fraction"] >= 1
        or rules["midpoint_fraction"] > 0.5
        or rules["bubble_min_em"] > rules["bubble_max_em"]
        or max(rules["join_angle_deg"], rules["line_angle_deg"], rules["tick_min_angle_deg"]) >= 90
    ):
        raise ValueError("比例误差、线段位置、轴圈范围或方向容差无效")
    prefixes = [normalize(x).upper() for key in vocabulary for x in rules[key]]
    if len(set(prefixes)) != len(prefixes):
        raise ValueError("住宅号和房型前缀不得重复或冲突")
    return rules


def grid_cell(point: tuple, step: float) -> tuple[int, int]:
    return math.floor(point[0] / step), math.floor(point[1] / step)


T = TypeVar("T")


def nearby(
    grid: dict[tuple[int, int], Iterable[T]], point: tuple, radius: float, step: float
) -> Iterator[T]:
    """Query the local cells only. Caller performs exact metric checks."""
    x, y = grid_cell(point, step)
    n = math.ceil(radius / step)
    for i in range(x - n, x + n + 1):
        for j in range(y - n, y + n + 1):
            yield from grid.get((i, j), ())


@dataclass
class Part:
    """Half-open character interval tied to the immutable native object."""

    text_id: int
    obj: TextObject
    start: int
    end: int

    @property
    def chars(self) -> list[dict]:
        return self.obj.characters[self.start : self.end]

    @property
    def raw(self) -> str:
        return "".join(c["c"] for c in self.chars)


@dataclass
class Candidate:
    parts: list[Part]
    label: str
    value: str
    kind: str
    categories: set[str]
    box: tuple
    style: tuple
    positive: list[str] = field(default_factory=list)
    negative: list[str] = field(default_factory=list)
    hints: dict = field(default_factory=dict)
    status: str = "REVIEW"
    exclusion: str | None = None
    note: str = "缺少唯一语义或空间依据，需人工复核"

    @property
    def obj(self) -> TextObject:
        return self.parts[0].obj

    @property
    def center(self) -> tuple[float, float]:
        a, b, c, d = self.box
        return ((a + c) / 2, (b + d) / 2)

    @property
    def explicit(self) -> bool:
        return self.kind in ("UNIT_ID", "UNIT_TYPE")

    @property
    def ids(self) -> list[int]:
        return [p.text_id for p in self.parts]

    def sources(self) -> list[dict]:
        return [
            dict(
                text_id=p.text_id,
                start=p.start,
                end=p.end,
                raw=p.raw,
                char_ids=[ch["id"] for ch in p.chars],
            )
            for p in self.parts
        ]


def _bounds(parts: list[Part]) -> tuple:
    boxes = [ch["bbox"] for p in parts for ch in p.chars]
    return tuple(fn(b[i] for b in boxes) for i, fn in enumerate((min, min, max, max)))


def _prefixes(rules: dict) -> tuple[re.Pattern, dict]:
    mapping = {
        normalize(s).upper(): kind
        for key, kind in (("unit_prefixes", "UNIT_ID"), ("type_prefixes", "UNIT_TYPE"))
        for s in rules[key]
    }
    choices = "|".join(re.escape(s) for s in sorted(mapping, key=len, reverse=True))
    return re.compile(r"(?<![A-Za-z0-9])(" + choices + r")(?![A-Za-z])", re.I), mapping


FFE_ROOM_NUMBER = re.compile(r"(?P<floor>BL|GL|L\d{1,3})\.[A-Z0-9]+\.\d+[A-Z]?", re.I)
NUMBERED_DWELLING_TYPE = re.compile(r"(?:STUDIO|LOFT) APT\.? [A-Z]?\d+[A-Z]?", re.I)
QUOTED_TYPE = re.compile(r'["“](TYPE [A-Z0-9]+)["”]', re.I)


def _pieces(
    items: list[tuple[int, TextObject]], pattern: re.Pattern, mapping: dict, rules: dict,
    guest_types: set[int],
) -> list[Part]:
    """Split multiple inline semantic labels without inventing source glyphs."""
    pieces = []
    for tid, obj in items:
        if not obj.normalized or not obj.visible or not obj.characters:
            continue
        offsets = [0]
        for c in obj.characters:
            offsets.append(offsets[-1] + len(c["c"]))
        cuts = {0, len(obj.characters)}
        if (tid in guest_types or NUMBERED_DWELLING_TYPE.fullmatch(obj.normalized)
                or _style_family(obj.normalized, rules)
                or matches_number(obj.normalized, rules.get("recognition_style", {}).get("unit_numbers", ()))):
            pieces.append(Part(tid, obj, 0, len(obj.characters)))
            continue
        for match in pattern.finditer(obj.raw):
            if match.start() in offsets and obj.raw[match.end() :].strip():
                cuts.add(offsets.index(match.start()))
        # A PDF reader may put separately positioned runs in one span without
        # an actual space character. A measurable gap preserves the boundary.
        for n, (prev, nxt) in enumerate(zip(obj.characters, obj.characters[1:]), 1):
            if prev["c"].isspace() or nxt["c"].isspace():
                continue
            advance = _advance(prev, obj.direction)
            dist, off = _project(prev["origin"], nxt["origin"], obj.direction)
            if (
                off <= rules["baseline_em"] * obj.size
                and dist - advance > rules["word_gap_em"] * obj.size
            ):
                cuts.add(n)
        for word in mapping:
            n = len(word)
            if obj.raw[:n].upper() == word and n < len(obj.characters):
                prev, nxt = obj.characters[n - 1 : n + 1]
                advance = _advance(prev, obj.direction)
                distance, off = _project(prev["origin"], nxt["origin"], obj.direction)
                if (
                    off <= rules["baseline_em"] * obj.size
                    and distance - advance > rules["fragment_gap_em"] * obj.size
                ):
                    cuts.add(n)
        ordered = sorted(cuts)
        for a, b in zip(ordered, ordered[1:]):
            part = Part(tid, obj, a, b)
            if part.raw.strip():
                pieces.append(part)
    return pieces


def _project(a: tuple, b: tuple, direction: tuple) -> tuple[float, float]:
    dx, dy = b[0] - a[0], b[1] - a[1]
    x, y = direction
    return dx * x + dy * y, abs(dx * y - dy * x)


def _advance(char: dict, direction: tuple) -> float:
    box = char["bbox"]
    return max(_project(char["origin"], (x, y), direction)[0] for x in box[::2] for y in box[1::2])


AREA_LABEL = re.compile(
    r"(?:A\s*[:=]\s*|(?:AREA|GFA|INT(?:ERNAL)?|EXT(?:ERNAL)?|面积)\s*[:=]?\s*)?"
    r"[+-]?\d+(?:[.,]\d+)*\s*(?:M\s*\^?\s*2|SQ\.?\s*M|平方米|FT\s*2|SF)", re.I
)


def _join_area_lines(parts: list[Part], rules: dict) -> tuple[list[tuple[list[Part], str]], list[Part]]:
    """Keep a native area line intact when its exponent uses a separate span."""
    lines = defaultdict(list)
    for part in parts:
        lines[part.obj.block, part.obj.line].append(part)
    areas = []
    area_lines = set()
    for key, line in lines.items():
        label = normalize(" ".join(part.raw for part in line))
        if not AREA_LABEL.fullmatch(label):
            continue
        for left, right in zip(line, line[1:]):
            char = left.chars[-1]
            direction = left.obj.direction
            along, off = _project(char["origin"], right.chars[0]["origin"], direction)
            gap = along - _advance(char, direction)
            if gap > left.obj.size * rules["join_gap_em"] or off > left.obj.size:
                break
        else:
            areas.append((line, label))
            area_lines.add(key)
    return areas, [p for p in parts if (p.obj.block, p.obj.line) not in area_lines]


def _join(parts: list[Part], mapping: dict, rules: dict) -> Iterator[tuple[list[Part], str]]:
    """Only link unique forward and backward neighbors on a common baseline."""
    grid = defaultdict(list)
    step = rules["grid_pt"]
    for i, p in enumerate(parts):
        grid[grid_cell(p.chars[0]["origin"], step)].append(i)
    edges, incoming = defaultdict(list), Counter()
    for i, p in enumerate(parts):
        u = p.obj.direction
        origin = p.chars[-1]["origin"]
        advance = _advance(p.chars[-1], u)
        text = normalize(p.raw).upper().rstrip(" :#.-")
        prefix = text in mapping
        # Tight fragments can bridge split prefixes and split values. Keep
        # standalone numeric objects separate unless in an explicit label.
        size = p.obj.size
        if size <= 0 or (not prefix and " " in text):
            continue
        limit = rules["join_gap_em" if prefix else "fragment_gap_em"]
        for j in nearby(grid, origin, advance + size * (limit + rules["baseline_em"]), step):
            q = parts[j]
            if j == i or (q.text_id == p.text_id and not prefix):
                continue
            v = q.obj.direction
            if u[0] * v[0] + u[1] * v[1] < math.cos(math.radians(rules["join_angle_deg"])):
                continue
            dist, off = _project(origin, q.chars[0]["origin"], u)
            em = min(size, q.obj.size)
            if dist <= 0 or off > em * rules["baseline_em"]:
                continue
            if not -em * rules["overlap_em"] <= dist - advance <= limit * em:
                continue
            other = normalize(q.raw).upper()
            if (
                any(other.split()[0] == k for k in mapping)
                or " " in other
                or not any(c.isalnum() for c in other)
            ):
                continue
            edges[i].append(j)
            incoming[j] += 1
    links = {i: js[0] for i, js in edges.items() if len(js) == 1 and incoming[js[0]] == 1}
    targets = set(links.values())
    used = set()
    for i in range(len(parts)):
        if i in targets:
            continue
        chain = [i]
        label = normalize(parts[i].raw)
        while chain[-1] in links and links[chain[-1]] not in chain:
            j = links[chain[-1]]
            token = label.upper().rstrip(" :#.-")
            label += (" " if token in mapping else "") + normalize(parts[j].raw)
            chain.append(j)
        if len(chain) > 1 and any(label.upper().startswith(k) for k in mapping):
            used.update(chain)
            yield [parts[j] for j in chain], label
    for i, part in enumerate(parts):
        if i not in used:
            yield [part], normalize(part.raw)


BEDROOM_TYPE = re.compile(r"\d+\s*(?:BED|BR|BEDROOMS?|室|房)(?: (?:NORTH|SOUTH|EAST|WEST))?", re.I)
DORM_STUDIO = r"(?:TWIN|QUEEN) (?:DORM|STUDIO)"
DWELLING_TYPE = re.compile(
    rf"{DORM_STUDIO}|TWIN SHARE|PENTHH?OUSE|SUB[ -]?PENTHOUSE|STUDIO|DUPLEX|TRIPLEX|LOFT|MAISONETTE|"
    r"开间|复式|跃层|顶层公寓", re.I
)
ROOM_FEATURE = re.compile(r"DDA|EN[ -]?SUITE", re.I)


def _style_family(label: str, rules: dict) -> bool:
    return any(label.casefold() == sample.casefold()
               for sample in rules.get("recognition_style", {}).get("unit_types", ()))


def _multiline_families(parts: list[Part], rules: dict) -> Iterator[tuple[list[Part], str]]:
    """Join known phrases across consecutive, aligned lines of one PDF block."""
    lines = defaultdict(list)
    for part in parts:
        lines[part.obj.block, part.obj.line].append(part)
    for (block, line), first in lines.items():
        second = lines.get((block, line + 1), ())
        if len(first) != 1 or len(second) != 1:
            continue
        a, b = first[0], second[0]
        label = normalize(f"{a.raw} {b.raw}")
        if not (
            re.fullmatch(DORM_STUDIO, label, re.I)
            or _style_family(label, rules)
        ):
            continue
        x, y = a.obj.direction
        u, v = b.obj.direction
        delta, gap = _project(a.chars[0]["origin"], b.chars[0]["origin"], (x, y))
        em = min(a.obj.size, b.obj.size)
        if x*u + y*v >= 0.98 and abs(delta) <= em and 0.5 * em <= gap <= 1.8 * em:
            yield [a, b], label


def _classify(
    parts: list[Part], label: str, pattern: re.Pattern, mapping: dict, rules: dict
) -> Candidate:
    obj = parts[0].obj
    angle = math.degrees(math.atan2(obj.direction[1], obj.direction[0]))
    style = (
        obj.font,
        round(obj.size / rules["size_step_pt"]),
        round(angle / rules["angle_step_deg"]),
    )
    m = pattern.match(label)
    value = (
        re.sub(r"^(?:NO\.?\s+|[:#：]\s*)", "", label[m.end() :].strip(), flags=re.I) if m else label
    )
    kind = "UNKNOWN"
    tags = {"UNKNOWN"}
    if AREA_LABEL.fullmatch(label):
        value, tags = label, {"AREA"}
    elif _style_family(label, rules):
        value, tags = label, {"UNIT_TYPE", "DWELLING_TYPE_WORD"}
    elif m and value and any(c.isalnum() for c in value):
        kind = mapping[m[1].upper()]
        tags = {kind}
    elif BEDROOM_TYPE.fullmatch(label):
        tags = {"UNIT_TYPE", "ROOM_DESCRIPTOR"}
    elif DWELLING_TYPE.fullmatch(label) or NUMBERED_DWELLING_TYPE.fullmatch(label):
        tags = {"UNIT_TYPE", "DWELLING_TYPE_WORD"}
    elif ROOM_FEATURE.fullmatch(label):
        tags = {"UNIT_TYPE", "ROOM_FEATURE"}
    elif any(c.isdigit() for c in label):
        tags.update(("UNIT_ID", "UNIT_TYPE"))
    elif (
        " " not in label
        and any(c.isalpha() for c in label)
        and (len(label) <= rules["short_label_chars"] or label.isupper())
    ):
        tags.update(("UNIT_ID", "UNIT_TYPE"))
    elif not m:
        kind, tags = "OTHER", {"OTHER"}
    candidate = Candidate(parts, label, value or label, kind, tags, _bounds(parts), style)
    if "UNIT_TYPE" in tags and _style_family(value, rules):
        candidate.hints["style_unit_type"] = True
        candidate.positive.append("符合自定义房型词汇")
    if "UNIT_ID" in tags and matches_number(
        value, rules.get("recognition_style", {}).get("unit_numbers", ())
    ):
        candidate.hints["style_unit_number"] = True
        candidate.positive.append("符合自定义住宅号样式，待上下文验证")
    if candidate.explicit:
        candidate.positive.append(f"显式前缀 {m[1]}")
        candidate.note = "需核对图例、上下文及空间归属"
    elif kind == "OTHER":
        candidate.status = "CONTEXT"
        candidate.note = "保留原文上下文"
    elif m:
        candidate.negative.append("孤立或残缺前缀")
    else:
        candidate.positive.append("开放格式标注，类别待定")
    if len(parts) > 1:
        candidate.positive.append(
            "同一原生文字行的面积片段" if "AREA" in tags else "多对象同向、同基线、间距符合规则"
        )
    if value.isdecimal() and not candidate.explicit:
        candidate.negative.append("裸数字禁止自动确认")
    return candidate



def _guest_tags(items, floor_code, rules):
    """Tie each native guest room tag to its own printed number and type."""
    tags = {}
    for (heading_id, heading), (number_id, number), (type_id, family) in zip(
        items, items[1:], items[2:]
    ):
        number_match = FFE_ROOM_NUMBER.fullmatch(number.normalized)
        if not (heading.normalized.upper() == "GUEST ROOM" and heading.visible
                and number.visible and family.visible and number_match
                and number_match["floor"].upper() == floor_code
                and QUOTED_TYPE.fullmatch(family.normalized)):
            continue
        x, y = heading.direction
        centers = [tuple((obj.bbox[i] + obj.bbox[i + 2]) / 2 for i in (0, 1))
                   for obj in (heading, number, family)]
        em = min(obj.size for obj in (heading, number, family))
        aligned = all(
            x * obj.direction[0] + y * obj.direction[1] >= math.cos(math.radians(rules["join_angle_deg"]))
            and abs(dx * x + dy * y) <= em
            and 0.4 * em <= dy * x - dx * y <= 1.8 * em
            for obj, (dx, dy) in zip(
                (number, family),
                ((b[0] - a[0], b[1] - a[1]) for a, b in zip(centers, centers[1:])),
            )
        )
        if aligned:
            tags[number_id] = {"heading_id": heading_id, "type_text_id": type_id}
    return tags



def detect(items: list[tuple[int, TextObject]], check: Assessment, rules: dict, *,
           guest_floor: str | None = None) -> list[Candidate]:
    """Infer page-relative annotation patterns, retaining competing categories."""
    if check.status not in (Status.USABLE, Status.REVIEW):
        return []
    pattern, mapping = _prefixes(rules)
    guest_tags = _guest_tags(items, guest_floor, rules) if guest_floor else {}
    guest_types = {tag["type_text_id"]: number_id for number_id, tag in guest_tags.items()}
    area_lines, parts = _join_area_lines(
        _pieces(items, pattern, mapping, rules, set(guest_types)), rules
    )
    families = [part for part in parts if part.text_id in guest_types]
    parts = [part for part in parts if part.text_id not in guest_types]
    multiline = list(_multiline_families(parts, rules))
    consumed = {(part.text_id, part.start, part.end) for group, _ in multiline for part in group}
    out = [
        _classify(group, label, pattern, mapping, rules)
        for group, label in [
            *_join([p for p in parts if (p.text_id, p.start, p.end) not in consumed],
                   mapping, rules),
            *area_lines, *multiline,
        ]
    ]
    out.extend(_classify([part], QUOTED_TYPE.fullmatch(normalize(part.raw))[1], pattern, mapping, rules)
               for part in families)
    out.sort(key=lambda c: (c.parts[0].text_id, c.parts[0].start))
    step = rules["grid_pt"]
    grid = defaultdict(list)
    for i, c in enumerate(out):
        grid[grid_cell(c.center, step)].append(i)
    styles = Counter(c.style for c in out)
    layouts = Counter()
    for c in out:
        if check.status == Status.REVIEW:
            c.negative.append("页面文本层待复核")
            c.hints["page_review"] = True
        c.hints.update(style=c.style, style_count=styles[c.style])
        if c.status == "CONTEXT":
            continue
        radius = rules["neighbor_em"] * c.obj.size
        for j in nearby(grid, c.center, radius, step):
            other = out[j]
            if other is c:
                continue
            descriptor = other.categories.intersection({"ROOM_DESCRIPTOR", "DWELLING_TYPE_WORD", "AREA"})
            # ENSUITE and DDA can also describe fittings or internal spaces.
            # Require a native two-line room tag before treating either as a type.
            if ("ROOM_FEATURE" in other.categories and ROOM_TAG.fullmatch(c.value)
                    and c.obj.block == other.obj.block and c.obj.line == other.obj.line + 1):
                descriptor = {"ROOM_FEATURE"}
            if not descriptor and (not other.explicit or other.kind == c.kind):
                continue
            delta, off = _project(c.center, other.center, c.obj.direction)
            if math.hypot(delta, off) > radius:
                continue
            if abs(delta) > rules["column_em"] * c.obj.size and c.obj.block != other.obj.block:
                continue
            if descriptor:
                if (
                    abs(delta) <= rules["alignment_em"] * c.obj.size
                    and not c.categories.intersection({"AREA", "ROOM_DESCRIPTOR", "DWELLING_TYPE_WORD", "ROOM_FEATURE"})
                    and any(s.isdigit() for s in c.value)
                ):
                    cue = next(iter(descriptor))
                    c.hints.setdefault("residential_context", []).append(
                        dict(ids=other.ids, kind=cue, distance_pt=round(math.hypot(delta, off), 3))
                    )
                    c.positive.append(
                        f"对齐的{'卧室描述' if cue != 'AREA' else '面积文字'} {other.ids}"
                    )
                continue
            role = "UNIT_ID" if other.kind == "UNIT_TYPE" else "UNIT_TYPE"
            signature = (c.style, other.style, role, c.obj.block == other.obj.block)
            layouts[signature] += 1
            c.hints.setdefault("neighbors", []).append(
                dict(
                    ids=other.ids,
                    role=role,
                    signature=signature,
                    distance_pt=round(math.hypot(delta, off), 3),
                )
            )
    for c in out:
        source = c.parts[0].text_id
        if guest_tags and FFE_ROOM_NUMBER.fullmatch(c.value):
            c.hints["ffe_room_tag_required"] = True
        if len(c.parts) == 1 and source in guest_tags:
            c.hints["guest_room_tag"] = guest_tags[source]
        if len(c.parts) == 1 and source in guest_types:
            c.hints["guest_room_number_text_id"] = guest_types[source]
        neighbors = c.hints.get("neighbors", [])
        for n in neighbors:
            count = layouts[n.pop("signature")]
            n["repeat_count"] = count
            c.positive.append(f"邻接语义文字 {n['ids']}，可能为 {n['role']}")
            if count >= rules["repeat_count"]:
                c.positive.append(f"相同字体、字号与布局关系出现 {count} 次")
        if len(neighbors) > 1:
            c.negative.append("多个邻接语义标注，归属冲突")
    return out


def apply_style_scope(candidates: list[Candidate], rules: dict) -> bool:
    """Keep only the user-declared role in the review queue of a single-field drawing."""
    mode = rules.get("recognition_style", {}).get("mode")
    if mode not in ("unit_number_only", "unit_type_only"):
        return True
    number_only = mode == "unit_number_only"
    target = "UNIT_ID" if number_only else "UNIT_TYPE"
    other = "UNIT_TYPE" if number_only else "UNIT_ID"
    for candidate in candidates:
        if candidate.status != "REVIEW":
            continue
        if number_only:
            supported = candidate.kind == target or candidate.hints.get("style_unit_number") or (
                ROOM_LABEL.fullmatch(candidate.value)
                and any(n["role"] == target for n in candidate.hints.get("neighbors", ()))
            )
        else:
            supported = candidate.kind == target or bool(candidate.categories & {
                "DWELLING_TYPE_WORD", "ROOM_FEATURE", "ROOM_DESCRIPTOR",
            })
        if candidate.kind == other or not supported:
            candidate.status = "CONTEXT"
            candidate.note = "保留原文，未纳入所选单类样式的复核"
            continue
        candidate.categories.discard(other)
        candidate.hints["style_single_role"] = target
        candidate.positive.append("用户声明图纸仅标注住宅号" if number_only else "用户声明图纸仅标注房型")
    return False
