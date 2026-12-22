"""Derive both reports from the committed records of exactly one batch."""

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

from . import candidate_store, excel_exporter, floor_index, floor_review
from .database_manager import encode

FILES = """
SELECT f.file_id, f.file_name, f.file_path, f.file_hash, f.file_size, f.page_count,
       count(CASE WHEN p.text_layer_status='VECTOR_TEXT_USABLE' THEN 1 END) AS usable,
       count(CASE WHEN p.text_layer_status='TEXT_LAYER_UNAVAILABLE' THEN 1 END) AS unavailable,
       count(CASE WHEN p.text_layer_status='TEXT_LAYER_CORRUPTED' THEN 1 END) AS corrupted,
       count(CASE WHEN p.text_layer_status='NEEDS_REVIEW' THEN 1 END) AS needs_review,
       count(CASE WHEN p.text_layer_status='PROCESSING_ERROR' THEN 1 END) AS failed,
       f.text_layer_status,f.processing_status,f.error_message,f.elapsed_seconds,f.processed_at,b.project_label
FROM pdf_files f LEFT JOIN batch_projects b USING(batch_id) LEFT JOIN pdf_pages p USING(file_id)
WHERE f.batch_id=? GROUP BY f.file_id ORDER BY f.file_id
"""
PAGES = """
SELECT f.file_id,f.file_name,p.page_id,p.page_number,p.page_width,p.page_height,p.rotation,
       p.building_id,p.floor_id,p.floor_source,p.floor_raw_text,p.floor_confidence,
       p.review_reasons,p.floor_evidence,p.text_layer_status,p.reasons,p.metrics,
       p.coordinate_system,p.rotation_matrix,p.pdf_to_page_matrix,b.project_label,
       json_extract(p.floor_evidence,'$.coverage') AS floor_coverage
FROM pdf_files f LEFT JOIN batch_projects b USING(batch_id) JOIN pdf_pages p USING(file_id)
WHERE f.batch_id=? ORDER BY f.file_id,p.page_number
"""
OBJECTS = """
SELECT f.file_id,f.file_name,p.page_number,p.page_id,t.text_id,t.block_id,t.line_id,t.span_id,
       t.raw_text,t.normalized_text,t.font_name,t.font_size,t.text_direction,
       t.x0,t.y0,t.x1,t.y1,t.visible,p.rotation,b.project_label
FROM pdf_files f LEFT JOIN batch_projects b USING(batch_id) JOIN pdf_pages p USING(file_id) JOIN pdf_text_objects t USING(page_id)
WHERE f.batch_id=? ORDER BY f.file_id,p.page_number,t.block_id,t.line_id,t.span_id
"""


