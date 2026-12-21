import hashlib
import json
import shutil
import sqlite3
from contextlib import closing

import pymupdf as fitz
import pytest
from openpyxl import load_workbook

from conftest import add_plan, add_scan
from main import main
from src.database_manager import connect
from src.excel_exporter import safe_text
from src.models import Status


def invoke(tmp_path, source, command="extract"):
    return main(
        [
            command,
            "--input",
            str(source),
            "--output",
            str(tmp_path / "结果"),
            "--db",
            str(tmp_path / "data.db"),
            "--logs",
            str(tmp_path / "logs"),
        ]
    )


def report(tmp_path):
    (path,) = (tmp_path / "结果/reports").glob("*.json")
    return json.loads(path.read_text(encoding="utf-8"))


def test_full_batch(tmp_path):
    root = tmp_path / "图纸 空格"
    (root / "子目录").mkdir(parents=True)
    pdf = root / "楼栋.PDF"
    with fitz.open() as doc:
        add_plan(doc, rotate=90)
        add_scan(doc)
        add_plan(doc, title="LEVEL 11 FLOOR PLAN", rotate=270)
        doc.save(pdf)
    before = hashlib.sha256(pdf.read_bytes()).hexdigest()
    alias = root / "子目录/副本.pdf"
    shutil.copyfile(pdf, alias)
    (root / "无关.txt").write_text("skip")
    (root / "坏.pdf").write_bytes(b"abc")
    with fitz.open() as doc:
        add_plan(doc)
        doc.save(
            root / "加密.pdf",
            encryption=fitz.PDF_ENCRYPT_AES_256,
            owner_pw="synthetic",
            user_pw="test",
        )
    assert invoke(tmp_path, root) == 1
    assert hashlib.sha256(pdf.read_bytes()).hexdigest() == before
    result = report(tmp_path)
    assert len(result["files"]) == 3
    assert sum(r["processing_status"] == "PROCESSING_ERROR" for r in result["files"]) == 2
    (item,) = [r for r in result["files"] if r["file_hash"] == before]
    assert item["duplicate_count"] == 1
    assert {item["file_path"], *item["duplicate_paths"]} == {str(pdf), str(alias)}
    assert item["text_layer_status"] == Status.PARTIAL
    assert (item["usable"], item["unavailable"]) == (2, 1)
    assert [p["floor_id"] for p in result["pages"]] == ["9", None, "11"]
    assert [p["rotation"] for p in result["pages"]] == [90, 0, 270]

    with closing(connect(tmp_path / "data.db")) as db:
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert db.execute("SELECT count(*) FROM pdf_text_objects").fetchone()[0] == 12
        obj = db.execute(
            "SELECT * FROM pdf_text_objects WHERE raw_text='VERTICAL' ORDER BY text_id"
        ).fetchone()
        assert json.loads(obj["text_direction"]) == [0, -1]
        assert obj["font_name"] == "Helvetica" and obj["font_size"] == 11
        chars = json.loads(obj["character_sources"])
        assert "".join(c["c"] for c in chars) == obj["raw_text"]
        assert len({c["id"] for c in chars}) == len(chars)
        assert chars[0]["origin"] == [370, 400] and len(chars[0]["bbox"]) == 4
        assert obj["x0"] < 370 < obj["x1"]
        page = result["pages"][0]
        assert (page["page_width"], page["page_height"]) == (500, 700)
        point = fitz.Point(*chars[0]["origin"]) * fitz.Matrix(*page["rotation_matrix"])
        assert tuple(point) == pytest.approx((300, 370))
        assert db.execute("SELECT count(*) FROM processing_logs").fetchone()[0] == 6
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO file_aliases VALUES (-1, 'missing')")
    (log,) = (tmp_path / "logs").glob("*.jsonl")
    assert all(
        json.loads(line)["batch_id"] == result["batch_id"]
        for line in log.read_text(encoding="utf-8").splitlines()
    )
    (excel,) = (tmp_path / "结果/excel").glob("*.xlsx")
    book = load_workbook(excel)
    assert book.sheetnames == ["File_Report", "Page_Report", "Raw_Text"]
    for sheet in book:
        assert sheet.freeze_panes == "A2" and sheet.auto_filter.ref
    cells = {row[8].value: row[8] for row in list(book["Raw_Text"].rows)[1:]}
    for value in ["0010", "=1+1"]:
        assert cells[value].data_type == "s" and cells[value].number_format == "@"
    book.close()


