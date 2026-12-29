from pathlib import Path

import pymupdf as fitz
import pytest

from src.candidate_detector import rules_from, detect
from src.models import Assessment, Status
from src.noise_filter import apply
from src.text_extractor import extract


def run(labels, status=Status.USABLE):
    cfg = rules_from(Path(__file__).parents[1] / "config/recognition_rules.json")
    with fitz.open() as doc:
        page = doc.new_page()
        for x, y, t in labels:
            page.insert_text((x, y), t, fontsize=10)
        cs = detect(list(enumerate(extract(page), 1)), Assessment(status, [], {}), cfg)
        apply(cs, cfg)
        return cs


@pytest.mark.parametrize(
    ("tag", "text"),
    [
        ("LEGEND", "LEGEND: UNIT 203"),
        ("LEGEND", "EXAMPLE TYPE B2"),
        ("AREA", "73 m²"),
        ("DIMENSION", "2030 mm"),
        ("ELEVATION", "FFL 1.250"),
        ("SCALE", "SCALE 1:125"),
        ("REVISION", "REV B"),
        ("DRAWING", "Sheet No. 2204"),
        ("STAIR", "STAIR S2"),
        ("CORRIDOR", "CORRIDOR C-1"),
        ("DOOR_WINDOW", "DOOR D4"),
        ("DOOR_WINDOW", "WINDOW W3"),
        ("TITLE", "DETAIL 02"),
        ("AXIS", "GRID A1"),
    ],
)
def test_qualified_interference(tag, text):
    cs = run([(30, 60, text)])
    assert cs and all(c.status == "EXCLUDED" and c.exclusion and tag in c.categories for c in cs)


@pytest.mark.parametrize(
    "text", ["D4", "W3", "A1", "203", "0120", "2000", "UNIT 020", "TYPE D1", "UNIT W3"]
)
def test_shape_is_not_an_exclusion(text):
    (c,) = run([(60, 80, text)])
    assert c.status == "REVIEW" and not c.exclusion


def test_legend_at_any_position_and_unrelated_annotation():
    texts = [
        (200, 240, "GENERAL LEGEND"),
        (200, 260, "G01"),
        (245, 260, "LEVEL + SEQUENCE NUMBER"),
        (200, 280, "TYPE A1"),
        (245, 280, "ROOM TYPE"),
        (45, 95, "TYPE A1"),
    ]
    out = run(texts)
    matches = [c for c in out if c.label == "TYPE A1"]
    assert {c.status for c in matches} == {"EXCLUDED", "REVIEW"}
    (sample,) = [c for c in out if c.value == "G01"]
    assert sample.status == "EXCLUDED" and sample.hints["legend_fields"]
    uncertain = run(texts, Status.REVIEW)
    assert all(c.status != "EXCLUDED" for c in uncertain)


def test_legend_proximity_only():
    cs = run([(50, 100, "LEGEND"), (50, 120, "UNIT 100")])
    (c,) = [c for c in cs if c.explicit]
    assert c.status == "REVIEW" and "LEGEND" in c.categories


def test_stack_has_context_not_pair():
    cs = run([(50, 100, "8.04"), (50, 113, "2 BED"), (50, 126, "85 m²")])
    (c,) = [x for x in cs if x.label == "8.04"]
    assert {e["kind"] for e in c.hints["residential_context"]} == {"AREA", "ROOM_DESCRIPTOR"}
    assert c.status == "REVIEW"


@pytest.mark.parametrize(("kind", "label"), [
    ("DIMENSION", "600 x 900 mm"), ("AXIS", "GRID LINE A"),
    ("DOOR_WINDOW", "Window #W3"), ("TITLE", "BALCONY DETAIL 02"),
    ("STAIR", "FIRE STAIR 1"), ("CORRIDOR", "COMMON CORRIDOR"),
    ("AREA", "GFA 80 m²"), ("ELEVATION", "RL.132.55"), ("SCALE", "Scale 1:100 @ A3"),
])
def test_noise_filter_groups(kind, label):
    from src.candidate_store import focus
    for c in run([(50, 100, label)]):
        assert c.status == "EXCLUDED" and c.hints["qualified_noise"] == kind
    for c in run([(50, 100, label)], Status.REVIEW):
        assert c.status != "EXCLUDED"
        if c.status == "REVIEW":
            assert focus(dict(candidate_categories=c.categories, decision_status=c.status,
                              candidate_type=c.kind, details=c.hints)).startswith("疑似干扰·")


