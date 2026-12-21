"""Native linework, dimension chains and conservative page-local calibration."""

import math
import re
from collections import defaultdict
from dataclasses import dataclass
from statistics import median
from typing import Iterator, NamedTuple

import pymupdf as fitz

from .candidate_detector import Candidate, grid_cell, nearby
from .text_extractor import normalize

NUMBER = re.compile(r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")
UNIT_MM = {"mm": 1, "cm": 10, "m": 1000, "in": 25.4, "ft": 304.8}
RATIO = re.compile(r"(?<![\d.])1\s*[:：]\s*(\d+(?:\.\d+)?)(?![\d.])")
DECLARATION = re.compile(
    r"(?:\b(?:DIMENSIONS?|DIMS?|UNITS?)\s*(?:ARE\s+)?(?:IN\s+|[:=]\s*)"
    r"|尺寸单位\s*[:：]?\s*)(millimet(?:er|re)s?|centimet(?:er|re)s?|met(?:er|re)s?|"
    r"mm|cm|m|ft|inches|in|feet|毫米|厘米|米)\b",
    re.I,
)


def _unit(token: str) -> str:
    word = token.lower()
    if word in UNIT_MM:
        return word
    if word.startswith("milli") or word == "毫米":
        return "mm"
    if word.startswith("centi") or word == "厘米":
        return "cm"
    return {"feet": "ft", "inches": "in"}.get(word, "m")


def calibration(lines: dict[str, str]) -> dict:
    """Collect declarations without equating a ratio, slope, or PDF point with mm."""
    ratios, units, evidence = set(), set(), {}
    for key, raw in lines.items():
        text = normalize(raw)
        rs = [float(x) for x in RATIO.findall(text)]
        us = [_unit(x) for x in DECLARATION.findall(text)]
        nts = re.search(r"\bN\.?T\.?S\.?\b|NOT TO SCALE|不按比例", text, re.I)
        if rs or us or nts:
            evidence[key] = raw
            ratios.update(rs)
            units.update(us)
            if nts:
                ratios.add(0)
    reason = None
    if len(ratios) != 1 or min(ratios) <= 0 or not math.isfinite(min(ratios)):
        reason = "比例尺缺失、多义或非按比例绘制"
    elif len(units) != 1:
        reason = "尺寸单位未明确或冲突"
    return dict(
        ratios=sorted(ratios),
        units=sorted(units),
        evidence=evidence,
        reason=reason,
        trusted=False,
        consistent_intervals=0,
    )


class Segment(NamedTuple):
    a: tuple
    b: tuple
    dx: float
    dy: float
    length: float
    width: float
    path_id: int


class LineIndex:
    """Uniform grid over sampled segments; exact distances remove false hits."""

    def __init__(self, page: fitz.Page, cfg: dict):
        self.step = cfg["segment_grid_pt"]
        self.cells = defaultdict(list)
        self.bubbles = []
        for path in page.get_cdrawings():
            items = path["items"]
            seq = path.get("seqno")
            if any(item[0] == "c" for item in items):
                rect = fitz.Rect(path["rect"])
                if min(rect.width, rect.height) > 0 and max(rect.width, rect.height) <= (
                    cfg["bubble_ratio"] * min(rect.width, rect.height)
                ):
                    self.bubbles.append((rect, seq))
            if path.get("type") == "f":
                continue
            for item in items:
                if item[0] == "l":
                    self.add(item[1], item[2], path, cfg)
                elif item[0] == "re":
                    r = fitz.Rect(item[1])
                    corners = [tuple(p) for p in (r.tl, r.tr, r.br, r.bl, r.tl)]
                    for a, b in zip(corners, corners[1:]):
                        self.add(a, b, path, cfg)

    def add(self, a: tuple, b: tuple, path: dict, cfg: dict) -> None:
        length = math.dist(a, b)
        if not math.isfinite(length) or length < cfg["segment_min_pt"]:
            return
        dx, dy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
        line = Segment(a, b, dx, dy, length, path.get("width") or 0, path.get("seqno"))
        steps = math.ceil(length / self.step)
        last = None
        for i in range(steps + 1):
            t = length * i / steps
            key = grid_cell((a[0] + dx * t, a[1] + dy * t), self.step)
            if key != last:
                self.cells[key].append(line)
                last = key

    def around(self, point: tuple, radius: float) -> Iterator[tuple[Segment, float, float]]:
        seen = set()
        for s in nearby(self.cells, point, radius + self.step / 2, self.step):
            if id(s) in seen:
                continue
            seen.add(id(s))
            x, y = point[0] - s.a[0], point[1] - s.a[1]
            u = x * s.dx + y * s.dy
            if not -radius <= u <= s.length + radius:
                continue
            v = abs(x * s.dy - y * s.dx)
            distance = math.hypot(v, max(-u, 0, u - s.length))
            if distance <= radius:
                yield s, u, distance


def _end(index: LineIndex, s: Segment, point: tuple, em: float, cfg: dict) -> dict:
    """Test transverse extensions, short oblique slashes and paired arrow wings."""
    extension, ticks, slopes = set(), set(), set()
    for t, _, _ in index.around(point, em * cfg["endpoint_em"]):
        dot = abs(s.dx * t.dx + s.dy * t.dy)
        if dot <= math.sin(math.radians(cfg["line_angle_deg"])):
            if t.length >= em * cfg["extension_min_em"]:
                extension.add(t.path_id)
        elif t.length <= em * cfg["tick_max_em"] and dot <= math.cos(
            math.radians(cfg["tick_min_angle_deg"])
        ):
            ticks.add(t.path_id)
            slopes.add((s.dx * t.dy - s.dy * t.dx) * (s.dx * t.dx + s.dy * t.dy) > 0)
    return dict(extensions=sorted(extension), ticks=sorted(ticks), paired_wings=len(slopes) > 1)


def _geometry(c: Candidate, index: LineIndex, cfg: dict) -> dict:
    em = c.obj.size
    ux, uy = c.obj.direction
    wall = None
    options = []
    for s, u, distance in index.around(c.center, em * cfg["line_radius_em"]):
        if s.length >= cfg["wall_min_length_em"] * em and s.width >= cfg["wall_min_width_pt"]:
            wall = distance if wall is None else min(distance, wall)
            continue
        dot = abs(s.dx * ux + s.dy * uy)
        if (
            dot < math.cos(math.radians(cfg["line_angle_deg"]))
            or s.length < cfg["line_min_em"] * em
        ):
            continue
        if abs(u / s.length - 0.5) > cfg["midpoint_fraction"]:
            continue
        ends = [_end(index, s, p, em, cfg) for p in (s.a, s.b)]
        marks = sum(bool(e[k]) for e in ends for k in ("ticks", "extensions"))
        options.append((marks, -distance, s, ends, dot))
    data = dict(wall_distance_pt=wall, plausible_lines=len(options))
    if options:
        marks, negdist, s, ends, dot = max(options, key=lambda opt: opt[:2])
        data.update(
            path_id=s.path_id,
            line=[s.a, s.b],
            length_pt=s.length,
            distance_pt=-negdist,
            ends=ends,
            marks=marks,
            angle_error_deg=math.degrees(math.acos(min(1, dot))),
            ambiguous_line=sum(opt[0] == marks for opt in options) > 1,
        )
    return data


@dataclass
class Measurement:
    item: Candidate
    data: dict
    value: float


def _chains(measurements: list[Measurement], cfg: dict) -> None:
    """Find aligned runs and parallel neighbors relative to each text direction."""
    grid = defaultdict(list)
    step = cfg["segment_grid_pt"]
    for i, m in enumerate(measurements):
        grid[grid_cell(m.item.center, step)].append(i)
    for i, m in enumerate(measurements):
        c, d = m.item, m.data
        aligned, parallel, shared = [], [], []
        x, y = c.center
        ux, uy = c.obj.direction
        em = c.obj.size
        reach = cfg["chain_reach_em"] * em
        for j in nearby(grid, c.center, reach, step):
            if j == i:
                continue
            n = measurements[j]
            vx, vy = n.item.obj.direction
            if abs(ux * vx + uy * vy) < math.cos(math.radians(cfg["line_angle_deg"])):
                continue
            a, b = n.item.center
            along = abs((a - x) * ux + (b - y) * uy)
            across = abs((a - x) * uy - (b - y) * ux)
            if along > reach:
                continue
            if across <= cfg["alignment_em"] * em and along > em:
                aligned.extend(n.item.ids)
                if (
                    d.get("marks")
                    and n.data.get("marks")
                    and any(
                        math.dist(p, q) <= cfg["endpoint_em"] * em
                        for p in d["line"]
                        for q in n.data["line"]
                    )
                ):
                    shared.extend(n.item.ids)
            elif (
                cfg["alignment_em"] * em < across <= cfg["parallel_em"] * em
                and d.get("marks")
                and n.data.get("marks")
            ):
                parallel.extend(n.item.ids)
        d.update(aligned_text_ids=aligned, parallel_text_ids=parallel, shared_ends=shared)


def _style(c: Candidate, cfg: dict) -> tuple:
    chars = [ch for p in c.parts for ch in p.chars if ch["c"].isdigit()]
    steps = [math.dist(a["origin"], b["origin"]) / c.obj.size for a, b in zip(chars, chars[1:])]
    return (*c.style, round(median(steps) / cfg["spacing_step_em"]) if steps else None)


def _calibrate(ms: list[Measurement], scale: dict, cfg: dict) -> None:
    if scale["reason"]:
        return
    ratio, unit = scale["ratios"][0], scale["units"][0]
    agreeing, disagreeing = set(), set()
    for m in ms:
        d = m.data
        if "line" not in d or not m.value:
            continue
        expected = d["length_pt"] * 25.4 / 72 * ratio / UNIT_MM[unit]
        error = abs(expected - m.value) / abs(m.value)
        d.update(
            expected=expected,
            unit=unit,
            relative_error=error,
            matches_scale=error <= cfg["scale_error_fraction"],
        )
        if (
            d["marks"] == 4
            and not d["ambiguous_line"]
            and not m.item.explicit
            and not m.item.hints.get("neighbors")
            and not m.item.hints.get("residential_context")
        ):
            target = agreeing if d["matches_scale"] else disagreeing
            target.add(tuple(sorted(d["line"])))
    scale["consistent_intervals"] = len(agreeing)
    scale["conflicting_intervals"] = len(disagreeing)
    if disagreeing or len(agreeing) < max(2, cfg["calibration_min_matches"]):
        scale["reason"] = "独立尺寸线校准不足或冲突"
    else:
        scale["trusted"] = True


def analyze(page: fitz.Page, candidates: list[Candidate], lines: dict[str, str], cfg: dict) -> dict:
    """Only independent corroborated geometry can exclude an unqualified number."""
    scale = calibration(lines)
    index = LineIndex(page, cfg)
    ms = []
    for c in candidates:
        if c.obj.size <= 0 or c.status == "EXCLUDED":
            continue
        if NUMBER.fullmatch(c.value):
            value = float(c.value.replace(",", ""))
            if math.isfinite(value):
                ms.append(Measurement(c, _geometry(c, index, cfg), value))
        if c.status == "REVIEW":
            for rect, seq in index.bubbles:
                if (
                    cfg["bubble_min_em"] * c.obj.size
                    <= rect.width
                    <= cfg["bubble_max_em"] * c.obj.size
                    and fitz.Point(*c.center) in rect
                ):
                    c.categories.add("AXIS")
                    c.negative.append(f"文字中心位于近圆形曲线路径 {seq} 内，可能为轴号")
                    break
    _chains(ms, cfg)
    _calibrate(ms, scale, cfg)
    styles = {
        _style(c, cfg)
        for c in candidates
        if c.status == "EXCLUDED" and "DIMENSION" in c.categories and c.obj.size > 0
    }
    for m in ms:
        c, d = m.item, m.data
        c.hints["dimension"] = d
        d["calibration"] = scale["reason"] or "多段反算一致"
        d["spacing_class"] = _style(c, cfg)[-1]
        if (
            d.get("marks", 0) >= 3
            or d["shared_ends"]
            or (d.get("marks") and len(d["aligned_text_ids"]) >= cfg["repeat_count"] - 1)
        ):
            c.categories.add("DIMENSION")
            c.negative.append("邻近带端点特征的平行线或共线数字组")
        if d.get("marks") == 4 and d["shared_ends"] and not d["ambiguous_line"]:
            if (
                scale["trusted"]
                and d.get("matches_scale")
                and not c.explicit
                and not c.hints.get("neighbors")
                and not c.hints.get("residential_context")
                and not c.categories.intersection(
                    {"LEGEND", "AXIS", "DOOR_WINDOW", "STAIR", "CORRIDOR"}
                )
                and d["wall_distance_pt"] is None
                and not c.hints.get("page_review")
            ):
                c.status = "EXCLUDED"
                c.exclusion = "双端延长线及斜标、相连尺寸链和多段比例反算一致"
                c.note = "保留线段端点、误差与来源证据"
                styles.add(_style(c, cfg))
            else:
                c.negative.append("尺寸链几何较强，比例或语义仍需复核")
    for m in ms:
        c, d = m.item, m.data
        if c.status == "REVIEW" and _style(c, cfg) in styles:
            d["dimension_style"] = True
            c.categories.add("DIMENSION")
            c.negative.append("与已排除尺寸的字体、字号、方向及字距分组一致，仅作风险提示")
    return scale
