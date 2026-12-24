"""Explainable semantic exclusions and local architectural context warnings."""

import math
import re
from collections import defaultdict

from .candidate_detector import AREA_LABEL, Candidate, grid_cell, nearby
from .pdf_validator import MAX_CANDIDATE_IMAGE_COVERAGE
from .text_extractor import normalize

# Only whole, qualified annotations can be excluded by semantic evidence.
N = r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
CODE = r"[\w.\-/]+"
QUALIFIED = [
    ("AREA", rf"(?:AREA|GFA|INT(?:ERNAL)?|EXT(?:ERNAL)?|面积)\s*[:=]?\s*{N}\s*(?:M2|SQ\.?\s*M|FT2|平方米)", "面积字段、数值和单位"),
    ("DIMENSION", rf"{N}\s*[X×]\s*{N}\s*(?:MM|CM|毫米|厘米)", "成对尺寸及长度单位"),
    ("AXIS", r"(?:GRID(?: LINE)?|AXIS|轴线|轴号)\s*[:#-]?\s*([A-Z]?\d+[A-Z]?|[A-Z])|[A-Z0-9]+轴", "轴线字段与编号"),
    ("DOOR_WINDOW", r"(?:DOOR|WINDOW|门号|窗号)\s*(?:NO\.?|编号|[:#])\s*[A-Z0-9.-]+", "门窗字段与编号"),
    ("TITLE", r"(?:[A-Z][A-Z -]+ DETAIL(?:\s+\d+)?|(?:节点|楼梯|门窗|墙身)详图(?:\s*\d+)?)", "构件详图标题"),
    ("STAIR", rf"(?:(?:FIRE|EXIT|ESCAPE)\s+)?STAIR(?:S|CASE)?(?:\s+{CODE})?|(?:消防|疏散)?楼梯(?:间)?\s*[-#]?\d*", "楼梯名称或编号"),
    ("CORRIDOR", rf"(?:(?:COMMON|PUBLIC|INTERNAL)\s+)?(?:CORRIDOR|HALLWAY)(?:\s+{CODE})?|(?:公共)?走廊\s*[-#]?\d*", "走廊名称或编号"),
    ("ELEVATION", rf"(?:RL|FFL|FSL|SSL|标高)\s*[.:=]?\s*{N}(?:\s*(?:M|AHD|M AHD))?", "标高字段及高程值"),
    ("SCALE", r"(?:SCALE|比例尺?)\s*[:=]?\s*1\s*:\s*\d+(?:\s*@\s*A[0-5])?", "比例字段与图幅"),

    ("AREA", rf"{N}\s*(?:M2|M\^2|SQ\.?\s*M|SQM|平方米|SF|FT2)", "数值附明确面积单位"),
    ("DIMENSION", rf"{N}\s*(?:MM|CM|毫米|厘米)|{N}\s+(?:METRES?|METERS?|米)", "数值附明确长度单位"),
    ("DIMENSION", rf"(?:DIM(?:ENSION)?|尺寸)\s*[:=]?\s*{N}", "显式尺寸标注"),
    ("ELEVATION", rf"(?:RL|FFL|SSL|TOS|标高)\s*[:=]?\s*{N}(?:\s*M)?", "标高前缀与数值"),
    ("SCALE", rf"(?:SCALE|比例尺)\s*[:=]?\s*1\s*:\s*{N}", "明确比例尺说明"),
    ("AXIS", rf"(?:GRID|AXIS|轴号)\s*[:#-]?\s+{CODE}", "显式轴号标注"),
    ("DOOR_WINDOW", rf"(?:DOOR|WINDOW|门号|窗号)\s+(?:NO\.?\s*)?{CODE}", "显式门窗标注"),
    ("STAIR", rf"(?:STAIR(?:S|CASE)?|楼梯)\s+{CODE}", "楼梯语义与编号"),
    ("CORRIDOR", rf"(?:CORRIDOR|HALLWAY|走廊)\s+{CODE}", "走廊语义与编号"),
    (
        "DRAWING",
        rf"(?:(?:DRAWING|SHEET|DWG)\s*(?:NO\.?|#)|图号)\s*[:：]?\s*{CODE}",
        "图号前缀与索引",
    ),
    ("REVISION", rf"(?:REV\.?|REVISION|修订)\s*[:：]?\s+{CODE}", "修订前缀与编号"),
    (
        "TITLE",
        rf"(?:LEVEL\s+\d+|GROUND FLOOR|BASEMENT\s+\d+)(?:\s+FLOOR PLAN)?|(?:DETAIL|详图)\s+{CODE}|\d+楼平面图",
        "完整楼层或详图标题",
    ),
]
RULES = [(tag, re.compile(pattern, re.I), reason) for tag, pattern, reason in QUALIFIED]
LEGEND = re.compile(r"\b(?:LEGEND|SYMBOLS?|EXAMPLE|SAMPLE)\b|图例|示例", re.I)
INLINE = re.compile(
    r"^(?:LEGEND|EXAMPLE|SAMPLE|图例|示例)\s*[:：-]?\s*(?:UNIT|TYPE|APT|房号|房型)\s*\S+", re.I
)
FIELD = re.compile(
    r"^(?:(?:ROOM|UNIT|APARTMENT)\s+(?:NAME|TYPE|NUMBER|NO\.?)|.*SEQUENCE NUMBER|示例编号|房型示例)$",
    re.I,
)
CONTEXT = {
    "AXIS": r"(?:GRID|AXIS|轴号)",
    "DOOR_WINDOW": r"(?:WINDOW|DOOR|门号|窗号)",
    "STAIR": r"(?:STAIRS?|STAIRCASE|楼梯)",
    "CORRIDOR": r"(?:CORRIDOR|HALLWAY|走廊)",
    "ELEVATION": r"(?:FFL|SSL|RL|标高)",
    "DIMENSION": r"(?:DIMENSIONS?|DIMS?|尺寸|MM|CM)",
    "REVISION": r"(?:REVISION|REV\.?|修订)",
    "DRAWING": r"(?:(?:DRAWING|SHEET) (?:NO\.?|NUMBER)|图号)",
    "TITLE": r"(?:DETAIL|SECTION|ELEVATION|详图)",
}
HINTS = [(k, re.compile(v, re.I)) for k, v in CONTEXT.items()]


