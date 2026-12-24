import pymupdf as fitz
import pytest

from conftest import add_plan, add_scan
from src.floor_detector import detect
from src.models import Status
from src.pdf_validator import aggregate, assess, image_coverage
from src.text_extractor import extract, visible_lines


def check(page, settings, tmp_path):
    objects = extract(page)
    lines = visible_lines(objects)
    location = detect(lines, tmp_path / "plan.pdf", settings)
    return assess(page, objects, lines, location, settings)


def test_vector_and_image_only(settings, tmp_path):
    with fitz.open() as doc:
        good = check(add_plan(doc), settings, tmp_path)
        assert good.status == Status.USABLE
        scan = check(add_scan(doc), settings, tmp_path)
        assert scan.status == Status.UNAVAILABLE
        assert scan.metrics["image_coverage"] == pytest.approx(1)
        assert aggregate([good.status, scan.status]) == Status.PARTIAL


@pytest.mark.parametrize("title", [None, "LEVEL 09 FLOOR PLAN", "LEGEND", "9楼平面图"])
def test_outline_like_paths_and_title_only(settings, tmp_path, title):
    with fitz.open() as doc:
        page = doc.new_page()
        for x in range(50, 150, 10):
            page.draw_polyline([(x, 100), (x+3, 85), (x+6, 100)], closePath=True)
        if title:
            page.insert_text((50, 250), title, fontname="china-s" if "楼" in title else "helv")
        result = check(page, settings, tmp_path)
        assert result.metrics["vector_paths"] >= 10
        assert result.status == Status.UNAVAILABLE


def test_bad_character_map(settings, tmp_path):
    """A real ToUnicode mapping that returns replacement glyphs."""
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((45, 120), "XYZ")
        font = page.get_fonts()[0][0]
        ref = doc.get_new_xref()
        doc.update_object(ref, "<<>>")
        doc.update_stream(ref, b"""
/CIDInit /ProcSet findresource begin
12 dict begin
begincmap
/CMapType 2 def
1 begincodespacerange
<00> <FF>
endcodespacerange
3 beginbfchar
<58> <FFFD>
<59> <FFFD>
<5A> <FFFD>
endbfchar
endcmap
CMapName currentdict /CMap defineresource pop
end
end
""")
        doc.xref_set_key(font, "ToUnicode", f"{ref} 0 R")
        with fitz.open(stream=doc.tobytes()) as reopened:
            result = check(reopened[0], settings, tmp_path)
            assert result.status == Status.CORRUPTED
            assert result.metrics["bad_chars"] == 3
            assert result.metrics["suspicious_fonts"] == ["Helvetica"]


def test_image_union_and_rotation(settings, tmp_path):
    with fitz.open() as doc:
        page = add_plan(doc)
        image = fitz.Pixmap(fitz.csRGB, (0, 0, 10, 10), False)
        image.clear_with(20)
        for x in [0, 100, 100]:
            page.insert_image((x, 0, x+300, 700), pixmap=image, keep_proportion=False)
        page.set_rotation(90)
        assert image_coverage(page) == pytest.approx(0.8)
        assert check(page, settings, tmp_path).status == Status.REVIEW


def _image(colour, colorspace=fitz.csRGB):
    pix = fitz.Pixmap(colorspace, (0, 0, 8, 8), False)
    pix.clear_with(colour)
    return pix


def _native_layout(page):
    page.insert_text((55, 45), "LEVEL 09 FLOOR PLAN")
    for i in range(24):
        y = 72 + i * 22
        page.draw_rect((40, y - 14, 400, y + 5))
        page.insert_text((55, y), f"UNIT {901+i}     TYPE B1")


