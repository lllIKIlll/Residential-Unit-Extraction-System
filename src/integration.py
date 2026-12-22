"""Resumable processing and publish-on-completion exports for a project batch."""

import json
import os
import sqlite3
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from uuid import UUID, uuid4

import pymupdf as fitz

from . import review, spatial
from .candidate_store import write_json
from .database_manager import encode, now
from .file_manager import digest, discover
from .models import Settings
from .pipeline import Batch
from .report_generator import generate, write_debug
from .spatial_reports import write_geometry
from .simple_excel import companion


@contextmanager
def job_lock(db, batch):
    """The operating system releases the lock if a worker dies."""
    root = Path(db.execute("PRAGMA database_list").fetchone()[2]).parent
    with (root / f".batch-{batch}.lock").open("a+b") as stream:
        stream.seek(0, os.SEEK_END)
        if not stream.tell():
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("该批次正由其他进程执行") from exc
        yield


def inventory(source: Path) -> list[dict]:
    groups = defaultdict(list)
    missing = []
    for path in discover(source):
        try:
            groups[digest(path)].append(str(path.absolute()))
        except OSError as exc:
            missing.append(dict(paths=[str(path.absolute())], sha256=None, error=str(exc)))
    return [dict(paths=paths, sha256=key, error=None) for key, paths in groups.items()] + missing


def start(db, batch, source, project, output, settings, recognition, geometry, scoring, debug):
    if not project:
        raise ValueError("run 需要 --project")
    source, output = source.resolve(), output.resolve()
    files = inventory(source)
    if not files:
        raise ValueError("输入路径没有 PDF")
    cfg = dict(
        settings=asdict(settings),
        recognition=recognition,
        spatial=geometry,
        scoring=scoring,
        pymupdf=fitz.VersionBind,
        debug=debug,
    )
    with db:
        db.execute(
            """INSERT INTO processing_batches
            (batch_id,command,input_path,started_at,settings,processing_status)
            VALUES (?,'match',?,?,?,'RUNNING')""",
            (batch, str(source), now(), encode(cfg)),
        )
        db.execute("INSERT INTO batch_projects VALUES (?,?)", (batch, project))
        db.execute(
            "INSERT INTO batch_jobs VALUES (?,?,?,NULL)", (batch, encode(files), str(output))
        )
    return batch


def _publish(db, batch, root, cfg, *, use_checkpoint) -> Path:
    """A visible export directory contains only completed artifacts."""
    name = f"Batch_{batch}" if use_checkpoint else f"Batch_{batch}_{uuid4().hex[:8]}"
    destination = root / name
    if use_checkpoint and (destination / "Run_Report.json").is_file():
        marker = json.loads((destination / "Run_Report.json").read_text(encoding="utf-8"))
        if marker["batch_id"] != batch or not all(
            (destination / value).is_file() for value in marker["artifacts"].values()
        ):
            raise ValueError("发现不完整的发布目录，请保留备查并使用 batch-export 导出新版")
        return destination
    staging = root / f".staging-{uuid4().hex}"
    staging.mkdir(parents=True)
    report, excel = generate(db, batch, staging, True, True)
    artifacts = dict(inspection=report, analysis=excel, candidates=write_json(db, batch, staging))
    if cfg.get("spatial"):
        artifacts["geometry"] = write_geometry(db, batch, staging)
    if use_checkpoint or "scoring" in cfg:
        artifacts["review"] = review.export(db, batch, staging / "review", cfg["scoring"])
    artifacts["analysis_summary"] = companion(excel)
    if "review" in artifacts:
        artifacts["review_summary"] = companion(artifacts["review"])
    if cfg.get("debug"):
        artifacts["characters"] = write_debug(db, batch, staging)
    meta = dict(
        db.execute(
            """SELECT b.*,p.project_label FROM processing_batches b
                              LEFT JOIN batch_projects p USING(batch_id) WHERE batch_id=?""",
            (batch,),
        ).fetchone()
    )
    meta["settings"] = cfg
    summary = dict(
        db.execute(
            """SELECT processing_status,count(*) FROM pdf_files
                                  WHERE batch_id=? GROUP BY 1""",
            (batch,),
        )
    )
    (staging / "Run_Report.json").write_text(
        encode(
            dict(
                batch_id=batch,
                batch=meta,
                files=summary,
                artifacts={k: str(v.relative_to(staging)) for k, v in artifacts.items()},
            )
        )
        + "\n",
        encoding="utf-8",
    )
    staging.rename(destination)
    return destination


