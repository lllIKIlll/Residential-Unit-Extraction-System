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


@pytest.mark.parametrize("title", ["LEVEL 06-30 - TYPICAL", "6–30楼平面图", "6/F TO 30/F", "LEVELS 06 TO 30"])
def test_documented_range(title, settings):
    loc = detect({"0:0": title, "1:0": title}, Path("sheet.pdf"), settings)
    assert loc.floor is None
    assert loc.evidence["coverage"] == "6-30"
    assert loc.evidence["members"] == list(range(6, 31))


def test_floor_list_split_title_and_overlap(settings):
    loc = detect({"0:0": "LEVELS", "0:1": "6-8, 8 & 12"}, Path("sheet.pdf"), settings)
    assert loc.evidence["members"] == [6, 7, 8, 12]
    mixed = detect({"0:0": "LEVEL 6-30", "1:0": "LEVEL 31"}, Path("plan.pdf"), settings)
    assert mixed.floor is None and "coverage" not in mixed.evidence


def test_roof_plan(settings):
    assert detect({"0:1": "ROOF PLAN"}, Path("sheet.pdf"), settings).floor == "ROOF"


def test_overlapping_drawings_share_index_row(tmp_path):
    import sqlite3
    import json
    from src.floor_index import rows

    with sqlite3.connect(":memory:") as db:
        db.executescript("""
        CREATE TABLE pdf_files(file_id,batch_id,file_name,file_path);
        CREATE TABLE pdf_pages(file_id,building_id,floor_id,floor_evidence,page_number,floor_confidence);
        INSERT INTO pdf_files VALUES(1,'batch','plan.pdf','plan.pdf'),(2,'batch','rev.pdf','rev.pdf');
        """)
        db.executemany("INSERT INTO pdf_pages VALUES(?,?,?,?,?,?)", [
            (1, "A", None, json.dumps({"coverage":"6-8","members":[6,7,8]}), 1, None),
            (2, "A", "7", "{}", 1, 90), (2, "B", "7", "{}", 2, 90)])
        data = list(rows(db, "batch"))
    assert [r[:3] for r in data] == [("A","6",1),("A","7",2),("A","8",1),("B","7",1)]
    assert "plan.pdf" in data[1][-1] and "rev.pdf" in data[1][-1]


def test_ambiguous_number_and_typical_note(settings):
    loc = detect({"0:0": "B1", "1:0": "TYPICAL WALL THICKNESS",
                  "2:0": "LEVEL 4 FLOOR PLAN"}, Path("sheet.pdf"), settings)
    assert loc.floor == "4"
    loc = detect({}, Path("LEVEL 6 - 30.pdf"), settings)
    assert loc.evidence["coverage"] == "6-30"


def test_typical_floor_and_revision_review():
    from src.floor_review import sheets

    def page(name, floor, building="A", members=None):
        return dict(file_name=name, page_number=1, building_id=building, floor_id=floor,
                    floor_confidence=90 if floor else None, file_hash=name, pair_suggestions=6,
                    floor_evidence={"coverage": "6-8", "members": members} if members else {})
    ranges, revisions = sheets([
        page("typical.pdf", None, members=[6, 7, 8]),
        page("11145-A-1010 (B) V1.pdf", "8"),
        page("11145-A-1010 (D) V1.pdf", "8"),
        page("11145-A-1010 (E) V1.pdf", "8", building="B"),
        page("DIFFERENT-1010 (F) V1.pdf", "8"),
    ])
    assert [row[2] for row in ranges] == ["6", "7", "8"]
    assert ranges[0][-1] == "待补本层逐户编号及房型来源"
    assert "typical.pdf" not in ranges[-1][-2] and "(E)" not in ranges[-1][-2]
    assert [(row[3], row[-2]) for row in revisions] == [
        ("B", "较早修订，保留供比较"), ("D", "较新修订候选，待人工确认")
    ]
    _, tied = sheets([page("11145-A-1010 (D) V1.pdf", "8"),
                      page("11145-A-1010 (D) V1.pdf", "8")])
    assert all(row[-2] == "修订优先顺序待核" for row in tied)


