from contextlib import closing

import pytest
from openpyxl import load_workbook
from test_spatial_matching import plan  # noqa: F401

from main import ROOT, main
from src import confidence, review, spatial


def package(db, folder):
    batch = db.execute("SELECT batch_id FROM processing_batches").fetchone()[0]
    return review.export(db, batch, folder, confidence.load(confidence.DEFAULT))


def edit(sheet, row, values):
    headers = {cell.value: cell.column for cell in sheet[1]}
    for name, value in values.items():
        sheet.cell(row, headers[name]).value = value


def test_confidence_caps():
    cfg = confidence.load(confidence.DEFAULT)
    signals = ["explicit", "adjacency", "inside", "closed", "repetition", "format"]
    assert confidence.score(cfg, signals)[:2] == (100, "HIGH")
    score, grade, evidence = confidence.score(cfg, signals, ["轴号疑点"])
    assert score == cfg["medium"] - 1 and grade == "LOW"
    assert evidence["blockers"] == ["轴号疑点"]


def test_review_cli_manual_number_and_retry(plan, tmp_path):  # noqa: F811
    db, _ = plan
    batch = db.execute("SELECT batch_id FROM processing_batches").fetchone()[0]
    args = [
        "--db",
        str(tmp_path / "db.sqlite"),
        "--output",
        str(tmp_path),
        "--logs",
        str(tmp_path / "logs"),
    ]
    assert main(["review-export", "--batch", batch, *args]) == 0
    (path,) = tmp_path.glob("*/Residential_Extraction_INITIAL.xlsx")
    region = db.execute("""SELECT l.region_key,l.page_id,l.candidate_id FROM spatial_labels l
                            JOIN text_candidates c USING(candidate_id)
                            WHERE c.candidate_value='B1'""").fetchone()
    with closing(load_workbook(path)) as book:
        sh = book["Dwelling_Decisions"]
        edit(
            sh,
            2,
            {
                "人工决定": "CONFIRM",
                "页面ID": region["page_id"],
                "楼栋": "A",
                "楼层": "9",
                "空间键": "east",
                "当前版本": 0,
                "区域ID列表": region["region_key"],
                "型候选ID": region["candidate_id"],
                "人工住宅号": "0001",
                "确认住宅用途": "YES",
                "核对跨图重叠": "YES",
            },
        )
        book.save(path)
    for _ in range(2):
        assert main(["review-import", "--review-file", str(path), *args]) == 0
    assert db.execute("SELECT count(*) FROM dwelling_events").fetchone()[0] == 1
    assert tuple(db.execute("SELECT status,unit_id,temp_id FROM dwelling_events").fetchone()) == (
        "MANUAL_UNVERIFIED",
        "0001",
        None,
    )
    report = next(tmp_path.glob("*/Residential_Extraction_PARTIALLY_REVIEWED.xlsx"))
    with closing(load_workbook(report, read_only=True)) as book:
        values = list(book["Residential_Details"].values)
        assert "MANUAL_UNVERIFIED" in values[1] and "0001" in values[1]

    from src.acceptance_audit import audit
    from src.simple_excel import companion

    trail = audit(db, batch, "site")
    assert trail["manual_history_retention"] == 1
    assert trail["numeric_registrations_checked"] == 1
    assert trail["isolated_numeric_false_accepts"] == 0
    with closing(load_workbook(companion(report), read_only=True)) as book:
        rows = list(book["住宅配对核对"].iter_rows(min_row=2, values_only=True))
        (row,) = [r for r in rows if "人工住宅号 0001 待验证" in r[2]]
        assert row[:2] == (None, "TYPE B1")
        assert any(r[:2] == ("901", "TYPE A1") and "自动配对" in r[2] for r in rows)


def test_review_stale_formula_and_final(plan):  # noqa: F811
    db, folder = plan
    cfg = spatial.load_rules(ROOT / "config/spatial_rules.json")
    one = package(db, folder)
    stale = package(db, folder)
    with closing(load_workbook(one)) as b:
        sh = b["Manual_Review"]
        edit(sh, 2, {"人工决定": "=1+1"})
        b.save(one)
    with pytest.raises(ValueError, match="公式"):
        review.import_workbook(db, one, cfg)
    assert db.execute("SELECT count(*) FROM review_imports").fetchone()[0] == 0
    for path in (one, stale):
        with closing(load_workbook(path)) as b:
            sh = b["Manual_Review"]
            for i in range(2, sh.max_row + 1):
                edit(sh, i, {"人工决定": "排除"})
            edit(
                b["Page_Review"],
                2,
                {"人工决定": "EXCLUDE"},
            )
            b.save(path)
    _, batch, rules = review.import_workbook(db, one, cfg)
    with pytest.raises(ValueError, match="版本过期"):
        review.import_workbook(db, stale, cfg)
    final = review.export(db, batch, folder, rules)
    assert final.name == "Residential_Extraction_FINAL.xlsx"
    with closing(load_workbook(final.with_stem(final.stem + "_简易版"), read_only=True)) as book:
        assert len(list(book["住宅配对核对"].values)) == 1


def test_count_conflict_rolls_back(plan):  # noqa: F811
    db, folder = plan
    path = package(db, folder)
    with closing(load_workbook(path)) as book:
        edit(
            book["Page_Review"],
            2,
            {
                "人工决定": "CONFIRM",
                "确认楼栋": "A",
                "确认楼层": "9",
                "确认住宅数量": 2,
            },
        )
        book.save(path)
    with pytest.raises(ValueError, match="确认数量"):
        review.import_workbook(db, path, spatial.load_rules(ROOT / "config/spatial_rules.json"))
    assert db.execute("SELECT count(*) FROM review_events").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM review_imports").fetchone()[0] == 0


def test_manual_review_front_sheet_confirms_role_without_reason(plan):
    db, folder = plan
    path = package(db, folder)
    with closing(load_workbook(path)) as book:
        assert book.sheetnames[0] == book.active.title == "Manual_Review"
        sheet = book.active
        headers = {cell.value: cell.column for cell in sheet[1]}
        assert headers["人工决定"] == 1
        assert sheet.column_dimensions[sheet.cell(1, headers["复核ID"]).column_letter].hidden
        assert not {"坐标", "人工确认值", "人工类别", "复核人员", "复核理由"} & headers.keys()
        row = next(i for i in range(2, sheet.max_row + 1) if sheet.cell(i, headers["候选号"]).value == "901")
        edit(sheet, row, {"人工决定": "确认住宅号"})
        book.save(path)
    review.import_workbook(db, path, spatial.load_rules(ROOT / "config/spatial_rules.json"))
    event = db.execute("SELECT action, decision, reason FROM review_events").fetchone()
    assert event["action"] == "CONFIRM"
    assert '"value":"901"' in event["decision"]
    assert event["reason"] == ""
