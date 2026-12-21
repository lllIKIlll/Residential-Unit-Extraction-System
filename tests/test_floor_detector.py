from pathlib import Path

import pytest

from src.floor_detector import detect


@pytest.mark.parametrize(("title", "code"), [
    ("LEVEL 09 FLOOR PLAN", "9"), ("9/F FLOOR PLAN", "9"), ("NINTH FLOOR PLAN", "9"),
    ("GROUND FLOOR PLAN", "G"), ("BASEMENT 1", "B1"), ("9楼平面图", "9"),
    ("第１０层平面图", "10"), ("TOWER A LEVEL 03 FLOOR PLAN", "3"),
])
def test_titles(title, code, settings):
    location = detect({"0:0": title}, Path("plan.pdf"), settings)
    assert location.source == "PDF_TITLE"
    assert location.floor == code
    assert not location.issues


@pytest.mark.parametrize("line", [
    "UNIT 903", "203", "DRAWING NO. 010", "TYPICAL LEVEL 9 FLOOR PLAN",
    "LEVEL 9-12 FLOOR PLAN", "LEVELS 07 TO 09", "7至9层平面图", "LEVEL 9.01",
    "SEE LEVEL 9", "DIM 9/F", "LEVEL 9 & 10 FLOOR PLAN",
])
def test_no_guessing(line, settings):
    result = detect({"0:0": line}, Path("203.pdf"), settings)
    assert result.floor is None
    assert result.issues


def test_conflict_and_building(settings):
    loc = detect({"1": "LEVEL 09 FLOOR PLAN", "2": "BLOCK A"}, Path("LEVEL_10.pdf"), settings)
    assert loc.floor == "9" and loc.building == "A"
    assert loc.evidence["filename"]["floors"] == ["10"]
    assert loc.issues and loc.confidence is None


def test_ambiguous_page_and_filename(settings):
    loc = detect({"1": "LEVEL 2", "2": "LEVEL 3", "3": "1栋", "4": "2栋"},
                 Path("LEVEL_07.pdf"), settings)
    assert loc.floor is loc.building is None
    fallback = detect({}, Path("Tower_B_Level_09.pdf"), settings)
    assert (fallback.floor, fallback.building, fallback.source) == ("9", "B", "FILENAME")


def test_typical_on_separate_line_blocks_fallback(settings):
    loc = detect({"1": "TYPICAL", "2": "LEVEL 09 FLOOR PLAN"}, Path("LEVEL_09.pdf"), settings)
    assert loc.floor is None and loc.issues


@pytest.mark.parametrize("text", ["SEE LEVEL 9 FLOOR PLAN", "A-203 FLOOR PLAN", "SHEET NO 03 FLOOR PLAN"])
def test_drawing_reference_not_floor(text, settings):
    assert detect({"0": text}, Path("page.pdf"), settings).floor is None
    assert detect({}, Path(text + ".pdf"), settings).floor is None


@pytest.mark.parametrize("line", ["BUILDING OUTLINE", "STREET TOWER FACADE DETAIL",
                                  "BLOCK WALL", "TOWER NORTH"])
def test_building_words_kept_for_review(line, settings):
    location = detect({"1:0": line}, Path("plan.pdf"), settings)
    assert location.building is None and location.issues
    assert location.evidence["lines"]["1:0"]["unconfirmed_building_terms"]


def test_basement_heading_needs_context_and_number(settings):
    lines = {"1:0": "ARRANGEMENT PLAN -", "1:1": "BASEMENT"}
    loc = detect(lines, Path("LEVEL_02.pdf"), settings)
    assert loc.floor is None and "BASEMENT" in loc.issues[0]
    lines = {"1:0": "LEGEND", "1:1": "BASEMENT", "2:0": "LEVEL 04"}
    assert detect(lines, Path("plan.pdf"), settings).floor == "4"


def test_detail_word_typical_does_not_make_floor_range(settings):
    lines = {"3:1": "FACADE DETAIL - TYPICAL WINDOW", "4:0": "LEVEL 03", "5:0": "LEVEL 04"}
    loc = detect(lines, Path("plan.pdf"), settings)
    assert loc.floor is None and "多个楼层" in loc.issues[0]


def test_ground_on_second_line_of_plan_title(settings):
    title = "GENERAL ARRANGEMENT PLAN -"
    result = detect({"8:0": title, "8:1": "GROUND"}, Path("plan.pdf"), settings)
    assert result.floor == "G"
    assert result.evidence["lines"]["8:1"]["preceding_title"] == title
    for lines in ({"8:0": title, "9:0": "GROUND"}, {"8:0": "LEGEND PLAN -", "8:1": "GROUND"}):
        assert detect(lines, Path("plan.pdf"), settings).floor is None