def test_typical_suggestions_yield_to_independent_floor_plan():
    from src.pair_export import Pair, rows

    common = dict(building_id="A", floor_confidence=90, review_reasons=[], non_plan_title=False)
    typical = dict(common, page_id=1, floor_id=None, file_name="Typical.pdf",
                   floor_evidence={"coverage": "6-8", "members": [6, 7, 8],
                                   "coverage_source": "PDF_TITLE"})
    seventh = dict(common, page_id=2, floor_id="7", file_name="Level 7.pdf", floor_evidence={})
    source = [Pair(1, "6.01", "TYPE A1", "待核"), Pair(1, "6.02", "TYPE B1", "待核")]
    assert [number for _, number, _, _ in rows(source, [typical, seventh])] == [
        "6.01", "6.02", "8.01", "8.02",
    ]
    unsupported = [source[0], Pair(1, "WEST02", "TYPE B1", "待核")]
    assert [number for _, number, _, _ in rows(unsupported, [typical])] == ["6.01", "WEST02"]


def test_multipage_export_merges_identical_pair_but_keeps_distinct_floors_and_files():
    from src.pair_export import Pair, rows

    def page(pid, file, number, floor=None):
        return dict(page_id=pid, file_id=file, file_name=f"{file}.pdf", page_number=number,
                    floor_id=floor, building_id=None, floor_confidence=90 if floor else None,
                    floor_evidence={}, non_plan_title=False)

    pages = [page(1, 1, 3), page(2, 1, 14, "1"), page(3, 1, 26, "1"), page(4, 2, 1)]
    pairs = [
        Pair(1, "AL01.01", "TYPE 1A-M", "待核", "MANUAL_REVIEW"),
        Pair(2, "AL01.01", "TYPE 1A-M", "待核", "MANUAL_REVIEW"),
        Pair(3, "AL01.01", "TYPE 1A-M", "自动配对", "PROVISIONAL"),
        Pair(4, "AL01.01", "TYPE 1A-M", "自动配对", "PROVISIONAL"),
    ]
    result = list(rows(pairs, pages))
    assert [pair.page_id for pair, _, _, _ in result] == [3, 4]
    assert [floor for _, _, floor, _ in result] == ["1", None]
    assert "第 3、14、26 页" in result[0][3]

    pages[2]["floor_id"] = "2"
    assert len(list(rows(pairs, pages))) == 4


def test_complete_plan_title_takes_precedence_over_bare_level_reference(settings):
    lines = {"1:0": "LEVEL 6", "2:0": "LEVEL 7", "3:0": "LEVEL 6 PLAN"}
    location = detect(lines, Path("Combined GA.pdf"), settings)
    assert (location.floor, location.source) == ("6", "PDF_TITLE")
    assert location.evidence["secondary_floor_mentions"] == ["7"]
    lines["2:0"] = "LEVEL 7 PLAN"
    assert detect(lines, Path("Combined GA.pdf"), settings).floor is None


def test_ffe_plan_title_in_drawing_body_and_conflicting_sheets(settings):
    lines = {"1:0": "FFE PLAN - L1 - PART ZONE C", "2:0": "LEVEL 2",
             "4:0": "Level 2, 14 Example Place, Adelaide 5000 PO Box 3029"}
    loc = detect(lines, Path("package.pdf"), settings)
    assert (loc.floor, loc.source) == ("1", "PDF_TITLE")
    assert loc.evidence["lines"]["1:0"]["ffe_floor_code"] == "L1"
    assert loc.evidence["secondary_floor_mentions"] == ["2"]
    assert loc.evidence["lines"]["4:0"]["address_floor_reference"]
    loc = detect({key: val for key, val in lines.items() if key != "1:0"}
                 | {"5:0": "KEY PLAN:"}, Path("package.pdf"), settings)
    assert loc.floor is None and loc.evidence["locator_floor_mentions"] == ["2"]
    lines["3:0"] = "FFE PLAN - GL - OVERALL"
    assert detect(lines, Path("package.pdf"), settings).floor is None
    assert detect({"1:0": "WD2523 – FFE FLOOR PLAN – L1 – PART ZONE C"},
                  Path("package.pdf"), settings).floor is None
    assert detect({"1:0": "FFE FLOOR PLAN -BL -"}, Path("package.pdf"), settings).floor == "B"


