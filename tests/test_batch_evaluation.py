import json
from contextlib import closing

import pymupdf as fitz
import pytest

from main import main
from src import evaluation
from src.database_manager import connect
from src.file_manager import digest
from src.pipeline import Batch


def plan(path, n):
    with fitz.open() as doc:
        page = doc.new_page()
        page.draw_rect((40, 80, 300, 250), width=1)
        page.insert_text((40, 50), f"LEVEL {n} FLOOR PLAN")
        page.insert_text((80, 110), "UNIT 001")
        page.insert_text((80, 130), "TYPE A1")
        doc.save(path)


def options(tmp_path):
    return [
        "--db",
        str(tmp_path / "batch.db"),
        "--logs",
        str(tmp_path / "logs"),
        "--output",
        str(tmp_path / "reports"),
    ]


def test_interrupted_batch_resume_and_reexport(tmp_path, monkeypatch):
    source = tmp_path / "input"
    source.mkdir()
    plan(source / "one.pdf", 1)
    plan(source / "two.pdf", 2)
    (source / "three.pdf").write_bytes(b"corrupt")
    (source / "one-copy.pdf").write_bytes((source / "one.pdf").read_bytes())
    original = Batch.process_file

    def interrupt(self, paths, key, read_error=None):
        if paths[0].name == "three.pdf":
            raise KeyboardInterrupt()
        original(self, paths, key, read_error)

    with monkeypatch.context() as patch:
        patch.setattr(Batch, "process_file", interrupt)
        with pytest.raises(KeyboardInterrupt):
            main(["run", "--project", "test", "--input", str(source), *options(tmp_path)])
    with closing(connect(tmp_path / "batch.db")) as db:
        batch = db.execute("SELECT batch_id FROM batch_jobs").fetchone()[0]
        before = [tuple(r) for r in db.execute("SELECT file_id,file_hash FROM pdf_files")]
        assert len(before) == 1
        broken = source / "three.pdf"
        changed = broken.read_bytes()
        broken.write_bytes(changed + b"!")
        assert main(["resume", "--batch", batch, *options(tmp_path)]) == 2
        assert db.execute("SELECT count(*) FROM pdf_files").fetchone()[0] == 1
        broken.write_bytes(changed)
        assert main(["resume", "--batch", batch, *options(tmp_path)]) == 1
        assert main(["resume", "--batch", batch, *options(tmp_path)]) == 1
        assert [
            tuple(r) for r in db.execute("SELECT file_id,file_hash FROM pdf_files ORDER BY file_id")
        ][:1] == before
        assert db.execute("SELECT count(*) FROM pdf_files").fetchone()[0] == 3
        assert db.execute("SELECT count(*) FROM file_aliases").fetchone()[0] == 1
        assert main(["batch-export", "--batch", batch, *options(tmp_path)]) == 1
    manifests = list((tmp_path / "reports").glob("Batch_*/Run_Report.json"))
    assert len(manifests) == 2
    for path in manifests:
        report = json.loads(path.read_text())
        assert report["files"] == {"DONE": 2, "PROCESSING_ERROR": 1}
        assert all((path.parent / p).is_file() for p in report["artifacts"].values())


def test_evaluate_scopes_counts_and_missing_metrics(tmp_path):
    path = tmp_path / "one.pdf"
    plan(path, 1)
    assert main(["run", "--input", str(path), "--project", "prototype", *options(tmp_path)]) == 0
    with closing(connect(tmp_path / "batch.db")) as db:
        batch = db.execute("SELECT batch_id FROM batch_jobs").fetchone()[0]
        labels = []
        with fitz.open(path) as doc:
            words = doc[0].get_text("words")
            for prefix, value, kind in (("UNIT", "001", "UNIT_ID"), ("TYPE", "A1", "UNIT_TYPE")):
                first = next(fitz.Rect(w[:4]) for w in words if w[4] == prefix)
                second = next(fitz.Rect(w[:4]) for w in words if w[4] == value)
                labels.append(
                    dict(kind=kind, value=value, bbox=list(first | second), requires_review=True)
                )
        annotation = dict(
            schema_version=1,
            dataset_id="test",
            annotator="fixture",
            split="synthetic",
            bbox_iou=0.3,
            pages=[
                dict(
                    file_hash=digest(path),
                    page_number=1,
                    complete=True,
                    floor="1",
                    building=None,
                    units=[dict(space="X", number="001", type="A1")],
                    labels=labels,
                )
            ],
        )
        ref = tmp_path / "annotations.json"
        ref.write_text(json.dumps(annotation), encoding="utf-8")
        assert (
            main(["evaluate", "--batch", batch, "--annotations", str(ref), *options(tmp_path)]) == 0
        )
        (result,) = list((tmp_path / "reports").glob("Evaluation_*.json"))
        report = json.loads(result.read_text())
        assert report["floor_accuracy"] == 1
        assert report["review_candidate_retention"] == 1
        assert report["registered_output"]["pdf_unit_numbers"]["fn"] == 1
        assert report["registered_output"]["pdf_unit_numbers"]["precision"] is None
        assert report["dwelling_count_accuracy"] is None
        template = json.loads(evaluation.template(db, batch, tmp_path).read_text())
        assert template["pages"][0]["complete"] is False and template["pages"][0]["labels"] == []
        annotation["split"] = "independent"
        annotation["development_hashes"] = [digest(path)]
        ref.write_text(json.dumps(annotation), encoding="utf-8")
        with pytest.raises(ValueError, match="重叠"):
            evaluation.run(db, batch, ref, tmp_path)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_one_to_one_and_no_empty_denominator():
    left = ("UNIT_ID", "001", [0, 0, 20, 20])
    right = ("UNIT_ID", "001", [5, 0, 25, 20])
    assert evaluation._match_regions([left, right], [left], 0.5) in ({0}, {1})
    assert evaluation._match_regions([left, left], [left, left], 0.5) == {0, 1}
    assert evaluation._metrics(0, 0, 0)["recall"] is None