def test_repeat_changed_version_and_conflicting_alias(tmp_path):
    source = tmp_path / "input"
    source.mkdir()
    path = source / "LEVEL_02.pdf"
    with fitz.open() as doc:
        add_plan(doc, title="FLOOR PLAN")
        doc.save(path)
    other = source / "LEVEL_03.pdf"
    shutil.copyfile(path, other)
    assert invoke(tmp_path, source, "inspect") == 0
    page = report(tmp_path)["pages"][0]
    assert page["floor_id"] is None and page["review_reasons"]
    workbook = load_workbook(next((tmp_path / "结果/excel").glob("*.xlsx")))
    assert workbook.sheetnames == ["File_Report", "Page_Report"]
    workbook.close()
    assert invoke(tmp_path, path) == 0
    with fitz.open() as doc:
        add_scan(doc)
        path.write_bytes(doc.tobytes())
    assert invoke(tmp_path, path) == 0
    with closing(sqlite3.connect(tmp_path / "data.db")) as db:
        assert db.execute(
            "SELECT count(*),count(DISTINCT file_hash) FROM pdf_files"
        ).fetchone() == (3, 2)
        assert db.execute("SELECT floor_id FROM pdf_pages ORDER BY page_id").fetchall()[1] == ("2",)
    assert len(list((tmp_path / "结果/excel").glob("*.xlsx"))) == 3


@pytest.mark.parametrize("target", ["extract", "assess"])
def test_page_failure_isolated(tmp_path, monkeypatch, target):
    from src import pipeline

    original = getattr(pipeline, target)

    def fail_first(page, *args):
        if page.number == 0:
            raise RuntimeError("test page failure")
        return original(page, *args)

    monkeypatch.setattr(pipeline, target, fail_first)
    path = tmp_path / "sample.pdf"
    with fitz.open() as doc:
        add_plan(doc)
        add_plan(doc)
        doc.save(path)
    assert invoke(tmp_path, path) == 1
    result = report(tmp_path)
    assert [r["text_layer_status"] for r in result["pages"]] == [Status.ERROR, Status.USABLE]
    assert "test page failure" in result["files"][0]["error_message"]
    with closing(sqlite3.connect(tmp_path / "data.db")) as db:
        assert db.execute("SELECT count(*) FROM pdf_text_objects").fetchone()[0] == (
            12 if target == "assess" else 6
        )


def test_empty_and_missing_input(tmp_path):
    assert invoke(tmp_path, tmp_path / "missing") == 2
    empty = tmp_path / "empty"
    empty.mkdir()
    assert invoke(tmp_path, empty) == 2
    with closing(sqlite3.connect(tmp_path / "data.db")) as db:
        assert db.execute("SELECT processing_status FROM processing_batches").fetchall() == [
            ("FAILED",),
            ("FAILED",),
        ]


def test_excel_limits():
    assert safe_text("A\x00B") == "A\\u0000B"
    text = safe_text("房" * 40000)
    assert len(text) <= 32767 and "SQLite" in text


def test_debug_raw_chinese_title(tmp_path):
    path = tmp_path / "原生文字.pdf"
    with fitz.open() as doc:
        page = add_plan(doc, title="FLOOR PLAN")
        page.insert_text((50, 410), "第９层平面图", fontname="china-s")
        doc.save(path)
    assert (
        main(
            [
                "extract",
                "--debug",
                "--input",
                str(path),
                "--output",
                str(tmp_path),
                "--db",
                str(tmp_path / "test.db"),
                "--logs",
                str(tmp_path / "logs"),
            ]
        )
        == 0
    )
    (f,) = (tmp_path / "debug").glob("*.jsonl")
    spans = [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines()]
    (title,) = [span for span in spans if span["raw_text"] == "第９层平面图"]
    assert title["normalized_text"] == "第9层平面图"
    assert title["character_sources"][1]["c"] == "９"
    with closing(sqlite3.connect(tmp_path / "test.db")) as db:
        assert db.execute("SELECT floor_raw_text,floor_id FROM pdf_pages").fetchone() == (
            "第９层平面图",
            "9",
        )


def test_project_per_batch_and_no_inferred_missing_floor(tmp_path):
    root = tmp_path / "同一项目"
    root.mkdir()
    for index, title in enumerate(["LEVEL 02", "LEVEL 04", "LEVEL 05-12 - TYPICAL"]):
        with fitz.open() as doc:
            add_plan(doc, title=title, rotate=90)
            doc.save(root / f"sheet{index}.pdf")
    for project in ["工程甲", "工程乙"]:
        assert (
            main(
                [
                    "extract",
                    "--input",
                    str(root),
                    "--project",
                    project,
                    "--db",
                    str(tmp_path / "db"),
                    "--output",
                    str(tmp_path / project),
                    "--logs",
                    str(tmp_path / "logs"),
                    "--debug",
                ]
            )
            == 0
        )
        result = json.loads(next((tmp_path / project / "reports").glob("*.json")).read_text())
        assert [p["floor_id"] for p in result["pages"]] == ["2", "4", None]
        assert all(
            p["project_label"] == project and p["building_id"] is None for p in result["pages"]
        )
        book = load_workbook(next((tmp_path / project / "excel").glob("*.xlsx")))
        for sheet in book:
            values = sheet.values
            idx = next(values).index("项目标识")
            assert {row[idx] for row in values} == {project}
        book.close()
    with closing(connect(tmp_path / "db")) as db:
        assert db.execute("SELECT count(*) FROM batch_projects").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM pdf_files").fetchone()[0] == 6