def _relative(origin: Candidate, target: Candidate) -> tuple[float, float]:
    """Local reading coordinates allow rotated plans and rotated legends."""
    dx, dy = target.center[0] - origin.center[0], target.center[1] - origin.center[1]
    u, v = origin.obj.direction
    return dx * u + dy * v, dy * u - dx * v


def _exclude(c: Candidate, tag: str, reason: str) -> None:
    c.categories.add(tag)
    c.negative.append(reason)
    if c.hints.get("page_review") or (c.explicit and tag != "LEGEND"):
        c.note = "页面或语义冲突，保留人工核对"
        return
    c.status = "EXCLUDED"
    c.exclusion = reason
    c.note = "仅排除此处文字，未删除来源"


def _semantic(c: Candidate) -> None:
    text = normalize(c.obj.raw)
    if INLINE.search(text):
        _exclude(c, "LEGEND", "原文明确将标注列为图例或示例")
        return
    if LEGEND.search(text):
        c.categories.add("LEGEND")
        c.negative.append("原文含图例或示例词")
    if AREA_LABEL.fullmatch(c.label):
        c.hints["qualified_noise"] = "AREA"
        _exclude(c, "AREA", "面积数值与明确单位组成同一标注")
        return
    for tag, pattern, reason in RULES:
        if pattern.fullmatch(text):
            c.hints["qualified_noise"] = tag
            _exclude(c, tag, reason)
            return
    if re.fullmatch(r"1\s*:\s*\d+(?:\.\d+)?", text):
        c.categories.add("SCALE")
        c.negative.append("比值写法，可能是坡度或比例尺")
    if re.fullmatch(r"[DW][-.]?\d[\w.-]*", c.value, re.I):
        c.categories.add("DOOR_WINDOW")
        c.negative.append("与门窗编码样式相近，前缀不足以排除")
    if "ROOM_DESCRIPTOR" in c.categories:
        c.negative.append("卧室数量描述，未证实为房型代码")
    if re.search(r"\b(?:DETAIL|FACADE|SECTION|ELEVATION|FLOOR PLAN)\b|详图|平面图", text, re.I):
        c.categories.add("TITLE")
        c.negative.append("原文含图名或详图词")
    if c.explicit and re.search(
        r"\b(?:DOOR|WINDOW|SEQUENCE NUMBER|ONLY|SYMBOL|TYPES)\b", text, re.I
    ):
        c.negative.append("前缀位于字段说明或设备上下文，需复核")
        c.categories.add("OTHER")


def _legend(c: Candidate, headings: list[Candidate], fields: list[Candidate], cfg: dict) -> None:
    """Require header plus an aligned field definition before excluding an example."""
    for heading in headings:
        if c is heading:
            continue
        u, v = _relative(heading, c)
        em = heading.obj.size
        if not (0 <= v <= cfg["legend_depth_em"] * em and abs(u) <= cfg["legend_width_em"] * em):
            continue
        evidence = []
        for field in fields:
            if field is c:
                continue
            x, y = _relative(heading, field)
            if 0 <= y <= cfg["legend_depth_em"] * em and abs(x) <= cfg["legend_width_em"] * em:
                evidence.append(field)
        if math.hypot(u, v) <= cfg["legend_near_em"] * em or evidence:
            c.categories.add("LEGEND")
            c.negative.append(f"图例标题 {heading.ids} 附近，检查标注归属")
            c.hints.setdefault("legend_headings", []).extend(heading.ids)
        for field in evidence:
            along, across = _relative(field, c)
            if abs(along) > cfg["legend_field_em"] * em or abs(across) > cfg["legend_row_em"] * em:
                continue
            c.hints.setdefault("legend_fields", []).extend(field.ids)
            if (
                len({(f.obj.block, f.obj.line) for f in evidence})
                >= max(2, cfg["legend_min_fields"])
                and abs(sum(a * b for a, b in zip(field.obj.direction, c.obj.direction)))
                >= math.cos(math.radians(cfg["join_angle_deg"]))
                and (c.explicit or any(s.isdigit() for s in c.value))
            ):
                _exclude(
                    c,
                    "LEGEND",
                    f"图例标题 {heading.ids} 下存在多行字段说明，文字与字段 {field.ids} 同行",
                )
                return