def generate(
    db: sqlite3.Connection, batch_id: str, output: Path, raw: bool, candidates: bool = False
) -> tuple[Path, Path]:
    """Stream the page section and include all duplicate paths in the JSON."""
    report = output / "reports" / f"Inspection_{batch_id}.json"
    command = db.execute(
        "SELECT command FROM processing_batches WHERE batch_id=?", (batch_id,)
    ).fetchone()[0]
    prefix = {
        "analyze": "Analysis",
        "geometry": "Geometry",
        "match": "Match",
        "candidates": "Candidates",
        "extract": "Raw_Text",
        "inspect": "Inspection",
    }[command]
    excel = output / "excel" / f"{prefix}_{batch_id}.xlsx"
    for path in (report, excel):
        path.parent.mkdir(parents=True, exist_ok=True)
    files = []
    for row in db.execute(FILES, (batch_id,)):
        aliases = [
            r[0]
            for r in db.execute(
                "SELECT file_path FROM file_aliases WHERE file_id=? ORDER BY file_path", (row[0],)
            )
        ]
        files.append(dict(row, duplicate_count=len(aliases), duplicate_paths=aliases))
    with report.open("x", encoding="utf-8") as stream:
        stream.write(
            encode(dict(batch_id=batch_id, command=command, files=files))[:-1] + ',"pages":[\n'
        )
        for i, row in enumerate(db.execute(PAGES, (batch_id,))):
            page = dict(row)
            for k in (
                "review_reasons",
                "floor_evidence",
                "reasons",
                "metrics",
                "rotation_matrix",
                "pdf_to_page_matrix",
            ):
                if page[k] is not None:
                    page[k] = json.loads(page[k])
            if candidates:
                page["decisions"] = dict(
                    db.execute(
                        """
                    SELECT decision_status, count(*) FROM text_candidates
                    WHERE page_id=? GROUP BY decision_status""",
                        (page["page_id"],),
                    )
                )
                scale = db.execute(
                    "SELECT scale_source FROM pdf_pages WHERE page_id=?", (page["page_id"],)
                ).fetchone()[0]
                page["calibration"] = json.loads(scale) if scale else None
            stream.write(("," if i else "") + encode(page) + "\n")
        stream.write("]}\n")
    records = (
        tuple({**f, "duplicate_paths": "\n".join(f["duplicate_paths"])}.values()) for f in files
    )
    extra = []
    if candidates:
        extra.append(("Floor_Index", floor_index.HEADERS, floor_index.rows(db, batch_id)))
        range_rows, revisions = floor_review.load(db, batch_id)
        extra.extend((
            ("Typical_Floor_Review", floor_review.RANGE_HEADERS, range_rows),
            ("Revision_Review", floor_review.REVISION_HEADERS, revisions),
        ))
        stages = [("REVIEW", "Candidate_Review"), ("CONTEXT", "Context")]
        if command in ("analyze", "geometry", "match"):
            stages.append(("EXCLUDED", "Exclusion_Log"))
            extra.append(
                (
                    "Scale_Check",
                    "文件名 页码 已核比例分母 比例分母集合 单位集合 校准段数 禁用原因 比例与单位证据",
                    scale_rows(db, batch_id),
                )
            )
            extra.append(
                (
                    "Dimension_Risk",
                    candidate_store.DIM_HEADERS,
                    candidate_store.dimensions(db, batch_id),
                )
            )
        for status, name in stages:
            extra.append(
                (name, candidate_store.HEADERS, candidate_store.sheet_rows(db, batch_id, status))
            )
    if command in ("analyze", "geometry", "match"):
        from .spatial_reports import sheets

        extra.extend(sheets(db, batch_id, command in ("analyze", "match")))
    excel_exporter.export(
        excel,
        records,
        db.execute(PAGES, (batch_id,)),
        db.execute(OBJECTS, (batch_id,)) if raw else None,
        extra,
    )
    if candidates:
        from .simple_excel import export as export_simple

        export_simple(db, batch_id, excel)
    return report, excel


def write_debug(db: sqlite3.Connection, batch_id: str, output: Path) -> Path:
    """Save complete character-level provenance alongside page and file reports."""
    path = output / "debug" / f"Characters_{batch_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = db.execute(
        """
        SELECT f.file_hash,p.page_number,b.project_label,t.* FROM pdf_files f
        LEFT JOIN batch_projects b USING(batch_id)
        JOIN pdf_pages p USING(file_id) JOIN pdf_text_objects t USING(page_id)
        WHERE f.batch_id=? ORDER BY f.file_id,p.page_number,t.text_id
    """,
        (batch_id,),
    )
    with path.open("x", encoding="utf-8") as stream:
        for row in rows:
            item = dict(row)
            for field in ("character_sources", "text_direction"):
                item[field] = json.loads(item[field])
            stream.write(encode(item) + "\n")
    return path


def scale_rows(db: sqlite3.Connection, batch: str) -> Iterator[tuple]:
    """Show missing or conflicting calibration without supplying defaults."""
    rows = db.execute(
        """SELECT f.file_name,p.page_number,p.scale,p.scale_source
                         FROM pdf_pages p JOIN pdf_files f USING(file_id)
                         WHERE f.batch_id=? ORDER BY f.file_id,p.page_number""",
        (batch,),
    )
    for name, number, denominator, details in rows:
        data = json.loads(details) if details else {"reason": "无可分析文字或页面错误"}
        yield (
            name,
            number,
            denominator,
            encode(data.get("ratios", [])),
            encode(data.get("units", [])),
            data.get("consistent_intervals"),
            data.get("reason"),
            encode(data.get("evidence", {})),
        )