def test_file_over_32_mib_disk_read(tmp_path, monkeypatch):
    """An uncompressed image XObject makes this a real large PDF on disk."""
    path = tmp_path / "大图纸.pdf"
    with fitz.open() as doc:
        page = add_plan(doc)
        pix = fitz.Pixmap(fitz.csRGB, (0, 0, 3500, 3300), False)
        pix.clear_with(210)
        page.insert_image((40, 500, 150, 610), pixmap=pix)
        add_plan(doc, title="LEVEL 11 FLOOR PLAN")
        doc.save(path, deflate=False)
    assert path.stat().st_size > 32 * 1024**2
    original = type(path).read_bytes

    def guarded(self):
        if self == path:
            raise AssertionError("full PDF read")
        return original(self)

    monkeypatch.setattr(type(path), "read_bytes", guarded)
    assert invoke(tmp_path, path) == 0
    result = report(tmp_path)
    assert [p["floor_id"] for p in result["pages"]] == ["9", "11"]
    assert result["files"][0]["file_size"] == path.stat().st_size


def test_changed_hash_rolls_back_file_pages(tmp_path, monkeypatch):
    from src import pipeline

    path = tmp_path / "example.pdf"
    with fitz.open() as doc:
        add_plan(doc)
        doc.save(path)
    hashes = iter([pipeline.digest(path), "0" * 64])
    monkeypatch.setattr(pipeline, "digest", lambda _: next(hashes))
    assert invoke(tmp_path, path) == 1
    result = report(tmp_path)
    assert result["pages"] == []
    assert "发生变化" in result["files"][0]["error_message"]
    with closing(connect(tmp_path / "data.db")) as db:
        assert db.execute("SELECT count(*) FROM pdf_text_objects").fetchone()[0] == 0


def test_analysis_report_and_source_history(tmp_path):
    path = tmp_path / "同行.pdf"
    with fitz.open() as doc:
        page = add_plan(doc)
        for y, text in [
            (330, "LEGEND: TYPE B3"),
            (430, "UNIT 0100"),
            (470, "3400 mm"),
            (500, "SCALE 1:50"),
            (520, "SCALE 1:100"),
        ]:
            page.insert_text((60, y), text)
        doc.save(path)
    assert invoke(tmp_path, path, "extract") == 0
    assert invoke(tmp_path, path, "analyze") == 0
    with closing(connect(tmp_path / "data.db")) as db:
        assert db.execute("SELECT count(*) FROM pdf_files").fetchone()[0] == 2
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert (
            db.execute("""SELECT count(*) FROM text_candidates c JOIN pdf_pages p USING(page_id)
            JOIN pdf_files f USING(file_id) JOIN processing_batches b USING(batch_id)
            WHERE b.command='extract'""").fetchone()[0]
            == 0
        )
        assert (
            db.execute(
                "SELECT count(*) FROM text_candidates WHERE decision_status='EXCLUDED' AND exclusion_reason IS NULL"
            ).fetchone()[0]
            == 0
        )
        for raw, chars, start, end, source_order, sources in db.execute("""
            SELECT t.raw_text,t.character_sources,s.char_start,s.char_end,s.source_order,c.sources
            FROM candidate_sources s JOIN text_candidates c USING(candidate_id)
            JOIN pdf_text_objects t ON t.text_id=s.text_id"""):
            data = json.loads(sources)[source_order]
            assert data["raw"] == raw[start:end]
            assert data["char_ids"] == [x["id"] for x in json.loads(chars)[start:end]]
    book = load_workbook(
        next(p for p in (tmp_path / "结果/excel").glob("Analysis_*.xlsx") if "简易版" not in p.name)
    )
    assert {"Candidate_Review", "Scale_Check", "Dimension_Risk", "Exclusion_Log"} <= set(
        book.sheetnames
    )
    assert "0100" in [c.value for c in book["Candidate_Review"]["H"]]
    assert "3400 mm" in [c.value for c in book["Exclusion_Log"]["H"]]
    assert "多义" in book["Scale_Check"]["G2"].value
    book.close()


def test_candidate_analysis_error_keeps_native_spans(tmp_path, monkeypatch):
    from src import dimension_analyzer

    def fail(*args):
        raise RuntimeError("geometry exception")

    monkeypatch.setattr(dimension_analyzer, "analyze", fail)
    path = tmp_path / "fail.pdf"
    with fitz.open() as doc:
        add_plan(doc)
        doc.save(path)
    assert invoke(tmp_path, path, "analyze") == 1
    assert "geometry exception" in report(tmp_path)["files"][0]["error_message"]
    with closing(connect(tmp_path / "data.db")) as db:
        assert db.execute("SELECT count(*) FROM pdf_text_objects").fetchone()[0] > 0
        assert not db.execute("SELECT * FROM text_candidates").fetchall()
