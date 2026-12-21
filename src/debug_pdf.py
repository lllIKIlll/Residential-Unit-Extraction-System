"""Annotate diagnostic copies using PDF-native coordinates and stored evidence."""

import json
from pathlib import Path
from uuid import uuid4

import pymupdf as fitz
from shapely import from_wkt

from .file_manager import digest

COLORS = {
    "number": (0.1, 0.65, 0.25),
    "type": (0.1, 0.37, 0.86),
    "review": (0.86, 0.62, 0.03),
    "exclusion": (0.82, 0.12, 0.16),
    "temp": (0.60, 0.22, 0.77),
    "space": (0.18, 0.54, 0.55),
}


def _box(page, bbox, kind, comment):
    ann = page.add_rect_annot(fitz.Rect(*bbox))
    ann.set_colors(stroke=COLORS[kind])
    ann.set_border(width=0.55)
    ann.set_info(title="PDF inspection", content=comment)
    ann.update(opacity=0.75)


def export(db, batch: str, output: Path) -> list[Path]:
    files = db.execute(
        """SELECT * FROM pdf_files WHERE batch_id=?
                          AND processing_status IN ('DONE','PARTIAL_ERROR') ORDER BY file_id""",
        (batch,),
    ).fetchall()
    if not files:
        raise ValueError("指定批次没有可绘制的 PDF")
    for file in files:
        path = Path(file["file_path"])
        if not path.is_file() or digest(path) != file["file_hash"]:
            raise ValueError(f"缺少原 PDF 或文件哈希已经变化 {path}")
    package = db.execute(
        "SELECT package_id FROM review_packages WHERE batch_id=? ORDER BY rowid DESC LIMIT 1",
        (batch,),
    ).fetchone()
    scores = {}
    if package:
        scores = {
            r["subject_id"]: r["grade"]
            for r in db.execute(
                "SELECT subject_id,grade FROM review_scores WHERE package_id=? AND kind='UNIT_ID'",
                (package[0],),
            )
        }
    doc_dest = output / "debug" / f"PDF_{batch}_{uuid4().hex[:8]}"
    doc_dest.mkdir(parents=True)
    paths = []
    for file in files:
        path = Path(file["file_path"])
        with fitz.open(path) as doc:
            for row in db.execute("SELECT * FROM pdf_pages WHERE file_id=?", (file["file_id"],)):
                page = doc[row["page_number"] - 1]
                for c in db.execute(
                    """SELECT candidate_id,candidate_type,decision_status,
                                    source_bbox,normalized_label FROM text_candidates WHERE page_id=?
                                    AND decision_status IN ('REVIEW','EXCLUDED')""",
                    (row["page_id"],),
                ):
                    bbox = json.loads(c["source_bbox"])
                    if fitz.Rect(*bbox).is_empty:
                        continue
                    kind = (
                        "exclusion"
                        if c["decision_status"] == "EXCLUDED"
                        else "number"
                        if scores.get(str(c["candidate_id"])) == "HIGH"
                        else "type"
                        if c["candidate_type"] == "UNIT_TYPE"
                        else "review"
                    )
                    _box(
                        page, bbox, kind, f"Candidate {c['candidate_id']} | {c['normalized_label']}"
                    )
                for r in db.execute(
                    """SELECT region_key,polygon FROM spatial_regions
                                       WHERE page_id=? ORDER BY region_key""",
                    (row["page_id"],),
                ):
                    coords = list(from_wkt(r["polygon"]).exterior.coords)
                    ann = page.add_polyline_annot(coords)
                    ann.set_info(title="Region", content=r["region_key"])
                    ann.set_border(width=0.7, dashes=[3])
                    ann.set_colors(stroke=COLORS["space"])
                    ann.update()
                for evidence, temp in db.execute(
                    """
                    SELECT e.evidence,e.temp_id FROM dwelling_events e
                    JOIN dwelling_faces d USING(dwelling_id)
                    WHERE d.source_hash=? AND d.page_number=? AND e.batch_id=? AND e.temp_id IS NOT NULL
                    AND e.revision=(SELECT max(prev.revision) FROM dwelling_events prev
                                    WHERE prev.dwelling_id=e.dwelling_id)
                    GROUP BY e.dwelling_id
                """,
                    (file["file_hash"], row["page_number"], batch),
                ):
                    for key in json.loads(evidence).get("regions", []):
                        poly = db.execute(
                            "SELECT polygon FROM spatial_regions WHERE page_id=? AND region_key=?",
                            (row["page_id"], key),
                        ).fetchone()
                        if poly:
                            _box(page, from_wkt(poly[0]).bounds, "temp", temp)
            dest = doc_dest / f"{file['file_id']}_{path.stem}_annotated.pdf"
            doc.save(dest, garbage=3, deflate=True)
            paths.append(dest)
    return paths