def test_split_general_arrangement_plan_titles(settings):
    ground = {"1:0": "LEVEL GROUND -", "1:1": "GENERAL", "1:2": "ARRANGEMENT PLAN"}
    level = {"1:0": "LEVEL 1 - GENERAL", "1:1": "ARRANGEMENT PLAN"}
    for lines, floor in [(ground, "G"), (level, "1")]:
        loc = detect(lines, Path("Drawing.pdf"), settings)
        assert (loc.floor, loc.source) == (floor, "PDF_TITLE")
        assert loc.evidence["lines"]["1:0"]["text"].endswith("GENERAL ARRANGEMENT PLAN")


def test_auxiliary_annotations_merge_only_into_an_unambiguous_floor_plan():
    from src.pair_export import Pair, rows

    def page(pid, name, floor=None, building=None, number=1, title=None):
        evidence = {"lines": {"1:0": {"text": title, "floors": [floor]}}} if title else {}
        return dict(page_id=pid, file_name=name, page_number=number, floor_id=floor,
                    building_id=building, floor_confidence=90 if floor else None,
                    floor_evidence=evidence, non_plan_title=False, review_reasons=[])

    pages = [
        page(1, "GA.pdf", "3", "A", title="LEVEL 3 - GENERAL ARRANGEMENT PLAN"),
        page(2, "A4201_ELEVATIONS_01.pdf"),
        page(3, "Furniture Movement Plans.pdf", number=3),
        page(4, "Furniture Movement Plans.pdf", number=4),
        page(5, "B Elevation.pdf", "3", "B"),
    ]
    pairs = [
        Pair(1, "3.04", "STUDIO APT. 1", "待核"),
        Pair(2, "3.04", "STUDIO APT. 1", "待核"),
        Pair(3, "3.04", "STUDIO APT. 1", "待核"),
        Pair(4, "3.04", "STUDIO APT. 2", "待核"),
        Pair(5, "3.04", "STUDIO APT. 1", "待核"),
    ]
    result = list(rows(pairs, pages))
    assert [pair.page_id for pair, _, _, _ in result] == [1, 4, 5]
    assert "A4201_ELEVATIONS_01.pdf 第 1 页" in result[0][3]
    assert "Furniture Movement Plans.pdf 第 3 页" in result[0][3]

    pages.append(page(6, "B GA.pdf", "3", "B", title="LEVEL 3 FLOOR PLAN"))
    pairs.append(Pair(6, "3.04", "STUDIO APT. 1", "待核"))
    assert [pair.page_id for pair, _, _, _ in rows(pairs, pages)] == [1, 2, 3, 4, 6]


@pytest.mark.parametrize(("title", "code"), [
    ("GROUND LEVEL", "G"),
    ("LEVEL GROUND", "G"),
    ("LOWER GROUND", "LG"),
    ("UPPER GROUND LEVEL", "UG"),
    ("MEZZANINE LEVEL", "M"),
    ("ROOF LEVEL", "ROOF"),
    ("LEVEL ROOF TERRACE -GENERAL ARRANGEMENT PLAN", "ROOF"),
    ("BASEMENT LEVEL 02", "B2"),
    ("LEVEL B02", "B2"),
    ("B2 FLOOR PLAN", "B2"),
    ("地下2层平面图", "B2"),
    ("地下两层平面图", "B2"),
    ("第十二层平面图", "12"),
])
def test_named_level_titles_in_pdf_and_drawing_filenames(title, code, settings):
    loc = detect({"0:0": title}, Path("drawing.pdf"), settings)
    assert (loc.floor, loc.source) == (code, "PDF_TITLE")
    fallback = detect({}, Path(f"DA-110-011_ {title}.pdf"), settings)
    assert (fallback.floor, fallback.source) == (code, "FILENAME")


