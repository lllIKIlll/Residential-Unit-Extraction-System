"""Native vectors with known geometric distances, including conflicting scales."""

from pathlib import Path

import pymupdf as fitz
import pytest

from src import dimension_analyzer as dims
from src.candidate_detector import detect, rules_from
from src.models import Assessment, Status
from src.noise_filter import apply
from src.text_extractor import extract, visible_lines


@pytest.fixture
def cfg():
    return rules_from(Path(__file__).parents[1] / "config/recognition_rules.json")


def chain(
    cfg,
    labels=("2500", "2500"),
    scale="SCALE 1:50",
    unit="DIMENSIONS IN MM",
    repeat=False,
    wall=False,
    ticks=True,
    state=Status.USABLE,
    rotation=0,
):
    with fitz.open() as doc:
        page = doc.new_page(width=800, height=800)
        for i, text in enumerate((scale, unit)):
            if text:
                page.insert_text((50, 60 + i * 18), text, fontsize=10)
        segment = 50 * 72 / 25.4
        for y in [200, 240] if repeat else [200]:
            for i, text in enumerate(labels):
                x = 80 + i * segment
                page.draw_line((x, y), (x + segment, y), width=0.3)
                page.insert_text(
                    (x + segment / 2 - fitz.get_text_length(text, fontsize=10) / 2, y - 5),
                    text,
                    fontsize=10,
                )
            for i in range(len(labels) + 1):
                x = 80 + i * segment
                page.draw_line((x, y - 12), (x, y + 12), width=0.3)
                if ticks:
                    page.draw_line((x - 3, y - 3), (x + 3, y + 3), width=0.3)
        if wall:
            page.draw_line((75, 207), (530, 207), width=2)
        page.set_rotation(rotation)
        objects = extract(page)
        cs = detect(list(enumerate(objects, 1)), Assessment(state, [], {}), cfg)
        apply(cs, cfg)
        result = dims.analyze(page, cs, visible_lines(objects), cfg)
        return [c for c in cs if c.label in labels], result


@pytest.mark.parametrize(
    ("scale", "unit", "text"),
    [
        ("1:50", "ALL DIMENSIONS ARE IN MM", "2500"),
        ("1 : 50", "DIMENSIONS IN CM", "250"),
        ("SCALE 1:50", "DIMENSIONS IN METRES", "2.5"),
        ("SCALE 1:200", "UNITS: mm", "10000"),
        ("1:25", "DIMENSIONS IN INCHES", "49.21"),
    ],
)
def test_calibrated_chain(cfg, scale, unit, text):
    items, result = chain(cfg, (text, text), scale, unit, rotation=90)
    assert len(items) == 2 and result["trusted"]
    for c in items:
        d = c.hints["dimension"]
        assert c.status == "EXCLUDED" and c.exclusion
        assert d["marks"] == 4 and d["matches_scale"] and d["shared_ends"]
        assert d["angle_error_deg"] == pytest.approx(0)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"scale": ""},
        {"unit": ""},
        {"scale": "1:50   1:100"},
        {"scale": "NTS 1:50"},
        {"labels": ("2500", "2000")},
        {"labels": ("2500",)},
        {"ticks": False},
        {"unit": "UNITS: cm    DIMENSIONS IN MM"},
    ],
)
def test_disable_unreliable_calibration(cfg, kwargs):
    items, scale = chain(cfg, **kwargs)
    assert not scale["trusted"] and scale["reason"]
    assert all(c.status == "REVIEW" for c in items)


def test_conflicts_override_geometry(cfg):
    items, scale = chain(cfg, ("2500", "2500", "UNIT 2500"), repeat=True)
    assert scale["trusted"] and items[0].hints["dimension"]["parallel_text_ids"]
    assert all(c.status == "REVIEW" for c in items if c.explicit)
    assert any(c.explicit for c in items)
    items, scale = chain(cfg, wall=True)
    assert all(c.hints["dimension"]["wall_distance_pt"] is not None for c in items)
    assert all(c.status == "REVIEW" for c in items)
    items, _ = chain(cfg, state=Status.REVIEW)
    assert all(c.status == "REVIEW" for c in items)


def test_style_and_circle_only_hints(cfg):
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((40, 60), "3400 mm", fontsize=10)
        page.insert_text((100, 160), "0120", fontsize=10)
        page.insert_text((160, 200), "A", fontsize=10)
        page.draw_circle((163, 196), 10)
        objs = extract(page)
        candidates = detect(list(enumerate(objs, 1)), Assessment(Status.USABLE, [], {}), cfg)
        apply(candidates, cfg)
        dims.analyze(page, candidates, visible_lines(objs), cfg)
        first, number, axis = candidates
        assert first.status == "EXCLUDED"
        assert number.hints["dimension"]["dimension_style"] and number.status == "REVIEW"
        assert "AXIS" in axis.categories and axis.status == "REVIEW"


def test_vertical_dimension_marks(cfg):
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((150, 170), "5600", fontsize=10, rotate=90)
        page.draw_line((160, 90), (160, 230), width=0.25)
        for y in (90, 230):
            for dx in [4, -4]:
                page.draw_line((160, y), (160 + dx, y + 5), width=0.25)
            page.draw_line((135, y), (175, y), width=0.25)
        objs = extract(page)
        cs = detect(list(enumerate(objs)), Assessment(Status.USABLE, [], {}), cfg)
        dims.analyze(page, cs, visible_lines(objs), cfg)
        d = cs[0].hints["dimension"]
        assert d["marks"] == 4 and all(e["paired_wings"] for e in d["ends"])
        assert cs[0].status == "REVIEW"