@pytest.mark.parametrize(("label","x","excluded"), [
    ("A",100,True), ("7",100,False), ("007",100,False), ("TYPE A",100,False),
    ("0802",5,False), ("06. PREFINISHED METAL BALUSTRADE",100,True),
    ("Copyright © Woods Bagot 2018",100,True)])
def test_project_screen(label,x,excluded):
    from src.noise_filter import filter_review_queue
    cs = run([(x,100,label)])
    filter_review_queue(cs,fitz.Rect(0,0,600,800),{})
    assert all((c.status == "EXCLUDED") == excluded for c in cs)


def test_batch_candidate_screening(tmp_path):
    import json
    from main import main

    path = tmp_path / "plan.pdf"
    with fitz.open() as doc:
        for n in range(4):
            page = doc.new_page(width=600, height=800)
            page.draw_rect((30, 30, 570, 770))
            if n == 3:
                image = fitz.Pixmap(fitz.csRGB, (0, 0, 20, 20), False)
                image.clear_with(240)
                page.insert_image(page.rect, pixmap=image)
            labels = [(100, 100, f"UNIT 10{n}", 10, 0)]
            if n < 3:
                labels += [(100, 140, "SHEET NO", 10, 0), (100, 155, "TYPE B1", 10, 0)]
            if n == 0:
                labels += [
                    (100, 180, "ENSUITE", 10, 0), (100, 220, "TOILET", 10, 0),
                    (100, 260, "NO. 26", 10, 0), (10, 300, "108", 22, 0),
                    (100, 340, "109", 10, 90),
                ]
            for x, y, label, size, angle in labels:
                page.insert_text((x, y), label, fontsize=size, rotate=angle)
        doc.save(path)
    assert main(["analyze", "--input", str(path), "--db", str(tmp_path / "db"),
                 "--logs", str(tmp_path / "logs"), "--output", str(tmp_path)]) == 0
    rows = [json.loads(line) for line in next((tmp_path / "json").glob("Candidates_*.jsonl")).open()]
    labels = {r["normalized_label"]: r for r in rows}
    for label in ["TOILET", "109", "UNIT 103"]:
        assert labels[label]["decision_status"] == "EXCLUDED"
    assert sum(r["normalized_label"] == "TYPE B1" and r["decision_status"] == "REVIEW" for r in rows) == 3
    assert labels["SHEET NO"]["decision_status"] == "CONTEXT"
    def weights(label, role):
        return labels[label]["role_scores"][role]["evidence"]["weights"]
    assert weights("ENSUITE", "UNIT_TYPE")["room_type"] > 0
    assert weights("NO. 26", "UNIT_ID")["address"] < 0
    assert weights("108", "UNIT_ID")["peripheral"] < 0
    assert weights("108", "UNIT_ID")["large_font"] < 0


def test_direction_uses_display_rotation():
    from src.noise_filter import filter_review_queue

    cfg = rules_from(Path(__file__).parents[1] / "config/recognition_rules.json")
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((100, 150), "TYPE B1", rotate=90)
        page.insert_text((100, 200), "TYPE B2")
        page.set_rotation(90)
        candidates = detect(list(enumerate(extract(page), 1)), Assessment(Status.USABLE, [], {}), cfg)
        filter_review_queue(candidates, page.rect * page.derotation_matrix, cfg, page_rotation=90)
    assert {c.label: c.status for c in candidates} == {"TYPE B1": "REVIEW", "TYPE B2": "EXCLUDED"}


def test_length_and_added_vocabulary():
    from src.noise_filter import filter_review_queue

    candidates = run([
        (80, 100, "APARTMENT W-0102"),
        (80, 140, "APARTMENT W-01023"),
        (80, 180, "DWELLING N-301"),
        (80, 220, "UNIT TYPE C1"),
        (80, 260, "SUB PENTHOUSE"),
        (80, 300, "UNIT TYPE A1 / B1"),
        (80, 340, "UNIT TYPE A"),
        (80, 380, "A"),
        (80, 420, "TWIN DORM"),
        (80, 460, "Queen Studio"),
        (80, 500, "TWIN STUDIO"),
        (80, 540, "QUEEN DORM"),
    ])
    filter_review_queue(candidates, fitz.Rect(0, 0, 600, 800), {})
    by_label = {c.label: c for c in candidates}
    assert by_label["APARTMENT W-0102"].status == "REVIEW"
    assert by_label["APARTMENT W-01023"].status == "REVIEW"
    assert by_label["UNIT TYPE A1 / B1"].value == "A1 / B1"
    assert by_label["UNIT TYPE A1 / B1"].status == "REVIEW"
    assert by_label["UNIT TYPE A"].status == "REVIEW"
    assert by_label["A"].status == "EXCLUDED"
    for phrase in ("TWIN DORM", "Queen Studio", "TWIN STUDIO", "QUEEN DORM"):
        assert "DWELLING_TYPE_WORD" in by_label[phrase].categories
        assert by_label[phrase].status == "REVIEW"
    assert by_label["DWELLING N-301"].kind == "UNIT_ID"
    assert by_label["UNIT TYPE C1"].kind == "UNIT_TYPE"
    assert "DWELLING_TYPE_WORD" in by_label["SUB PENTHOUSE"].categories