def execute(db: sqlite3.Connection, batch: str, logger, *, export_only=False, output=None):
    batch = UUID(batch).hex
    with job_lock(db, batch):
        job = db.execute(
            """SELECT j.*,b.settings,b.processing_status FROM batch_jobs j
                            JOIN processing_batches b USING(batch_id) WHERE batch_id=?""",
            (batch,),
        ).fetchone()
        if job is None:
            if export_only:
                legacy = db.execute(
                    "SELECT command,settings,processing_status FROM processing_batches WHERE batch_id=?",
                    (batch,),
                ).fetchone()
                if (
                    legacy
                    and legacy["command"] in ("analyze", "match")
                    and legacy["processing_status"] in ("COMPLETED", "COMPLETED_WITH_ERRORS")
                ):
                    folder = _publish(
                        db,
                        batch,
                        Path(output).resolve(),
                        json.loads(legacy["settings"]),
                        use_checkpoint=False,
                    )
                    return folder, int(legacy["processing_status"] == "COMPLETED_WITH_ERRORS")
            raise ValueError("需要已完成的 analyze、match 批次或通过 run 创建的批次")
        root = Path(output or job["output_path"]).resolve()
        cfg = json.loads(job["settings"])
        terminal = ("COMPLETED", "COMPLETED_WITH_ERRORS")
        if export_only and job["processing_status"] not in terminal:
            raise ValueError("批次尚未完成，请使用 resume")
        if job["processing_status"] not in terminal:
            if cfg["pymupdf"] != fitz.VersionBind:
                raise ValueError("PyMuPDF 版本与批次快照不符")
            worker = Batch(db, batch, Settings(**cfg["settings"]), logger, cfg["recognition"])
            worker.candidate_scoring = cfg["scoring"]
            worker.geometry = cfg["spatial"]
            worker.analyze = worker.match = True
            files = json.loads(job["manifest"])
            recorded = {
                r["file_path"]
                for r in db.execute("SELECT file_path FROM pdf_files WHERE batch_id=?", (batch,))
            }
            for file in files:
                paths = [Path(x) for x in file["paths"]]
                # Validate every alias as well as the primary before using the snapshot.
                if file["sha256"] and any(
                    not p.is_file() or digest(p) != file["sha256"] for p in paths
                ):
                    raise ValueError(f"PDF 内容与运行清单不符，恢复原件或新建批次 {paths[0]}")
            for file in files:
                paths = [Path(x) for x in file["paths"]]
                if str(paths[0]) not in recorded:
                    worker.process_file(paths, file["sha256"], file["error"])
            with db:
                spatial.flag_repeated_sheets(db, batch)
                failed = db.execute(
                    """SELECT count(*) FROM pdf_files WHERE batch_id=?
                                       AND processing_status!='DONE'""",
                    (batch,),
                ).fetchone()[0]
                status = "COMPLETED_WITH_ERRORS" if failed else "COMPLETED"
                db.execute(
                    "UPDATE processing_batches SET processing_status=?,finished_at=? WHERE batch_id=?",
                    (status, now(), batch),
                )
        destination = _publish(db, batch, root, cfg, use_checkpoint=not export_only)
        if not export_only:
            with db:
                db.execute(
                    "UPDATE batch_jobs SET exported_path=? WHERE batch_id=?",
                    (str(destination), batch),
                )
        return destination, int(
            db.execute(
                "SELECT processing_status FROM processing_batches WHERE batch_id=?", (batch,)
            ).fetchone()[0]
            == "COMPLETED_WITH_ERRORS"
        )


def status(db: sqlite3.Connection, batch: str | None, project: str | None) -> dict:
    """Return committed file checkpoints and the state of the published export."""
    if batch:
        batch = UUID(batch).hex
    rows = db.execute(
        """
        SELECT b.batch_id,b.command,b.processing_status,b.started_at,b.finished_at,
               p.project_label,j.manifest,j.exported_path,j.output_path
        FROM processing_batches b LEFT JOIN batch_projects p USING(batch_id)
        LEFT JOIN batch_jobs j USING(batch_id)
        WHERE (? IS NULL OR b.batch_id=?) AND (? IS NULL OR p.project_label=?)
        ORDER BY b.started_at DESC,b.batch_id DESC
    """,
        (batch, batch, project, project),
    ).fetchall()
    if batch and not rows:
        raise ValueError("找不到指定批次")
    results = []
    for row in rows:
        result = dict(row)
        manifest = result.pop("manifest")
        counts = dict(
            db.execute(
                """SELECT processing_status,count(*) FROM pdf_files
                                    WHERE batch_id=? GROUP BY 1""",
                (row["batch_id"],),
            )
        )
        result["file_status_counts"] = counts
        result["committed_files"] = sum(counts.values())
        result["planned_files"] = len(json.loads(manifest)) if manifest is not None else None
        checkpoint = row["exported_path"]
        report = Path(checkpoint) / "Run_Report.json" if checkpoint else None
        result["export_index"] = str(report) if report and report.is_file() else None
        results.append(result)
    return {"batches": results}
