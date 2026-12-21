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
