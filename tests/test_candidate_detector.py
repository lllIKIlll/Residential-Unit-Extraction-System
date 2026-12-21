import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pymupdf as fitz
import pytest
from openpyxl import load_workbook

from main import main
from src.candidate_detector import detect, rules_from
from src.models import Assessment, Status
from src.text_extractor import extract


@pytest.fixture
def rules():
    return rules_from(Path(__file__).parents[1] / "config/recognition_rules.json")


def read(labels, rules, state=Status.USABLE):
    with fitz.open() as doc:
        page = doc.new_page()
        for x, y, angle, label in labels:
            page.insert_text((x, y), label, fontsize=10, rotate=angle)
        return detect(list(enumerate(extract(page), 1)), Assessment(state, [], {}), rules)


@pytest.mark.parametrize(
    "text", ["203", "G01", "6.01", "AB101", "A-203", "A1", "00X/77.Z", "D4", "W02", "0100"]
)
def test_open_format(text, rules):
    (c,) = read([(50, 100, 0, text)], rules)
    assert c.value == text and c.status == "REVIEW"
    assert {"UNIT_ID", "UNIT_TYPE"} <= c.categories
    assert c.sources()[0]["raw"] == text


@pytest.mark.parametrize("angle", [0, 90, 180, 270])
@pytest.mark.parametrize(
    "prefix,value,kind", [("UNIT", "0020", "UNIT_ID"), ("TYPE", "A1.2", "UNIT_TYPE")]
)
def test_split_label(rules, angle, prefix, value, kind):
    dx, dy = {0: (1, 0), 90: (0, -1), 180: (-1, 0), 270: (0, 1)}[angle]
    dist = fitz.get_text_length(prefix, fontsize=10) + 10
    (c,) = read(
        [(200, 200, angle, prefix), (200 + dx * dist, 200 + dy * dist, angle, value)], rules
    )
    assert c.kind == kind and c.value == value
    assert c.ids == [1, 2] and c.status == "REVIEW"


@pytest.mark.parametrize("other", [(200, 100, 0), (78, 120, 0), (78, 100, 90)])
def test_no_forced_join(rules, other):
    out = read([(50, 100, 0, "UNIT"), (*other, "200")], rules)
    assert len(out) == 2 and not any(c.explicit for c in out)


def test_multiple_semantics_and_sources(rules):
    out = read([(50, 100, 0, "UNIT 010 TYPE X/4")], rules)
    assert [(c.kind, c.value) for c in out] == [("UNIT_ID", "010"), ("UNIT_TYPE", "X/4")]
    assert out[0].parts[0].end == out[1].parts[0].start
    assert out[0].box[2] <= out[1].box[0] + 0.001


def test_cluster_layout_not_pair(rules):
    out = read(
        [
            (80, 65 * i + y, 0, t)
            for i in range(3)
            for y, t in [(60, "TYPE A1.2"), (74, str(220 + i))]
        ],
        rules,
    )
    numbers = [c for c in out if c.value.isdigit()]
    assert len(numbers) == 3
    assert all(c.hints["neighbors"][0]["repeat_count"] == 3 for c in numbers)
    assert all(c.status == "REVIEW" and c.negative for c in numbers)


def test_unusable_and_hidden(rules):
    assert not read([(50, 100, 0, "UNIT 20")], rules, Status.CORRUPTED)
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((100, 100), "TYPE A2", render_mode=3)
        assert not detect(list(enumerate(extract(page))), Assessment(Status.USABLE, [], {}), rules)


def test_candidate_cli(tmp_path):
    path = tmp_path / "plan.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.draw_rect((10, 10, 500, 500))
        for x, y, t in [
            (50, 60, "LEVEL 01"),
            (50, 100, "UNIT"),
            (83, 100, "0010"),
            (50, 125, "TYPE B1"),
            (100, 200, "=1+1"),
        ]:
            page.insert_text((x, y), t, fontsize=10)
        doc.save(path)
    assert (
        main(
            [
                "candidates",
                "--input",
                str(path),
                "--output",
                str(tmp_path),
                "--db",
                str(tmp_path / "db"),
                "--logs",
                str(tmp_path / "logs"),
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(tmp_path / "db")) as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("""SELECT confidence_score,confidence_level FROM text_candidates
                             WHERE candidate_value='0010'""").fetchone() == (65, "MEDIUM")
        assert db.execute("""SELECT count(*) FROM candidate_sources JOIN text_candidates USING(candidate_id)
                             WHERE candidate_value='0010'""").fetchone() == (2,)
    rows = [
        json.loads(s)
        for s in next((tmp_path / "json").glob("*.jsonl")).read_text(encoding="utf8").splitlines()
    ]
    unit = next(r for r in rows if r["candidate_value"] == "0010")
    assert (unit["confidence_level"], unit["confidence_score"]) == ("MEDIUM", 65)
    assert unit["role_scores"]["UNIT_ID"]["evidence"]["weights"] == {
        "explicit": 35, "format": 10, "adjacency": 20
    }
    book = load_workbook(
        next(p for p in (tmp_path / "excel").glob("Candidates_*.xlsx") if "简易版" not in p.name)
    )
    assert all(c.data_type != "f" for row in book["Candidate_Review"] for c in row)
    assert "0010" in [c.value for c in book["Candidate_Review"]["H"]]
    book.close()


def test_merged_span_keeps_original_glyphs(rules):
    dist = fitz.get_text_length("TYPE", fontsize=10) + 5
    (c,) = read([(60, 100, 0, "TYPE"), (60 + dist, 100, 0, "A1.2")], rules)
    assert c.kind == "UNIT_TYPE" and c.value == "A1.2"
    assert "".join(p.raw for p in c.parts) == "TYPEA1.2"
    assert len(set(c.ids)) == 1


@pytest.mark.parametrize(
    "override",
    [
        {"unit_prefixes": ["type"]},
        {"scale_error_fraction": 1},
        {"wrong_key": 2},
        {"grid_pt": 0},
        {"type_prefixes": "TYPE"},
        {"line_angle_deg": 100},
    ],
)
def test_invalid_rules_rejected_before_batch(tmp_path, rules, override):
    path = tmp_path / "custom.json"
    path.write_text(json.dumps({**rules, **override}))
    with pytest.raises(ValueError):
        rules_from(path)


def test_multiple_alternatives_not_forced(rules):
    out = read([(50, 100, 0, "UNIT"), (82, 100, 0, "030"), (82, 101, 0, "050")], rules)
    assert len(out) == 3 and not any(c.explicit for c in out)
    assert {c.value for c in out} == {"UNIT", "030", "050"}


def test_explicit_without_walls_and_custom_prefix(rules):
    rules["unit_prefixes"].append("SUITE")
    a, b = read([(100, 80, 0, "SUITE X/07"), (100, 200, 0, "UNIT 200")], rules)
    assert all(c.kind == "UNIT_ID" and c.status == "REVIEW" for c in [a, b])
    assert a.value == "X/07" and b.value == "200"
