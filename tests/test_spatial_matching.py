import json
from contextlib import closing

import pymupdf as fitz
import pytest
from openpyxl import load_workbook

from main import ROOT, main
from src import dwellings, spatial
from src.database_manager import connect


def make_plan(path):
    with fitz.open() as doc:
        page = doc.new_page()
        for x in (40, 180, 320):
            page.draw_line((x, 100), (x, 230), width=1)
        for y in (100, 230):
            page.draw_line((40, y), (320, y), width=1)
        for point, label in [
            ((110, 55), "LEVEL 9 FLOOR PLAN"),
            ((125, 146), "UNIT 901"),
            ((125, 161), "TYPE A1"),
            ((184, 160), "TYPE B1"),
        ]:
            page.insert_text(point, label, fontsize=10)
        doc.save(path)


@pytest.fixture
def plan(tmp_path):
    pdf = tmp_path / "plan.pdf"
    make_plan(pdf)
    dbfile = tmp_path / "db.sqlite"
    result = main(
        [
            "match",
            "--input",
            str(pdf),
            "--project",
            "site",
            "--db",
            str(dbfile),
            "--output",
            str(tmp_path),
            "--logs",
            str(tmp_path / "logs"),
        ]
    )
    assert result == 0
    with closing(connect(dbfile)) as db:
        yield db, tmp_path


def test_geometry_and_pair_evidence(plan):
    db, directory = plan
    assert (
        db.execute(
            "SELECT count(*) FROM spatial_regions WHERE boundary_status='CLOSED'"
        ).fetchone()[0]
        == 2
    )
    assert {r[0] for r in db.execute("SELECT decision FROM spatial_pairs")} == {
        "PROVISIONAL",
        "BLOCKED",
    }
    assert db.execute("SELECT count(*) FROM dwelling_registry").fetchone()[0] == 0
    with load_book(directory) as book:
        assert "Space_Candidates" in book.sheetnames
        assert "Pair_Review" in book.sheetnames


def load_book(directory):
    return closing(
        load_workbook(
            next(p for p in (directory / "excel").glob("Match_*.xlsx") if "简易版" not in p.name),
            read_only=True,
        )
    )


def manifest(db, folder, key, item):
    path = folder / "decisions.json"
    path.write_text(
        json.dumps({"decision_id": key, "reviewer": "tester", "decisions": item}), encoding="utf-8"
    )
    batch = db.execute("SELECT batch_id FROM processing_batches").fetchone()[0]
    return batch, path


def choices(db):
    return {
        r["candidate_value"]: dict(r)
        for r in db.execute("""
        SELECT candidate_value,page_id,candidate_id,region_key FROM text_candidates
        JOIN spatial_labels USING(candidate_id,page_id) WHERE region_key IS NOT NULL""")
    }


def confirm_item(ref, key):
    return dict(
        building="A",
        floor="9",
        space_key=key,
        revision=0,
        action="confirm",
        note="verified prototype",
        page_id=ref["page_id"],
        regions=[ref["region_key"]],
        occupancy_verified=True,
        overlap_checked=True,
        type_candidate=ref["candidate_id"],
    )


def test_temp_stability_overlap_and_real_number_history(plan):
    db, folder = plan
    cfg = spatial.load_rules(ROOT / "config/spatial_rules.json")
    refs = choices(db)
    first = dict(
        confirm_item(refs["A1"], "left"),
        number_absent=True,
        dismissed_number_candidates={str(refs["901"]["candidate_id"]): "synthetic false positive"},
    )
    second = dict(confirm_item(refs["B1"], "right"), number_absent=True)
    batch, path = manifest(db, folder, "initial", [first, second])
    assert dwellings.apply(db, batch, path, cfg) == "site"
    assert dwellings.apply(db, batch, path, cfg) == "site"
    assert [r[0] for r in db.execute("select temp_id from dwelling_events order by rowid")] == [
        "TEMP901",
        "TEMP902",
    ]
    _, path = manifest(db, folder, "overlap", [dict(second, space_key="overlap")])
    with pytest.raises(ValueError, match="重叠"):
        dwellings.apply(db, batch, path, cfg)
    assert db.execute("SELECT count(*) FROM dwelling_registry").fetchone()[0] == 2
    revised = dict(
        first, revision=1, number_absent=False, number_candidate=refs["901"]["candidate_id"]
    )
    _, path = manifest(db, folder, "real", [revised])
    dwellings.apply(db, batch, path, cfg)
    assert [
        tuple(r)
        for r in db.execute("select status,unit_id,temp_id from dwelling_events order by rowid")
    ][-1] == ("MATCHED", "901", None)
    assert db.execute("SELECT count(*) FROM dwelling_temporaries").fetchone()[0] == 2
    from src.simple_excel import export as export_simple

    summary = export_simple(db, batch, folder / "Check.xlsx", reviewed=True)
    with closing(load_workbook(summary, read_only=True)) as book:
        rows = list(book["住宅配对核对"].values)
        assert rows[0] == ("住宅号", "房型编号", "备注", "楼层")
        assert any(row[:2] == ("901", "TYPE A1") and row[2].startswith("已确认") for row in rows)
        assert any(row[0] is None and row[2].startswith("缺原图住宅号") for row in rows)

    _, path = manifest(db, folder, "stale", [revised])
    with pytest.raises(ValueError, match="版本"):
        dwellings.apply(db, batch, path, cfg)
    exported = dwellings.export(db, "site", folder)
    with closing(load_workbook(exported, read_only=True)) as book:
        history = list(book["History"].values)
        assert len(history) == 4
        assert any("TEMP901" in row for row in history)


