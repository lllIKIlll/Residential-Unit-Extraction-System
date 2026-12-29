"""Spatial review sheets and detailed geometry export."""

import json
from pathlib import Path

from .database_manager import encode


def sheets(db, batch, match):
    pages = """FROM spatial_pages s JOIN pdf_pages p USING(page_id)
               JOIN pdf_files f USING(file_id)"""
    yield (
        "Geometry_Pages",
        "文件 页码 楼层 几何证据",
        db.execute(
            f"SELECT file_name,page_number,floor_id,s.evidence {pages} WHERE f.batch_id=?", (batch,)
        ),
    )
    yield (
        "Space_Candidates",
        "页面ID 区域ID 边界 状态 多边形 墙线证据",
        db.execute(
            f"""SELECT s.page_id,r.region_key,r.boundary_status,'PROVISIONAL',r.polygon,r.evidence
            {pages} JOIN spatial_regions r USING(page_id) WHERE f.batch_id=?""",
            (batch,),
        ),
    )
    yield (
        "Spatial_Labels",
        "页面ID 候选ID 区域ID 归属",
        db.execute(
            f"""SELECT s.page_id,l.candidate_id,l.region_key,l.assignment
            {pages} JOIN spatial_labels l USING(page_id) WHERE f.batch_id=?""",
            (batch,),
        ),
    )
    if match:
        yield (
            "Pair_Review",
            "页面ID 住宅号候选ID 房型候选ID 状态 证据 文件 页码 住宅号 房型 检测楼层",
            db.execute(
                f"""SELECT s.page_id,m.number_id,m.type_id,m.decision,m.evidence,
                          f.file_name,p.page_number,n.candidate_value,t.normalized_label,
                          CASE WHEN p.floor_confidence IS NOT NULL THEN p.floor_id END
                {pages} JOIN spatial_pairs m USING(page_id)
                JOIN text_candidates n ON n.candidate_id=m.number_id
                JOIN text_candidates t ON t.candidate_id=m.type_id WHERE f.batch_id=?""",
                (batch,),
            ),
        )


def write_geometry(db, batch: str, output: Path) -> Path:
    dest = output / "json" / f"Geometry_{batch}.jsonl"
    dest.parent.mkdir(parents=True, exist_ok=True)
    pages = db.execute(
        """SELECT s.*,f.file_hash,p.page_number,p.floor_id FROM spatial_pages s
                       JOIN pdf_pages p USING(page_id) JOIN pdf_files f USING(file_id)
                       WHERE f.batch_id=? ORDER BY page_id""",
        (batch,),
    )
    with dest.open("x", encoding="utf-8") as stream:
        for row in pages:
            page = dict(row)
            page["evidence"] = json.loads(page["evidence"])
            for key, table in (
                ("regions", "spatial_regions"),
                ("labels", "spatial_labels"),
                ("pairs", "spatial_pairs"),
            ):
                page[key] = [
                    dict(r)
                    for r in db.execute(
                        f"SELECT * FROM {table} WHERE page_id=?", (page["page_id"],)
                    )
                ]
            stream.write(encode(page) + "\n")
    return dest
