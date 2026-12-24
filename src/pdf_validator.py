"""Diagnose native page content and measure raster coverage without OCR."""

import unicodedata
from collections import Counter, defaultdict

import pymupdf as fitz

from .models import Assessment, Location, Settings, Status, TextObject


MAX_CANDIDATE_IMAGE_COVERAGE = 0.8
FULL_PAGE_BACKGROUND_COVERAGE = 0.95


def _union_coverage(rects: list[fitz.Rect], bounds: fitz.Rect) -> float:
    """Measure a union of clipped rectangles without double-counting overlaps."""
    events = []
    for rect in rects:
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
    return min(1.0, area / bounds.get_area()) if events else 0.0


def _bottom_images(page: fitz.Page, images: list[dict], rects: list[fitz.Rect],
                   bounds: fitz.Rect) -> int:
    """Find a bottom image or set of tiles painted before the native overlay."""
    leading = []
    for operation, bbox in page.get_bboxlog():
        if operation == "ignore-text":
            continue
        if operation != "fill-image":
            break
        leading.append(bbox)
    # Image block numbers are unrelated to paint order. Verify the placements
    # against the paint log before discarding any raster coverage.
    count = len(leading)
    if (count and leading == [im["bbox"] for im in images[:count]]
            and _union_coverage(rects[:count], bounds) >= FULL_PAGE_BACKGROUND_COVERAGE):
        return count
    return 0


def _blank_image(block: dict) -> str | None:
    """Check for exact white or zero opacity in decoded image channels."""
    if mask := block.get("mask"):
        alpha = fitz.Pixmap(mask)
        if not any(alpha.samples):
            return "zero_alpha_mask"
    pix = fitz.Pixmap(block["image"])
    if pix.alpha and not any(pix.samples[pix.n - 1::pix.n]):
        return "fully_transparent"
    if pix.colorspace is None:
        return None
    if pix.colorspace.n not in (1, 3):
        pix = fitz.Pixmap(fitz.csRGB, pix)
    samples = pix.samples
    if not pix.alpha:
        return "white" if samples.count(255) == len(samples) else None
    # MuPDF stores colour channels premultiplied by alpha.
    alpha = samples[pix.n - 1::pix.n]
    return "white" if all(samples[i::pix.n] == alpha for i in range(pix.n - 1)) else None


def _image_metrics(page: fitz.Page, native_overlay: bool) -> dict:
    bounds = page.rect * page.derotation_matrix
    images = page.get_image_info()
    rects = [fitz.Rect(im["bbox"]) & bounds for im in images]
    raw = _union_coverage(rects, bounds)
    bottom = (_bottom_images(page, images, rects, bounds)
              if native_overlay and raw >= FULL_PAGE_BACKGROUND_COVERAGE else 0)
    remaining = [(im, rect) for im, rect in zip(images[bottom:], rects[bottom:], strict=True)
                 if not rect.is_empty]
    counts = Counter()
    if bottom:
        counts["bottom_background"] = bottom
    retained = []
    if remaining:
        # Extract the image and its own mask together. A PDF can reuse the
        # same colour samples with different masks at different placements.
        clip = fitz.Rect()
        for im, _ in remaining:
            clip |= fitz.Rect(im["bbox"])
        blocks = defaultdict(list)
        for block in page.get_text("dict", flags=fitz.TEXT_PRESERVE_IMAGES, clip=clip)["blocks"]:
            if block["type"] == 1:
                blocks[block["bbox"], block["transform"]].append(block)
        placements = Counter((im["bbox"], im["transform"]) for im, _ in remaining)
        for im, rect in remaining:
            key = im["bbox"], im["transform"]
            reason = None
            if len(blocks[key]) == placements[key]:
                block = blocks[key].pop()
                placements[key] -= 1
                try:
                    reason = _blank_image(block)
                except (RuntimeError, ValueError):
                    counts["unclassified"] += 1
            else:
                counts["unclassified"] += 1
            if reason:
                counts[reason] += 1
            else:
                retained.append(rect)
    return dict(raw_image_coverage=raw, image_coverage=_union_coverage(retained, bounds),
                image_placements=len(images), excluded_image_placements={
                    reason: count for reason, count in counts.items() if reason != "unclassified"
                }, unclassified_image_placements=counts["unclassified"])


def image_coverage(page: fitz.Page) -> float:
    """Effective raster coverage without any classification of native overlays."""
    return _image_metrics(page, native_overlay=False)["image_coverage"]


def suspicious(c: str) -> bool:
    """Unknown Unicode, controls and private glyphs require inspection."""
    return c == "\ufffd" or unicodedata.category(c) in {"Co", "Cc", "Cn", "Cs"}


def assess(page: fitz.Page, objects: list[TextObject], lines: dict[str, str],
           location: Location, settings: Settings) -> Assessment:
    """Absence of legible body text overrides positive page-level evidence."""
    paths = len(page.get_cdrawings())
    body = {key: value for key, value in lines.items() if key not in location.evidence["lines"]}
    chars = "".join(lines.values()).replace(" ", "")
    content = "".join(body.values()).replace(" ", "")
    bad = sum(map(suspicious, chars))
    fraction = max(bad / max(len(chars), 1), sum(map(suspicious, content)) / max(len(content), 1))
    fonts = sorted({o.font for o in objects if o.visible and any(map(suspicious, o.raw))})
    visible_spans = sum(o.visible and bool(o.raw.strip()) for o in objects)
    native_overlay = (paths >= max(24, settings.min_vector_paths)
                      and len(body) >= max(12, settings.min_body_lines)
                      and (visible_spans >= 20 or len(lines) >= 16)
                      and fraction < settings.max_bad_char_fraction
                      and any(c.isalpha() for c in content))
    raster = _image_metrics(page, native_overlay)
    coverage = raster["image_coverage"]
    image_limited = coverage > MAX_CANDIDATE_IMAGE_COVERAGE and not native_overlay
    if native_overlay:
        kind = ("HYBRID_DRAWING" if raster["raw_image_coverage"] >= settings.max_image_coverage
                else "NATIVE_DRAWING")
    elif image_limited:
        kind = "IMAGE_DOMINANT"
    else:
        kind = "INSUFFICIENT_NATIVE_EVIDENCE"
    metrics = dict(vector_paths=paths, spans=len(objects), visible_spans=visible_spans,
                   visible_lines=len(lines), body_lines=len(body), bad_chars=bad,
                   suspicious_fonts=fonts, bad_fraction=fraction,
                   invisible_spans=sum(not o.visible for o in objects), page_kind=kind,
                   image_filter_applied=image_limited, **raster)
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
    if coverage >= settings.max_image_coverage and not native_overlay:
        reasons.append("图片覆盖较高，需核对原生正文完整性")
    if metrics["invisible_spans"]:
        reasons.append("存在不可见文本")
    if page.parent.is_repaired:
        reasons.append("PDF 经阅读器修复，需核对完整性")
    if kind == "HYBRID_DRAWING":
        if reasons:
            reasons.append("混合图纸页，保留原生住宅候选分析")
        else:
            return Assessment(Status.USABLE, ["混合图纸页，原生矢量和可见正文证据充足"], metrics)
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