def test_type_only_requires_confirmed_absence(plan):
    db, folder = plan
    item = confirm_item(choices(db)["B1"], "pending")
    batch, path = manifest(db, folder, "no-guess", [item])
    with pytest.raises(ValueError, match="住宅号未解决"):
        dwellings.apply(db, batch, path, spatial.load_rules(ROOT / "config/spatial_rules.json"))
    assert db.execute("SELECT count(*) FROM dwelling_temporaries").fetchone()[0] == 0


def test_merge_and_split_keep_retired_temps(plan):
    db, folder = plan
    refs = choices(db)
    cfg = spatial.load_rules(ROOT / "config/spatial_rules.json")
    first = dict(confirm_item(refs["B1"], "right"), number_absent=True)
    batch, path = manifest(db, folder, "initial", [first])
    dwellings.apply(db, batch, path, cfg)
    retire = dict(first, action="retire", revision=1)
    merged = dict(
        confirm_item(refs["A1"], "merged"),
        number_candidate=refs["901"]["candidate_id"],
        regions=[refs["A1"]["region_key"], refs["B1"]["region_key"]],
    )
    _, path = manifest(db, folder, "merge", [retire, merged])
    dwellings.apply(db, batch, path, cfg)
    left = dict(merged, space_key="left", regions=[refs["A1"]["region_key"]])
    _, path = manifest(
        db,
        folder,
        "split",
        [dict(merged, action="retire", revision=1), left, dict(first, revision=2)],
    )
    dwellings.apply(db, batch, path, cfg)
    active = [
        (r["status"], r["unit_id"], r["temp_id"])
        for r in db.execute(dwellings.LATEST, ("site",))
        if r["status"] != "RETIRED"
    ]
    assert sorted(active) == [("MATCHED", "901", None), ("TEMP", None, "TEMP901")]


def test_special_floor_and_building_collision(plan):
    db, folder = plan
    cfg = spatial.load_rules(ROOT / "config/spatial_rules.json")
    with db:
        db.executemany(
            "INSERT INTO dwelling_registry VALUES (?,?,?,?,?)",
            [
                (f"id-{key}", "site", building, floor, key)
                for key, building, floor in [("a", "A", "9"), ("b", "B", "9"), ("c", "A", "B1")]
            ],
        )
        first = dwellings._number(db, "site", "A", "9", "id-a", cfg)
        assert first == "TEMP901"
        with pytest.raises(ValueError, match="冲突"):
            dwellings._number(db, "site", "B", "9", "id-b", cfg)
        with pytest.raises(ValueError, match="显示代码"):
            dwellings._number(db, "site", "A", "B1", "id-c", cfg)
    cfg["special_floor_codes"] = {"B1": "B1"}
    cfg["namespace_building"] = True
    with db:
        assert dwellings._number(db, "site", "A", "B1", "id-c", cfg) == "TEMPA-B101"


def test_label_group_distinguishes_underline_and_long_wall():
    import sqlite3
    from pathlib import Path

    from shapely.geometry import LineString

    from src.candidate_detector import detect, rules_from
    from src.models import Assessment, Status
    from src.text_extractor import extract
    from src.unit_matcher import save_pairs

    rules = rules_from(Path(__file__).parents[1] / "config/recognition_rules.json")
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((100, 100), "6.01", fontsize=10)
        page.insert_text((99, 112), "2 BED", fontsize=10)
        labels = detect(list(enumerate(extract(page), 1)), Assessment(Status.USABLE, [], {}), rules)
    number, family = labels
    assert number.label == "6.01" and family.label == "2 BED"
    y = (number.center[1] + family.center[1]) / 2
    underline = LineString([(number.box[0], y), (number.box[2], y)])
    wall = LineString([(60, y), (170, y)])
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE spatial_pairs(page_id,number_id,type_id,decision,evidence)")
        for index, line in enumerate((underline, wall), 1):
            save_pairs(db, index, [(1, number), (2, family)], {1: None, 2: None}, [], [line],
                       {"link_distance_pt": 65})
        assert db.execute("SELECT decision FROM spatial_pairs ORDER BY page_id").fetchall() == [
            ("LABEL_GROUP",), ("BLOCKED",)
        ]