@pytest.mark.parametrize("text", ["A: 23,73 m", "23.73 m", "AREA: 23.73 m"])
def test_area_with_separate_superscript_excludes_number_and_unit(text):
    cfg = rules_from(Path(__file__).parents[1] / "config/recognition_rules.json")
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((50, 80), "TYPE 1", fontsize=10)
        page.insert_text((50, 100), text, fontsize=10)
        page.insert_text((50 + fitz.get_text_length(text, fontsize=10), 97), "2", fontsize=6)
        page.insert_text((50, 120), "RM 07", fontsize=10)
        cs = detect(list(enumerate(extract(page), 1)), Assessment(Status.USABLE, [], {}), cfg)
        apply(cs, cfg)
    (area,) = [c for c in cs if "AREA" in c.categories]
    assert area.status == "EXCLUDED"
    assert [part.raw for part in area.parts] == [text, "2"]
    assert {c.label for c in cs if c.status == "REVIEW"} == {"TYPE 1", "RM 07"}


@pytest.mark.parametrize(("coverage", "status"), [(0.79, "REVIEW"), (0.8, "REVIEW"), (0.801, "EXCLUDED")])
def test_image_coverage_cutoff(coverage, status):
    from src.noise_filter import filter_review_queue

    (candidate,) = run([(80, 100, "UNIT 201")])
    filter_review_queue([candidate], fitz.Rect(0, 0, 600, 800), {}, image_coverage=coverage)
    assert candidate.status == status
    if status == "EXCLUDED":
        assert "超过 80%" in candidate.exclusion


def test_image_coverage_is_checked_independently_on_each_pdf_page(tmp_path):
    import json
    import sqlite3
    from contextlib import closing
    from main import main

    path = tmp_path / "Mixed coverage.pdf"
    with fitz.open() as doc:
        image = fitz.Pixmap(fitz.csRGB, (0, 0, 8, 8), False)
        image.clear_with(240)
        for level, width in enumerate((810, 800, 600, 900), 1):
            page = doc.new_page(width=1000, height=1000)
            page.insert_image(fitz.Rect(0, 0, width, 1000), pixmap=image, keep_proportion=False)
            page.draw_rect((75, 90, 425, 500))
            page.insert_text((95, 55), f"LEVEL {level} FLOOR PLAN", fontsize=12)
            page.insert_text((130, 160), f"UNIT {level}01", fontsize=12)
            page.insert_text((130, 230), "LOBBY", fontsize=12)
            if level == 4:
                for i in range(24):
                    y = 300 + 20 * i
                    page.draw_rect((120, y - 14, 400, y + 5))
                    page.insert_text((130, y), "LIVING ROOM")
        doc.save(path)
    db = tmp_path / "run.sqlite"
    assert main(["match", "--input", str(path), "--db", str(db),
                 "--output", str(tmp_path), "--logs", str(tmp_path / "logs")]) == 0
    with closing(sqlite3.connect(db)) as conn:
        pages = conn.execute("""
            SELECT p.page_number,p.metrics,c.decision_status
            FROM pdf_pages p JOIN text_candidates c USING(page_id)
            WHERE c.candidate_type='UNIT_ID' ORDER BY p.page_number
        """).fetchall()
    assert [(i, json.loads(metrics)["image_coverage"], status) for i, metrics, status in pages] == [
        (1, 0.81, "EXCLUDED"), (2, 0.80, "REVIEW"), (3, 0.60, "REVIEW"), (4, 0.90, "REVIEW"),
    ]


def test_dorm_studio_family_spans_two_aligned_lines():
    from src.noise_filter import filter_review_queue

    candidates = run([(80, 100, "QUEEN\nSTUDIO")])
    filter_review_queue(candidates, fitz.Rect(0, 0, 600, 800), {})
    families = [c for c in candidates if "DWELLING_TYPE_WORD" in c.categories]
    assert [(c.label, c.status, len(c.ids)) for c in families] == [
        ("QUEEN STUDIO", "REVIEW", 2),
    ]
