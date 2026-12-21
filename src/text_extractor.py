"""Read native text only. All IDs within a page use PyMuPDF extraction order."""

import unicodedata
from collections import defaultdict

import pymupdf as fitz

from .models import TextObject


def normalize(value: str) -> str:
    """Keep raw input separate from whitespace and Unicode normalization."""
    return " ".join(unicodedata.normalize("NFKC", value).split())


def extract(page: fitz.Page) -> list[TextObject]:
    """Capture glyph origins and boxes without image payloads or synthetic spaces."""
    flags = (fitz.TEXTFLAGS_RAWDICT | fitz.TEXT_INHIBIT_SPACES) & ~(
        fitz.TEXT_PRESERVE_IMAGES | fitz.TEXT_USE_CID_FOR_UNKNOWN_UNICODE
    )
    blocks = page.get_text("rawdict", flags=flags)["blocks"]
    result = []
    for block in blocks:
        for li, line in enumerate(block.get("lines", [])):
            for si, span in enumerate(line["spans"]):
                chars = [
                    dict(ch, id=f"{block['number']}:{li}:{si}:{i}")
                    for i, ch in enumerate(span["chars"])
                ]
                raw = "".join(c["c"] for c in chars)
                # MuPDF char_flags bits 3 and 4 denote filled or stroked glyphs.
                visible = span.get("alpha", 255) > 0 and bool(span.get("char_flags", 24) & 24)
                result.append(TextObject(
                    block["number"], li, si, raw, normalize(raw), tuple(span["bbox"]),
                    span["font"], span["size"], tuple(line["dir"]), chars, visible,
                ))
    return result


def visible_lines(objects: list[TextObject]) -> dict[str, str]:
    """Group spans only within their native line for metadata inspection."""
    lines = defaultdict(list)
    for obj in objects:
        if obj.visible:
            lines[f"{obj.block}:{obj.line}"].append(obj.raw)
    return {key: "".join(parts) for key, parts in lines.items()
            if normalize("".join(parts))}