@pytest.mark.parametrize(("command", "prefix"), [("analyze", "Analysis"), ("match", "Match")])
def test_exports_pairs_even_when_revisions_overlap(tmp_path, command, prefix):
    first = tmp_path / "A-09 (A) V1.pdf"
    revised = tmp_path / "A-09 (B) V1.pdf"
    make_plan(first)
    with fitz.open(first) as doc:
        doc.set_metadata({"title": "Revision B"})
        doc.save(revised)
    assert main([
        command, "--input", str(tmp_path), "--project", "site",
        "--db", str(tmp_path / "db.sqlite"), "--output", str(tmp_path),
        "--logs", str(tmp_path / "logs"),
    ]) == 0
    with closing(connect(tmp_path / "db.sqlite")) as db:
        assert db.execute("""
            SELECT count(*) FROM spatial_pairs WHERE decision='UNRESOLVED'
             AND json_array_length(evidence,'$.same_floor_overlap')=1
        """).fetchone()[0] == 2
    book_path = next((tmp_path / "excel").glob(f"{prefix}_*_简易版.xlsx"))
    with closing(load_workbook(book_path, read_only=True)) as book:
        assert book.sheetnames == ["住宅配对核对"]
        header, *rows = book["住宅配对核对"].values
        assert header == ("住宅号", "房型编号", "备注", "楼层")
        (row,) = rows
        assert row[:2] == ("901", "TYPE A1")
        assert revised.name in row[2] and first.name not in row[2]
        assert "较新修订" in row[2]


def test_manual_lane_for_plausible_pair_without_spatial_evidence(tmp_path):
    import json
    pdf = tmp_path / "no-closed-region.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.draw_line((90, 120), (205, 120), width=1)
        for text, y in (("LEVEL 4 FLOOR PLAN", 55), ("B2-0803", 164), ("STUDIO", 178)):
            page.insert_text((110, y), text, fontsize=10)
        doc.save(pdf)
    assert main([
        "match", "--input", str(pdf), "--project", "manual",
        "--db", str(tmp_path / "manual.db"), "--output", str(tmp_path),
        "--logs", str(tmp_path / "logs")
    ]) == 0
    with closing(connect(tmp_path / "manual.db")) as db:
        decision, evidence = db.execute("SELECT decision,evidence FROM spatial_pairs").fetchone()
        assert decision == "MANUAL_REVIEW"
        assert "缺同一闭合空间证据" in json.loads(evidence)["manual_review_reasons"]
    path = next((tmp_path / "excel").glob("*简易版.xlsx"))
    with closing(load_workbook(path, read_only=True)) as book:
        (row,) = list(book.active.values)[1:]
        assert row[:2] == ("B2-0803", "STUDIO") and row[2].startswith("人工审核")


def test_typical_export_suggests_floor_ids_without_changing_source_pairs(tmp_path):
    pdf = tmp_path / "Typical.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.draw_rect((50, 100, 490, 280), width=1)
        for x, y, label in [
            (60, 60, "LEVEL 6-8 - TYPICAL"),
            (100, 145, "6.01"), (100, 160, "2 BED"),
            (310, 145, "6.02"), (310, 160, "3 BED"),
        ]:
            page.insert_text((x, y), label, fontsize=10)
        doc.save(pdf)
    args = ["--db", str(tmp_path / "db.sqlite"), "--output", str(tmp_path),
            "--logs", str(tmp_path / "logs")]
    assert main(["match", "--input", str(pdf), "--project", "Typical", *args]) == 0
    with closing(connect(tmp_path / "db.sqlite")) as db:
        batch = db.execute("SELECT batch_id FROM processing_batches").fetchone()[0]
        assert db.execute(
            "SELECT count(*) FROM spatial_pairs WHERE decision IN ('LABEL_GROUP','MANUAL_REVIEW')"
        ).fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM dwelling_registry").fetchone()[0] == 0
    assert main(["batch-export", "--batch", batch, *args]) == 0
    for path in (tmp_path / "excel", next(tmp_path.glob("Batch_*")) / "excel"):
        with closing(load_workbook(next(path.glob("*简易版.xlsx")), read_only=True)) as wb:
            rows = list(wb.active.values)[1:]
            assert {row[:2] for row in rows} == {
                (f"{floor}.{suffix}", f"{beds} BED")
                for floor in (6, 7, 8) for suffix, beds in (("01", 2), ("02", 3))
            }
            assert sum("典型层展开待核" in note for _, _, note, *_ in rows) == 4


def test_match_reports_explicit_units_without_inventing_family(tmp_path):
    source = tmp_path / "pdfs"
    source.mkdir()
    for name, tags in [
        ("A-1007-LEVEL 6 PLAN-REV 26.pdf", ["UNIT 601", "INT158 SQM", "EXT18 SQM"]),
        ("Combined GA.pdf", ["UNIT 601", "28 SQM"]),
        ("REFLECTED CEILING PLAN.pdf", ["UNIT 601", "UNIT 603"]),
        ("DETAILS.pdf", ["OPTIONAL", "TYPE SIGN"]),
    ]:
        with fitz.open() as doc:
            page = doc.new_page()
            page.draw_rect((50, 105, 350, 300), width=1)
            for i, text in enumerate(["LEVEL 6 PLAN", "LEVEL 7", *tags]):
                page.insert_text((95, 70 + 16 * i), text, fontsize=11)
            doc.save(source / name)
    assert main([
        "match", "--input", str(source), "--project", "missing-type",
        "--db", str(tmp_path / "db.sqlite"), "--output", str(tmp_path),
        "--logs", str(tmp_path / "logs"),
    ]) == 0
    with closing(connect(tmp_path / "db.sqlite")) as db:
        rejected = {
            r[0] for r in db.execute("SELECT normalized_label FROM text_candidates WHERE decision_status='EXCLUDED'")
        }
        assert {"OPTIONAL", "TYPE SIGN", "INT158 SQM", "EXT18 SQM"} <= rejected
    path = next((tmp_path / "excel").glob("*简易版.xlsx"))
    with closing(load_workbook(path, read_only=True)) as book:
        (row,) = list(book.active.values)[1:]
        assert row[:2] == ("601", None)
        assert "房型待核" in row[2] and "Combined GA.pdf" in row[2]
        assert "REFLECTED CEILING PLAN.pdf" not in row[2]


