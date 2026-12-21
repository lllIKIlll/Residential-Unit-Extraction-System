"""Append-only batch snapshots with foreign keys and page-level savepoints."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

import pymupdf as fitz

from .models import Assessment, Location, TextObject


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def connect(path: Path) -> sqlite3.Connection:
    """Initialize the schema without replacing earlier snapshots."""
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))
    return db


@contextmanager
def savepoint(db: sqlite3.Connection) -> Iterator[None]:
    """Nested SQLite savepoints roll back the innermost active scope."""
    db.execute("SAVEPOINT inspection_work")
    try:
        yield
    except Exception:
        db.execute("ROLLBACK TO inspection_work")
        raise
    finally:
        db.execute("RELEASE inspection_work")


def save_page(db: sqlite3.Connection, file_id: int, page: fitz.Page,
              objects: list[TextObject], location: Location, check: Assessment) -> int:
    """Persist the original span hierarchy and both coordinate transforms."""
    box = page.rect * page.derotation_matrix
    titles = [v["text"] for v in location.evidence["lines"].values() if v["floors"] or v["multi"]
              or v.get("unnumbered_basement")]
    state = "PROCESSING_ERROR" if check.status == "PROCESSING_ERROR" else "DONE"
    page_id = db.execute("""
        INSERT INTO pdf_pages (
            file_id,page_number,page_width,page_height,rotation,coordinate_system,
            rotation_matrix,pdf_to_page_matrix,building_id,floor_id,floor_source,
            floor_raw_text,floor_confidence,floor_evidence,review_reasons,
            text_layer_status,processing_status,metrics,reasons
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            file_id, page.number + 1, box.width, box.height, page.rotation,
            "MuPDF unrotated pt, top-left, +x right, +y down",
            encode(tuple(page.rotation_matrix)), encode(tuple(page.transformation_matrix)),
            location.building, location.floor, location.source, "\n".join(dict.fromkeys(titles)) or None,
            location.confidence, encode(location.evidence), encode(location.issues),
            check.status, state, encode(check.metrics), encode(check.reasons)
        )).lastrowid
    db.executemany("""
        INSERT INTO pdf_text_objects (
            file_id,page_id,raw_text,normalized_text,x0,y0,x1,y1,font_name,font_size,
            text_direction,block_id,line_id,span_id,character_sources,visible
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, ((file_id, page_id, obj.raw, obj.normalized, *obj.bbox, obj.font, obj.size,
               encode(obj.direction), obj.block, obj.line, obj.span, encode(obj.characters),
               obj.visible) for obj in objects))
    return page_id