def test_rotated_hybrid_drawing_excludes_bottom_tiles_but_keeps_foreground(settings, tmp_path):
    with fitz.open() as doc:
        page = doc.new_page(width=500, height=700)
        for x in (0, 250):
            page.insert_image((x, 0, x + 250, 700), pixmap=_image(170), keep_proportion=False)
        _native_layout(page)
        page.insert_image((400, 400, 500, 680), pixmap=_image(120), keep_proportion=False)
        page.set_rotation(90)
        result = check(page, settings, tmp_path)
        assert result.status == Status.USABLE
        assert result.metrics["page_kind"] == "HYBRID_DRAWING"
        assert result.metrics["raw_image_coverage"] == pytest.approx(1)
        assert result.metrics["image_coverage"] == pytest.approx(0.08)
        assert result.metrics["excluded_image_placements"] == {"bottom_background": 2}
        assert not result.metrics["image_filter_applied"]


def test_strong_native_evidence_bypasses_high_effective_coverage(settings, tmp_path):
    with fitz.open() as doc:
        page = doc.new_page(width=500, height=700)
        page.draw_rect((10, 10, 480, 680))
        page.insert_image((0, 0, 450, 700), pixmap=_image(180), keep_proportion=False)
        _native_layout(page)
        result = check(page, settings, tmp_path)
        assert result.status == Status.USABLE
        assert result.metrics["page_kind"] == "HYBRID_DRAWING"
        assert result.metrics["image_coverage"] == pytest.approx(0.9)
        assert not result.metrics["image_filter_applied"]


def test_full_page_image_with_only_native_title_keeps_its_coverage(settings, tmp_path):
    with fitz.open() as doc:
        page = add_scan(doc)
        for i in range(24):
            page.draw_line((20 + i * 15, 80), (20 + i * 15, 600))
        page.insert_text((35, 50), "LEVEL 09 FLOOR PLAN")
        result = check(page, settings, tmp_path)
        assert result.status == Status.UNAVAILABLE
        assert result.metrics["page_kind"] == "IMAGE_DOMINANT"
        assert result.metrics["image_coverage"] == pytest.approx(1)
        assert result.metrics["image_filter_applied"]


def test_exact_white_and_zero_alpha_images_are_excluded_per_placement(settings, tmp_path):
    with fitz.open() as doc:
        page = doc.new_page(width=500, height=700)
        page.insert_image((0, 0, 150, 700), pixmap=_image(255), keep_proportion=False)
        image = _image(180).tobytes("png")
        zero = _image(0, fitz.csGRAY).tobytes("png")
        translucent = _image(128, fitz.csGRAY).tobytes("png")
        page.insert_image((150, 0, 350, 700), stream=image, mask=zero, keep_proportion=False)
        page.insert_image((350, 0, 500, 700), stream=image, mask=translucent, keep_proportion=False)
        result = check(page, settings, tmp_path)
        assert result.metrics["raw_image_coverage"] == pytest.approx(1)
        assert result.metrics["image_coverage"] == pytest.approx(0.3)
        assert result.metrics["excluded_image_placements"] == {"white": 1, "zero_alpha_mask": 1}


def test_hidden_text_not_body(settings, tmp_path):
    with fitz.open() as doc:
        page = add_scan(doc)
        page.insert_text((50, 100), "HIDDEN", render_mode=3)
        assert extract(page)[0].raw == "HIDDEN"
        assert check(page, settings, tmp_path).status == Status.UNAVAILABLE


@pytest.mark.parametrize("lines", [["LIVING"], ["100", "200"], ["A", "B"]])
def test_insufficient_evidence(settings, tmp_path, lines):
    with fitz.open() as doc:
        page = doc.new_page()
        if lines != ["A", "B"]:
            page.draw_line((0, 0), (40, 40))
        for i, label in enumerate(lines):
            page.insert_text((60, 80 + i*30), label)
        assert check(page, settings, tmp_path).status == Status.REVIEW


def test_title_block_without_body(settings, tmp_path):
    with fitz.open() as doc:
        page = doc.new_page()
        page.draw_rect((10, 10, 500, 700))
        for i, label in enumerate(["LEVEL 09 FLOOR PLAN", "PROJECT NAME ABC",
                                   "DRAWN BY XYZ", "SCALE 1:100"]):
            page.insert_text((75, 100 + i*30), label)
        assert check(page, settings, tmp_path).status == Status.UNAVAILABLE