def test_discontinuous_floor_room_tags_and_shared_space(tmp_path):
    pdf = tmp_path / "Typical plan.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.draw_rect((50, 100, 490, 440), width=1)
        page.insert_text((70, 60), "LEVEL 3-4, 7", fontsize=12)
        for y, family, label in [(160, "TWIN SHARE", "3-7.01"), (260, "ENSUITE", "3,7.02"),
                                 (360, "CORRIDOR", "3-7.03")]:
            page.insert_textbox((120, y, 320, y + 45), f"{family}\n{label}",
                                fontsize=10, align=1, lineheight=1.0)
        doc.save(pdf)
    assert main(["match", "--input", str(pdf), "--db", str(tmp_path / "db.sqlite"),
                 "--output", str(tmp_path), "--logs", str(tmp_path / "logs")]) == 0
    with closing(load_workbook(next((tmp_path / "excel").glob("*简易版.xlsx")), read_only=True)) as book:
        rows = list(book.active.values)[1:]
    assert sorted(row[:2] for row in rows) == [
        ("3.01", "TWIN SHARE"), ("3.02", "ENSUITE"), ("4.01", "TWIN SHARE"),
        ("7.01", "TWIN SHARE"), ("7.02", "ENSUITE"),
    ]
    assert all("原图" in note for _, _, note, *_ in rows)


def test_ffe_body_title_pairs_native_guest_room_stack(tmp_path):
    pdf = tmp_path / "Furniture package.pdf"
    with fitz.open() as doc:
        for zone in ("A", "B"):
            page = doc.new_page()
            page.draw_rect((50, 100, 490, 440), width=1)
            page.insert_text((150, 370), f"FFE PLAN - L1 - PART ZONE {zone}", fontsize=10)
            for y, lines in [
                (160, ["GUEST ROOM", "L1.C.02", '"TYPE A3"']),
                (230, ["BATH", "L1.C.03", '"TYPE 3"']),
                (300, ["GUEST ROOM", "GL.C.04", '"TYPE A"']),
            ]:
                for index, label in enumerate(lines):
                    x = 220 - fitz.get_text_length(label, fontsize=10) / 2
                    page.insert_text((x, y + 12 * index), label, fontsize=10)
        doc.save(pdf)
    db_path = tmp_path / "db.sqlite"
    assert main(["match", "--input", str(pdf), "--db", str(db_path),
                 "--output", str(tmp_path), "--logs", str(tmp_path / "logs")]) == 0
    with closing(connect(db_path)) as db:
        assert [r[0] for r in db.execute("SELECT floor_id FROM pdf_pages")] == ["1", "1"]
    with closing(load_workbook(next((tmp_path / "excel").glob("*简易版.xlsx")), read_only=True)) as book:
        (row,) = list(book.active.values)[1:]
    assert row[:2] == ("L1.C.02", "TYPE A3")
    assert "人工审核" in row[2] and "第 1、2 页" in row[2]


def test_numbered_studio_and_loft_labels_preserve_full_family(tmp_path):
    pdf = tmp_path / "Arrangement.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.draw_rect((50, 100, 490, 440), width=1)
        page.insert_textbox((100, 55, 480, 95), "LEVEL 1 - GENERAL\nARRANGEMENT PLAN",
                            fontsize=10)
        for y, area, family, number in [
            (160, "24.6 m²", "STUDIO APT. 2", "1.05"),
            (260, "54.1 m²", "LOFT APT. 1", "1.06"),
            (360, "16.5 m²", "RETAIL TENANCY 01", "1.07"),
        ]:
            page.insert_textbox((120, y, 320, y + 50), f"{area}\n{family}\n{number}",
                                fontsize=10, align=1, lineheight=1.0)
        doc.save(pdf)
    assert main(["match", "--input", str(pdf), "--db", str(tmp_path / "db.sqlite"),
                 "--output", str(tmp_path), "--logs", str(tmp_path / "logs")]) == 0
    with closing(load_workbook(next((tmp_path / "excel").glob("*简易版.xlsx")), read_only=True)) as book:
        rows = list(book.active.values)[1:]
    assert [row[:2] for row in rows] == [
        ("1.05", "STUDIO APT. 2"), ("1.06", "LOFT APT. 1")
    ]