def test_glossary_typical_and_named_levels_do_not_override_title(settings):
    lines = {"1:0": "TYP", "1:1": "Typical",
             "1:2": "LG", "1:3": "Lower Ground",
             "1:4": "UG", "1:5": "Upper Ground",
             "2:0": "Level 7 ONE Oxford Street", "3:0": "Level 01",
             "4:0": "For Coordination", "4:1": "DA-110-010", "6:0": "KEY PLAN:"}
    loc = detect(lines, Path("DA-110-010_ Level 01.pdf"), settings)
    assert (loc.floor, loc.source, loc.confidence) == ("1", "PDF_TITLE", settings.title_confidence)
    assert loc.evidence["lines"]["1:1"]["glossary_abbreviation"] == "TYP"
    assert loc.evidence["lines"]["1:3"]["floors"] == []
    assert loc.evidence["lines"]["2:0"]["address_floor_reference"]


def test_typical_glossary_cannot_remove_real_range_or_resolve_multiple_titles(settings):
    lines = {"0:0": "TYP", "0:1": "Typical", "1:0": "LEVELS 6–8, 10, 12–14"}
    loc = detect(lines, Path("drawing.pdf"), settings)
    assert loc.floor is None
    assert loc.evidence["members"] == [6, 7, 8, 10, 12, 13, 14]
    lines["2:0"] = "LEVEL 9"
    loc = detect(lines, Path("drawing.pdf"), settings)
    assert loc.floor is None and "coverage" not in loc.evidence


def test_glossary_and_title_on_distinct_pages(tmp_path):
    from contextlib import closing
    import pymupdf as fitz
    from main import main
    from src.database_manager import connect

    original = tmp_path / "Coordinated drawings.pdf"
    with fitz.open() as pdf:
        for label in ("Level 01", "Upper Ground Level", "Basement Level 02", "LEVELS 6-8"):
            page = pdf.new_page()
            page.draw_rect((40, 200, 420, 500))
            page.insert_textbox((40, 54, 150, 156), "TYP\nTypical\nLG\nLower Ground",
                                fontsize=10, lineheight=1.15)
            page.insert_text((70, 530), label, fontsize=15)
        pdf.save(original)
    db = tmp_path / "floor.sqlite"
    assert main(["inspect", "--input", str(original), "--db", str(db),
                 "--output", str(tmp_path), "--logs", str(tmp_path / "logs")]) == 0
    with closing(connect(db)) as conn:
        assert [r[0] for r in conn.execute("SELECT floor_id FROM pdf_pages ORDER BY page_number")] == [
            "1", "UG", "B2", None
        ]
        assert conn.execute("SELECT json_extract(floor_evidence, '$.members') FROM pdf_pages "
                            "WHERE page_number=4").fetchone()[0] == "[6,7,8]"


@pytest.mark.parametrize("lines", [
    {"4:0": "GUEST ROOM SCHEDULE", "5:0": "ROOM", "5:1": "GROUND LEVEL", "5:2": "GL.C.03"},
    {"4:0": "GROUND LEVEL", "5:0": "AHD 114.200"},
    {"4:0": "LEVEL B02", "4:1": "RL -12.350"},
    {"4:0": "RL 32950", "4:1": "Level 03"},
])
def test_schedule_headings_and_elevation_datums_are_not_page_floors(lines, settings):
    loc = detect(lines, Path("drawing.pdf"), settings)
    assert loc.floor is None
    assert any(line.get("floor_reference") for line in loc.evidence["lines"].values())
