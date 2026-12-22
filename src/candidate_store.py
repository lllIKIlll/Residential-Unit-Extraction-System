"""Persist source intervals and export a review queue, never an accepted unit list."""

import json
import sqlite3
from pathlib import Path
from typing import Iterator

from . import confidence
from .candidate_detector import Candidate
from .database_manager import encode


def save(db: sqlite3.Connection, page_id: int, candidates: list[Candidate]) -> list[int]:
    """Write the first text ID plus every ordered component for joined labels."""
    candidate_ids = []
    for c in candidates:
        tags = c.categories
        cid = db.execute(
            """
            INSERT INTO text_candidates (
                text_id,page_id,candidate_type,candidate_value,candidate_categories,
                is_unit_candidate,is_type_candidate,is_dimension_risk,is_axis_risk,
                is_legend_risk,is_door_window_risk,confidence_level,positive_evidence,
                negative_evidence,decision_status,exclusion_reason,review_notes,
                normalized_label,source_bbox,sources,details
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
            (
                c.ids[0],
                page_id,
                c.kind,
                c.value,
                encode(sorted(tags)),
                "UNIT_ID" in tags,
                "UNIT_TYPE" in tags,
                "DIMENSION" in tags,
                "AXIS" in tags,
                "LEGEND" in tags,
                "DOOR_WINDOW" in tags,
                None,
                encode(c.positive),
                encode(c.negative),
                c.status,
                c.exclusion,
                c.note,
                c.label,
                encode(c.box),
                encode(c.sources()),
                encode(c.hints),
            ),
        ).lastrowid
        db.executemany(
            "INSERT INTO candidate_sources VALUES (?,?,?,?,?)",
            ((cid, i, p.text_id, p.start, p.end) for i, p in enumerate(c.parts)),
        )

        candidate_ids.append(cid)
    return candidate_ids


def records(db: sqlite3.Connection, batch: str, status: str | None = None) -> Iterator[dict]:
    query = """
        SELECT b.project_label,f.file_name,f.file_hash,p.page_number,p.floor_id,p.building_id,
               json_extract(p.floor_evidence,'$.coverage') AS floor_coverage,p.text_layer_status,l.assignment,s.boundary_status,t.font_name,t.font_size,t.text_direction,c.*
        FROM pdf_files f LEFT JOIN batch_projects b USING(batch_id)
        JOIN pdf_pages p USING(file_id) JOIN text_candidates c USING(page_id)
        JOIN pdf_text_objects t ON t.text_id=c.text_id
        LEFT JOIN spatial_labels l USING(candidate_id,page_id)
        LEFT JOIN spatial_regions s ON s.page_id=p.page_id AND s.region_key=l.region_key
        WHERE f.batch_id=?
    """
    if status:
        query += " AND c.decision_status=?"
    query += " ORDER BY f.file_id,p.page_number,c.candidate_id"
    snapshot = db.execute("SELECT settings FROM processing_batches WHERE batch_id=?", (batch,)).fetchone()
    settings = json.loads(snapshot[0]) if snapshot else {}
    rules = settings.get("candidate_scoring") or settings.get("scoring") or confidence.load(confidence.DEFAULT)
    for row in db.execute(query, (batch, status) if status else (batch,)):
        data = dict(row)
        scores = confidence.role_scores(row, rules)
        data["role_scores"] = scores
        best = confidence.best_score(scores)
        data["confidence_level"] = best.get("grade")
        data["confidence_score"] = best.get("score")
        for k in (
            "text_direction",
            "candidate_categories",
            "source_bbox",
            "sources",
            "positive_evidence",
            "negative_evidence",
            "details",
        ):
            data[k] = json.loads(data[k])
        data["review_group"] = focus(data)
        yield data


def write_json(db: sqlite3.Connection, batch: str, output: Path) -> Path:
    path = output / "json" / f"Candidates_{batch}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as stream:
        for item in records(db, batch):
            stream.write(encode(item) + "\n")
    return path


def focus(r: dict) -> str:
    """Group the queue for review, without ranking a hypothesis as accepted."""
    if r["decision_status"] != "REVIEW":
        return r["decision_status"]
    tags = r["candidate_categories"]
    hints = r["details"]
    if "LEGEND" in tags or "OTHER" in tags:
        return "语义冲突"
    if r["candidate_type"] in ("UNIT_ID", "UNIT_TYPE"):
        return "显式前缀"
    noise = {"DIMENSION": "尺寸", "AXIS": "轴号", "DOOR_WINDOW": "门窗", "TITLE": "详图标题",
             "STAIR": "楼梯", "CORRIDOR": "走廊", "AREA": "面积", "ELEVATION": "标高", "SCALE": "比例尺"}
    qualified = hints.get("qualified_noise")
    if qualified in noise:
        return "疑似干扰·" + noise[qualified]
    if hints.get("neighbors"):
        return "前缀邻接"
    if hints.get("residential_context"):
        return "描述邻接"
    if hints.get("dimension", {}).get("shared_ends"):
        return "尺寸链待核"
    risks = [label for tag, label in noise.items() if tag in tags]
    if risks:
        return "疑似干扰·" + "/".join(risks)
    return "其他待核"


HEADERS = (
    "候选ID 文件名 页码 楼层 楼栋 原始文字片段 规范标注 待核值 前缀类别 可能类别 复核分组 "
    "状态 候选最高等级 支持证据 冲突证据 复核说明 排除原因 来源文字ID 来源坐标pt 字体 字号 "
    "文字方向 证据明细 文本层状态 项目标识 住宅号证据分 房型证据分 分角色评分明细 图示楼层"
)


def type_label(row) -> str:
    """Keep a printed TYPE prefix in residential outputs."""
    label = row["normalized_label"]
    return label if label.upper().startswith(("TYPE ", "UNIT TYPE ", "APT TYPE ")) else row["candidate_value"]


def sheet_rows(db: sqlite3.Connection, batch: str, status: str) -> Iterator[tuple]:
    for r in records(db, batch, status):
        yield (
            r["candidate_id"],
            r["file_name"],
            r["page_number"],
            r["floor_id"],
            r["building_id"],
            " | ".join(p["raw"] for p in r["sources"]),
            r["normalized_label"],
            r["candidate_value"],
            r["candidate_type"],
            " / ".join(r["candidate_categories"]),
            r["review_group"],
            status,
            r["confidence_level"],
            "；".join(r["positive_evidence"]),
            "；".join(r["negative_evidence"]),
            r["review_notes"],
            r["exclusion_reason"],
            encode([p["text_id"] for p in r["sources"]]),
            encode(r["source_bbox"]),
            r["font_name"],
            r["font_size"],
            encode(r["text_direction"]),
            encode(r["details"]),
            r["text_layer_status"],
            r["project_label"],
            *(r["role_scores"].get(role, {}).get("score") for role in ("UNIT_ID", "UNIT_TYPE")),
            encode(r["role_scores"]),
            r["floor_coverage"],
        )


DIM_HEADERS = (
    "候选ID 文件名 页码 规范标注 状态 线长pt 线距pt 方向差度 粗线距离pt "
    "端点特征数 共线文字ID 平行文字ID 共享端点文字ID 单位 反算值 相对误差 "
    "校准情况 样式风险 端点证据 来源坐标pt"
)


def dimensions(db: sqlite3.Connection, batch: str) -> Iterator[tuple]:
    """Expose measured values separately from the candidate review queue."""
    for r in records(db, batch):
        d = r["details"].get("dimension", {})
        if r["is_dimension_risk"] or d.get("line"):
            yield (
                r["candidate_id"],
                r["file_name"],
                r["page_number"],
                r["normalized_label"],
                r["decision_status"],
                d.get("length_pt"),
                d.get("distance_pt"),
                d.get("angle_error_deg"),
                d.get("wall_distance_pt"),
                d.get("marks"),
                encode(d.get("aligned_text_ids", [])),
                encode(d.get("parallel_text_ids", [])),
                encode(d.get("shared_ends", [])),
                d.get("unit"),
                d.get("expected"),
                d.get("relative_error"),
                d.get("calibration"),
                d.get("dimension_style"),
                encode(d.get("ends", [])),
                encode(r["source_bbox"]),
            )