def test_apartment_legend_reuses_swatch_only_with_local_bedroom_evidence(tmp_path):
    pdf = tmp_path / "Colour plan.pdf"
    one, two, plus = (0.9, 0.8, 0.6), (0.75, 0.4, 0.3), (0.66, 0.49, 0.4)
    with fitz.open() as doc:
        page = doc.new_page(width=680)
        page.insert_text((65, 55), "LEVEL 2 FLOOR PLAN", fontsize=12)
        for i, (family, colour) in enumerate([
            ("1 Bed Apartment", one), ("2 Bed Apartment", two), ("2 Bed+ Apartment", plus),
        ]):
            y = 120 + i * 24
            page.draw_rect((510, y, 526, y + 16), fill=colour)
            page.insert_text((538, y + 12), family, fontsize=10)
        for x, y, number, colour in [
            (55, 145, "201", plus), (230, 145, "202", plus),
            (55, 355, "203", None), (230, 355, "204", one),
        ]:
            page.draw_rect((x, y, x + 140, y + 145), fill=colour)
            page.insert_textbox((x + 25, y + 46, x + 115, y + 86),
                                f"{number}\n83 m²", fontsize=10, align=1, lineheight=1.05)
            page.insert_text((x + 40, y + 104), "B1", fontsize=10)
            page.insert_text((x + 85, y + 104), "B2", fontsize=10)
        page.insert_text((70, 570), "299", fontsize=10)  # No area tag or fill.
        doc.save(pdf)
    db_path = tmp_path / "db.sqlite"
    assert main(["match", "--input", str(pdf), "--db", str(db_path),
                 "--output", str(tmp_path), "--logs", str(tmp_path / "logs")]) == 0
    with closing(connect(db_path)) as db:
        evidence = db.execute(
            "SELECT DISTINCT type_id, decision FROM spatial_pairs "
            "WHERE json_extract(evidence, '$.apartment_colour_match') IS NOT NULL"
        ).fetchall()
        assert len(evidence) == 1 and evidence[0]["decision"] == "MANUAL_REVIEW"
    path = next((tmp_path / "excel").glob("*简易版.xlsx"))
    with closing(load_workbook(path, read_only=True)) as book:
        assert sorted(r[:2] for r in list(book.active.values)[1:]) == [
            ("201", "2 Bed+ Apartment"), ("202", "2 Bed+ Apartment"), ("203", None), ("204", None)
        ]


def test_image_backed_floor_plan_retains_only_verified_native_room_tags(tmp_path):
    pdf = tmp_path / "Image-backed plans.pdf"
    with fitz.open() as doc:
        for title in ("FLOOR PLAN - LEVEL 04 (TYPICAL)", "REFLECTED CEILING PLAN - LEVEL 04"):
            page = doc.new_page()
            image = fitz.Pixmap(fitz.csRGB, (0, 0, 8, 8), False)
            image.clear_with(240)
            page.insert_image(page.rect, pixmap=image)
            page.insert_text((70, 55), title, fontsize=12)
            for i, (family, number) in enumerate([
                ("STUDIO", "0403"), ("STUDIO", "404"), ("STUDIO", "405"),
                ("TWIN ROOM", "429"), ("ACCESS", "439"),
                ("CLUSTER COMMON ROOM", "401"), ("STUDIO", "528"),
            ]):
                y = 140 + i * 55
                page.insert_textbox((105, y, 350, y + 42), f"{family}\n{number}",
                                    fontsize=10, align=1, lineheight=1.1)
        doc.save(pdf)
    db_path = tmp_path / "db.sqlite"
    assert main(["match", "--input", str(pdf), "--db", str(db_path),
                 "--output", str(tmp_path), "--logs", str(tmp_path / "logs")]) == 0
    with closing(load_workbook(next((tmp_path / "excel").glob("*简易版.xlsx")), read_only=True)) as book:
        assert sorted(r[:2] for r in list(book.active.values)[1:]) == [
            ("0403", "STUDIO"), ("404", "STUDIO"), ("405", "STUDIO"),
            ("429", "TWIN ROOM"), ("439", "ACCESS")
        ]
    with closing(connect(db_path)) as db:
        assert db.execute("SELECT count(*) FROM spatial_pairs WHERE decision='UNRESOLVED'").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM spatial_pairs JOIN pdf_pages USING(page_id) "
                          "WHERE page_number=2").fetchone()[0] == 0


