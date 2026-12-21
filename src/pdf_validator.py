"""Conservative page diagnostics. No raster interpretation or OCR."""

import unicodedata
from collections import Counter

import pymupdf as fitz

from .models import Assessment, Location, Settings, Status, TextObject


def image_coverage(page: fitz.Page) -> float:
    """Union of clipped image bounding rectangles, in unrotated page space."""
    bounds = page.rect * page.derotation_matrix
    events = []
    for image in page.get_image_info():
        rect = fitz.Rect(image["bbox"]) & bounds
        if not rect.is_empty:
            events.extend([(rect.x0, 1, rect.y0, rect.y1), (rect.x1, -1, rect.y0, rect.y1)])
    active = Counter()
    area, last_x = 0.0, bounds.x0
    for x, change, y0, y1 in sorted(events):
        if x > last_x:
            bottom = bounds.y0
            for start, end in sorted(active):
                area += (x - last_x) * max(0, end - max(bottom, start))
                bottom = max(bottom, end)
        active[y0, y1] += change
        if not active[y0, y1]:
            del active[y0, y1]
        last_x = x
    return min(1.0, area / bounds.get_area())


def suspicious(c: str) -> bool:
    """Unknown Unicode, controls and private glyphs require inspection."""
    return c == "\ufffd" or unicodedata.category(c) in {"Co", "Cc", "Cn", "Cs"}


def assess(page: fitz.Page, objects: list[TextObject], lines: dict[str, str],
           location: Location, settings: Settings) -> Assessment:
    """Absence of legible body text overrides positive page-level evidence."""
    paths = len(page.get_cdrawings())
    coverage = image_coverage(page)
    body = {key: value for key, value in lines.items() if key not in location.evidence["lines"]}
    chars = "".join(lines.values()).replace(" ", "")
    content = "".join(body.values()).replace(" ", "")
    bad = sum(map(suspicious, chars))
    fraction = max(bad / max(len(chars), 1), sum(map(suspicious, content)) / max(len(content), 1))
    fonts = sorted({o.font for o in objects if o.visible and any(map(suspicious, o.raw))})
    metrics = dict(vector_paths=paths, image_coverage=coverage, spans=len(objects),
                   visible_lines=len(lines), body_lines=len(body), bad_chars=bad,
                   suspicious_fonts=fonts, bad_fraction=fraction,
                   invisible_spans=sum(not o.visible for o in objects))
    if not chars:
        return Assessment(Status.UNAVAILABLE, ["文本层不可用，未检出可见原生文字"], metrics)
    if fraction >= settings.max_bad_char_fraction:
        return Assessment(Status.CORRUPTED, ["文本层不可用，替换字符或异常编码比例过高"], metrics)
    if not content:
        return Assessment(Status.UNAVAILABLE, ["文本层不可用，仅见标题或图签信息"], metrics)

    reasons = []
    if bad or any(not o.font for o in objects):
        reasons.append("存在异常字符或缺失字体名")
    if len(body) < settings.min_body_lines:
        reasons.append("可见正文行数不足")
    if not any(c.isalpha() for c in content):
        reasons.append("正文缺少文字上下文，可能仅尺寸可读")
    if paths < settings.min_vector_paths:
        reasons.append("矢量路径不足")
    if paths > len(body) * settings.max_paths_per_body_line:
        reasons.append("矢量路径密集而文字稀少，需核对轮廓化风险")
    if coverage >= settings.max_image_coverage:
        reasons.append("图片覆盖较高，需核对原生正文完整性")
    if metrics["invisible_spans"]:
        reasons.append("存在不可见文本")
    if page.parent.is_repaired:
        reasons.append("PDF 经阅读器修复，需核对完整性")
    if reasons:
        return Assessment(Status.REVIEW, reasons, metrics)
    return Assessment(Status.USABLE, ["检出可见正文和矢量路径，未触发风险规则"], metrics)


def aggregate(statuses: list[Status]) -> Status:
    """Preserve mixed outcomes, including a mixture of different failure modes."""
    if not statuses:
        return Status.ERROR
    if len(set(statuses)) == 1:
        return statuses[0]
    if Status.USABLE in statuses:
        return Status.PARTIAL
    if Status.ERROR in statuses:
        return Status.ERROR
    if Status.REVIEW in statuses:
        return Status.REVIEW
    return Status.CORRUPTED