def apply(candidates: list[Candidate], cfg: dict) -> None:
    """Proximity and code shape alone never remove a potential dwelling label."""
    grid = defaultdict(list)
    step = cfg["grid_pt"]
    fields, headings = [], []
    for i, c in enumerate(candidates):
        _semantic(c)
        text = normalize(c.obj.raw)
        if FIELD.fullmatch(c.label):
            fields.append(c)
        if LEGEND.search(text) and not c.explicit:
            headings.append(c)
        for tag, pattern in HINTS:
            if pattern.fullmatch(text):
                grid[grid_cell(c.center, step)].append((tag, i))
    for c in candidates:
        if c.status != "REVIEW":
            continue
        _legend(c, headings, fields, cfg)
        radius = c.obj.size * cfg["context_em"]
        for tag, i in nearby(grid, c.center, radius, step):
            other = candidates[i]
            if other is not c and math.dist(c.center, other.center) <= radius:
                c.categories.add(tag)
                c.negative.append(f"邻接 {tag} 语义文字 {other.ids}，仅提示风险")


ADDRESS = re.compile(r"^NO\.\s*\d|\b(?:STREET|PARADE|AVENUE|LANE)$|\bCAR\s*PARK\b", re.I)
ORDINARY_LABEL = re.compile(
    r"(?:TOILETS?|MUSIC|KITCHEN|BATHROOM|LAUNDRY|BALCONY|STORE|STORAGE|LOBBY|"
    r"ENTRY|OFFICE|GARDEN|TERRACE|PLANT|LIFTS?|VOID|ROOF|BEDROOM|LIVING|DINING|"
    r"STUDY|GROUND|BASEMENT|DATE|COPYRIGHT|OPTIONAL|SCHEDULED|10\s+LONDON)", re.I
)


DRAWING_TYPE_LABEL = re.compile(r"TYPE\s+(?:SIGN|TAG|PLAN)(?:\s*-)?", re.I)


def filter_review_queue(candidates, page_bounds, cfg, image_coverage=0, *, page_rotation=0,
                        image_filter_applied=None):
    """Apply hard screening and record independent scoring evidence."""
    if image_filter_applied is None:
        image_filter_applied = image_coverage > MAX_CANDIDATE_IMAGE_COVERAGE
    margin = cfg.get("page_edge_fraction", 0.08)
    limit = cfg.get("max_label_chars", 16)
    for c in candidates:
        if c.status != "REVIEW" and not (image_filter_applied and c.status == "CONTEXT"):
            continue
        label = normalize(c.label)
        x, y = c.center
        dx, dy = c.obj.direction
        direction = math.degrees(math.atan2(dy, dx)) + page_rotation
        angle = abs((direction + 90) % 180 - 90)
        address = bool(ADDRESS.search(label))
        room_type = bool(c.categories.intersection({"DWELLING_TYPE_WORD", "ROOM_FEATURE"}))
        reasons = []
        if image_filter_applied and not (
            c.hints.get("image_backed_room_tag") or c.hints.get("image_backed_room_family")
        ):
            reasons.append(f"页面图片覆盖率 {image_coverage:.1%} 超过 {MAX_CANDIDATE_IMAGE_COVERAGE:.0%}")
        verified_multiline = (c.hints.get("native_room_family") and len(c.parts) > 1
                              and all(2 <= len(normalize(part.raw)) <= limit for part in c.parts))
        if not 2 <= len(label) <= limit and not verified_multiline:
            reasons.append(f"标注长度 {len(label)} 超出 2–{limit} 字符")
        if angle > 15 + 1e-6:
            reasons.append(f"文字与水平夹角 {angle:.1f}° 超过 15°")
        if DRAWING_TYPE_LABEL.fullmatch(label):
            reasons.append("图纸、标识或图例用语")
        if not c.explicit and ORDINARY_LABEL.fullmatch(label):
            reasons.append("普通英文图纸标注")
        if reasons:
            c.status = "EXCLUDED"
            c.exclusion = "；".join(reasons)
            c.negative.extend(reasons)
            c.note = "按项目筛选规则排除，保留来源供复核"
            continue
        edge = (min(x - page_bounds.x0, page_bounds.x1 - x) < page_bounds.width * margin
                or min(y - page_bounds.y0, page_bounds.y1 - y) < page_bounds.height * margin)
        c.hints["candidate_screen"] = dict(address=address, room_type=room_type,
                                           peripheral=edge, large_font=c.obj.size > 20)