def test_repeated_room_tags_join_native_digits_and_check_floor(tmp_path):
    pdf = tmp_path / "Room labels.pdf"
    regular, bold = fitz.Font("helv"), fitz.Font("hebo")
    with fitz.open() as doc:
        for title in ("FLOOR PLAN -LEVEL 03", "REFLECTED CEILING PLAN - LEVEL 03"):
            page = doc.new_page()
            page.draw_rect((40, 90, 450, 735))
            page.insert_text((55, 55), title)
            page.insert_text((55, 75), "MEZZANINE")
            for i, (prefix, suffix, room_type) in enumerate([
                ("03", "02", "STUDIO"), ("03", "03", "STUDIO"), ("03", "04", "STUDIO"),
                ("03", "05", "DDA STUDIO"), ("03", "06", "TWIN SHARE"),
                ("03", "07", "ENSUITE"), ("03", "08", "CLUSTER CORRIDOR"),
                ("02", "09", "STUDIO"), ("03", "10", "STUDIO"), ("03", "10", "ENSUITE"),
            ]):
                y = 131 + i * 52
                writer = fitz.TextWriter(page.rect)
                writer.append((140, y), prefix, font=regular, fontsize=12)
                writer.append((155.3, y), suffix, font=bold, fontsize=12)
                writer.append((154.3 - regular.text_length(room_type, 12) / 2, y + 15),
                              room_type, font=regular, fontsize=12)
                writer.write_text(page)
        doc.save(pdf)
    db_path = tmp_path / "db.sqlite"
    assert main(["match", "--input", str(pdf), "--db", str(db_path),
                 "--output", str(tmp_path), "--logs", str(tmp_path / "logs")]) == 0
    with closing(load_workbook(next((tmp_path / "excel").glob("*简易版.xlsx")), read_only=True)) as book:
        assert sorted(r[:2] for r in list(book.active.values)[1:]) == [
            ("0302", "STUDIO"), ("0303", "STUDIO"), ("0304", "STUDIO"),
            ("0305", "DDA STUDIO"), ("0306", "TWIN SHARE"), ("0307", "ENSUITE"),
        ]
    with closing(connect(db_path)) as db:
        assert db.execute("SELECT floor_id FROM pdf_pages WHERE page_number=1").fetchone()[0] == "3"
        results = db.execute("""
            SELECT page_number, candidate_value, decision, sources
            FROM spatial_pairs m JOIN pdf_pages p USING(page_id)
            JOIN text_candidates c ON c.candidate_id=m.number_id
            WHERE json_extract(m.evidence, '$.native_room_tag') IS NOT NULL
            ORDER BY candidate_value, candidate_id
        """).fetchall()
        assert {row[0] for row in results} == {1}
        assert [r[1] for r in results if r[2] == "UNRESOLVED"] == ["0209", "0310", "0310"]
        assert [source["raw"] for source in json.loads(results[1][3])] == ["03", "02"]


def test_arrangement_plan_pairs_dotted_numbers_with_complete_stacked_types(tmp_path):
    pdf = tmp_path / "Arrangement.pdf"
    labels = [
        ("03.01", "STUDIO A"), ("03.02", "STUDIO B"), ("03.03", "STUDIO A"),
        ("03.31", "TWIN SHARE\nSTUDIO"), ("03.33", "DELUXE\nSTUDIO\n(ADAPTABLE)"),
        ("03.35", "ENSUITE\nROOM"), ("03.45", "TWIN SHARE\nENSUITE"),
        ("03.101", "STUDENT\nCOMMUNAL\nAREA"), ("04.46", "STUDIO A"),
    ]
    with fitz.open() as doc:
        page = doc.new_page(width=700, height=900)
        page.draw_rect((30, 100, 650, 780))
        page.insert_text((45, 55), "Level 03")
        page.insert_text((45, 75), "General Arrangement Plans")
        for i, (number, family) in enumerate(labels):
            x, y = 60 + i % 3 * 190, 140 + i // 3 * 120
            page.insert_textbox((x, y, x + 130, y + 60), f"{number}\n{family}",
                                fontsize=10, align=1, lineheight=1.15)
        page.insert_textbox((80, 600, 170, 650), "W.40\n03.01",
                            fontsize=7, align=1, lineheight=1.15)
        doc.save(pdf)
    db_path = tmp_path / "db.sqlite"
    assert main(["match", "--input", str(pdf), "--db", str(db_path),
                 "--output", str(tmp_path), "--logs", str(tmp_path / "logs")]) == 0
    with closing(load_workbook(next((tmp_path / "excel").glob("*简易版.xlsx")), read_only=True)) as book:
        assert sorted(r[:2] for r in list(book.active.values)[1:]) == [
            (number, family.replace("\n", " ")) for number, family in labels[:-2]
        ]
    with closing(connect(db_path)) as db:
        tags = db.execute("""
            SELECT n.candidate_value, m.decision, t.sources
            FROM spatial_pairs m JOIN text_candidates n ON n.candidate_id=m.number_id
            JOIN text_candidates t ON t.candidate_id=m.type_id
            WHERE json_extract(m.evidence, '$.native_room_tag') IS NOT NULL
            ORDER BY n.candidate_value
        """).fetchall()
        assert len(tags) == 8 and tags[-1][:2] == ("04.46", "UNRESOLVED")
        assert [p["raw"] for p in json.loads(tags[4][2])] == ["DELUXE", "STUDIO", "(ADAPTABLE)"]


