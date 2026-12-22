"""Verify that GUI result paths point to this run's published artifacts."""

import json
from uuid import uuid4

import pytest


@pytest.fixture
def get_artifacts():
    pytest.importorskip("tkinter")
    from gui import artifacts

    return artifacts


def test_gui_resolves_batch_output_with_chinese_paths(tmp_path, get_artifacts):
    batch = uuid4().hex
    root = tmp_path / "批次结果"
    root.mkdir()
    table = root / "住宅_简易版.xlsx"
    table.touch()
    manifest = root / "Run_Report.json"
    manifest.write_text(json.dumps({
        "batch_id": batch,
        "artifacts": {"analysis_summary": table.name, "analysis": "missing.xlsx"},
    }), encoding="utf-8")

    assert get_artifacts(["一条普通日志", str(manifest)]) == (batch, {"analysis_summary": table})

    review = root / "Review.xlsx"
    review.touch()
    companion = review.with_stem(review.stem + "_简易版")
    companion.touch()
    assert get_artifacts([str(review)]) == (None, {"review": review, "review_summary": companion})