@pytest.mark.parametrize(("title", "prefix", "expected_floor", "members"), [
    ("LEVEL 12-13 GENERAL", "12", None, [12, 13]),
    ("LEVEL 26 WITH COMMUNAL GENERAL", "26", "26", []),
])
def test_split_arrangement_titles_with_coded_room_labels(tmp_path, title, prefix, expected_floor, members):
    pdf = tmp_path / "Arrangement.pdf"
    residential = ["STUDIO A2-M", "STUDIO D-2", "STUDIO C", "TWIN B", "7B CLUSTER", "DDA STUDIO"]
    with fitz.open() as doc:
        page = doc.new_page(width=700, height=900)
        page.draw_rect((40, 145, 650, 775))
        page.insert_textbox((45, 40, 550, 95), f"{title}\nARRANGEMENT PLAN", fontsize=12)
        for x, note in [(45, "24 LEVELS"), (160, "3 LEVELS"), (260, "Level 1/ 250"), (395, "Ground Floor")]:
            page.insert_text((x, 125), note, fontsize=11)
        for i, family in enumerate(residential + ["COMMUNAL LOUNGE"], 1):
            x, y = 65 + i % 3 * 190, 180 + i // 3 * 140
            page.insert_textbox((x, y, x + 140, y + 55), f"{prefix}{i:02d}\n{family}",
                                fontsize=10, align=1, lineheight=1.15)
        doc.save(pdf)
    db_path = tmp_path / "db.sqlite"
    assert main(["match", "--input", str(pdf), "--db", str(db_path),
                 "--output", str(tmp_path), "--logs", str(tmp_path / "logs")]) == 0
    with closing(connect(db_path)) as db:
        row = db.execute("SELECT floor_id, floor_evidence FROM pdf_pages").fetchone()
        evidence = json.loads(row["floor_evidence"])
        assert row["floor_id"] == expected_floor
        assert evidence.get("members", []) == members
        assert evidence["secondary_floor_mentions"] == ["24", "3", "G"]
    with closing(load_workbook(next((tmp_path / "excel").glob("*简易版.xlsx")), read_only=True)) as book:
        assert [r[:2] for r in list(book.active.values)[1:]] == [
            (f"{prefix}{i:02d}", family) for i, family in enumerate(residential, 1)
        ]


def test_area_type_and_building_prefixed_number_match(tmp_path):
    pdf = tmp_path / "Plan.pdf"
    labels = [("A2.05", "2 BED APT"), ("B2.01", "1 BED APT"), ("D2.01", "STUDIO APT")]
    with fitz.open() as doc:
        page = doc.new_page()
        page.draw_rect((40, 80, 500, 690))
        page.insert_text((65, 55), "PLAN -LEVEL 02")
        for i, (number, family) in enumerate([*labels, ("B3.01", "1 BED APT")]):
            y = 120 + 100 * i
            page.insert_textbox((100, y, 260, y + 60), f"81 m2\n{family}\n{number}",
                                fontsize=10, align=1, lineheight=1.15)
        doc.save(pdf)
    assert main(["match", "--input", str(pdf), "--db", str(tmp_path / "run.sqlite"),
                 "--output", str(tmp_path), "--logs", str(tmp_path / "logs")]) == 0
    with closing(load_workbook(next((tmp_path / "excel").glob("*简易版.xlsx")), read_only=True)) as book:
        assert [row[:2] for row in list(book.active.values)[1:]] == labels


def test_saved_recognition_style_matches_new_number_and_keeps_noise_out(tmp_path):
    from src.recognition_style import make_style, read_style, write_style

    style_path = tmp_path / "公司样式.json"
    style = make_style(["101", "BLOCK A-101"], ["COURTYARD SUITE"])
    write_style(style_path, style)
    assert read_style(style_path) == style
    pdf = tmp_path / "plan.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.draw_rect((40, 100, 320, 230))
        page.insert_text((125, 55), "LEVEL 1 FLOOR PLAN")
        page.insert_text((125, 146), "COURTYARD SUITE\nBLOCK A-102", fontsize=10)
        page.insert_text((125, 180), "DIMENSION 103", fontsize=10)
        page.insert_text((420, 280), "001", fontsize=10)
        doc.save(pdf)

    dbfile = tmp_path / "style.sqlite"
    assert main([
        "match", "--input", str(pdf), "--db", str(dbfile),
        "--project", "style", "--output", str(tmp_path),
        "--logs", str(tmp_path / "logs"), "--recognition-style", str(style_path),
    ]) == 0
    with closing(connect(dbfile)) as db:
        pairs = db.execute(
            """SELECT n.candidate_value, f.candidate_value, p.decision
               FROM spatial_pairs p
               JOIN text_candidates n ON p.number_id=n.candidate_id
               JOIN text_candidates f ON p.type_id=f.candidate_id"""
        ).fetchall()
        assert [tuple(row) for row in pairs] == [
            ("BLOCK A-102", "COURTYARD SUITE", "MANUAL_REVIEW"),
        ]


def test_same_number_on_different_floors_in_pair_exports(tmp_path):
    pdf = tmp_path / "multi-floor.pdf"
    with fitz.open() as doc:
        for floor in (1, 2):
            page = doc.new_page()
            page.draw_rect((40, 100, 320, 230), width=1)
            page.insert_text((100, 55), f"LEVEL {floor} FLOOR PLAN")
            page.insert_text((125, 146), "UNIT 101\nTYPE A1", fontsize=10)
        doc.save(pdf)
    assert main(["match", "--input", str(pdf), "--project", "site",
                 "--db", str(tmp_path / "db.sqlite"), "--output", str(tmp_path),
                 "--logs", str(tmp_path / "logs")]) == 0
    detailed = next((tmp_path / "excel").glob("Match_*.xlsx"))
    if detailed.stem.endswith("_简易版"):
        detailed = detailed.with_name(detailed.stem.removesuffix("_简易版") + ".xlsx")
    with closing(load_workbook(detailed, read_only=True)) as book:
        header, *rows = book["Pair_Review"].values
        assert header[-1] == "检测楼层"
        assert [(row[header.index("住宅号")], row[-1]) for row in rows] == [("101", "1"), ("101", "2")]
    from src.simple_excel import companion

    with closing(load_workbook(companion(detailed), read_only=True)) as book:
        header, *rows = book.active.values
        assert header[-1] == "楼层"
        assert [(row[0], row[-1]) for row in rows] == [("101", "1"), ("101", "2")]


@pytest.mark.parametrize(("numbers", "families", "text", "hint"), [
    (["L1-A.01"], [], "L12-B.09", "style_unit_number"),
    ([], ["COURTYARD SUITE"], "COURTYARD SUITE", "style_unit_type"),
])
def test_single_field_recognition_style(tmp_path, numbers, families, text, hint):
    from src.recognition_style import make_style, read_style, write_style

    style = tmp_path / "style.json"
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps({"unit_numbers": numbers, "unit_types": families}), encoding="utf-8")
    assert read_style(legacy) == make_style(numbers, families)
    write_style(style, make_style(numbers, families))
    assert read_style(style) == {
        "mode": "unit_number_only" if numbers else "unit_type_only",
        "unit_numbers": numbers, "unit_types": families,
    }
    with pytest.raises(ValueError, match="至少"):
        make_style([], [])
    pdf = tmp_path / "plan.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.draw_rect((40, 100, 320, 230), width=1)
        page.insert_text((100, 55), "LEVEL 1 FLOOR PLAN")
        page.insert_text((125, 146), text)
        page.insert_text((125, 160), "TYPE Z1" if numbers else "UNIT 101", fontsize=10)
        page.insert_text((50, 250), "DIMENSION 103")
        doc.save(pdf)
    dbfile = tmp_path / "db.sqlite"
    assert main(["match", "--input", str(pdf), "--project", "site",
                 "--db", str(dbfile), "--output", str(tmp_path),
                 "--logs", str(tmp_path / "logs"), "--recognition-style", str(style)]) == 0
    with closing(connect(dbfile)) as db:
        details, = db.execute(
            "SELECT details FROM text_candidates WHERE candidate_value=?", (text,)
        ).fetchone()
        assert json.loads(details)[hint]
        opposite = "Z1" if numbers else "101"
        assert db.execute("SELECT decision_status FROM text_candidates WHERE candidate_value=?",
                          (opposite,)).fetchone()[0] == "CONTEXT"
        assert db.execute("SELECT count(*) FROM spatial_pairs").fetchone()[0] == 0
    report = next((tmp_path / "excel").glob("*简易版.xlsx"))
    with closing(load_workbook(report, read_only=True)) as book:
        row, = list(book.active.values)[1:]
        assert row[:2] == ((text, None) if numbers else (None, text))
        assert row[3] == "1"


def test_aligned_room_and_type_in_separate_pdf_blocks(tmp_path):
    pdf = tmp_path / "level.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.draw_line((90, 120), (300, 120), width=1)
        page.insert_text((100, 55), "LEVEL 2 FLOOR PLAN")
        for y, number, family in ((160, "RM 01", "TYPE 9"), (230, "RM 12 (S)", "TYPE 2")):
            page.insert_text((110, y), number, fontsize=10, fontname="hebo")
            page.insert_text((110, y + 14), family, fontsize=9)
        page.insert_text((110, 310), "RM 24", fontsize=10)
        page.insert_text((110, 331), "TYPE 8", fontsize=9)
        page.insert_text((300, 400), "RM 25", fontsize=10)
        doc.save(pdf)
    dbfile = tmp_path / "db.sqlite"
    assert main(["match", "--input", str(pdf), "--db", str(dbfile), "--output", str(tmp_path),
                 "--logs", str(tmp_path / "logs")]) == 0
    with closing(connect(dbfile)) as db:
        pairs = db.execute(
            "SELECT decision,evidence FROM spatial_pairs WHERE decision <> 'UNRESOLVED'"
        ).fetchall()
        assert len(pairs) == 2
        for decision, evidence in pairs:
            assert decision == "MANUAL_REVIEW"
            assert json.loads(evidence)["cross_block_room_label"]
    path = next((tmp_path / "excel").glob("*简易版.xlsx"))
    with closing(load_workbook(path, read_only=True)) as book:
        assert [(number, family, floor) for number, family, _, floor in list(book.active.values)[1:]] == [
            ("RM 01", "TYPE 9", "2"),
            ("RM 12 (S)", "TYPE 2", "2"),
            ("RM 24", None, "2"),
        ]
