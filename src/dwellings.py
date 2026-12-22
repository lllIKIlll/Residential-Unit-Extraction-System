"""Apply explicit, versioned dwelling confirmations to an append-only register."""

import json
import re
import sqlite3
from contextlib import nullcontext
from pathlib import Path

from shapely import from_wkt

from .candidate_store import type_label
from .database_manager import encode, now
from .spatial import uid

LATEST = """SELECT r.*,e.* FROM dwelling_registry r JOIN dwelling_events e USING(dwelling_id)
            WHERE r.project=? AND e.revision=(SELECT max(h.revision) FROM dwelling_events h
                                             WHERE h.dwelling_id=r.dwelling_id)"""


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"缺少 {field}")
    return value.strip()


def _candidate(db, key, page, role, regions):
    row = db.execute(
        """
        SELECT c.candidate_value,c.normalized_label,c.candidate_categories,c.decision_status,l.region_key
        FROM text_candidates c LEFT JOIN spatial_labels l USING(candidate_id)
        WHERE c.candidate_id=? AND c.page_id=?
    """,
        (key, page),
    ).fetchone()
    human = db.execute(
        """
        SELECT e.action,e.decision FROM review_events e JOIN review_packages rp USING(package_id)
        JOIN pdf_pages p ON p.page_id=? JOIN pdf_files f USING(file_id)
        WHERE rp.batch_id=f.batch_id AND e.kind='candidate' AND e.subject_id=?
        ORDER BY e.event_id DESC LIMIT 1
    """,
        (page, key),
    ).fetchone()
    if human:
        accepted = (
            human["action"] == "CONFIRM" and json.loads(human["decision"]).get("role") == role
        )
    else:
        accepted = bool(
            row
            and row["decision_status"] == "REVIEW"
            and role in json.loads(row["candidate_categories"])
        )
    if not row or not accepted:
        raise ValueError(f"候选 {key} 与标注角色、页面或处置状态不符")
    if row["region_key"] and row["region_key"] not in regions:
        raise ValueError(f"候选 {key} 位于另一区域")
    return type_label(row) if role == "UNIT_TYPE" else row["candidate_value"]


def _number(db, project, building, floor, dwelling, rules):
    result = db.execute(
        "SELECT temp_id FROM dwelling_temporaries WHERE dwelling_id=?", (dwelling,)
    ).fetchone()
    if result:
        return result[0]
    code = floor if floor.isdecimal() else rules["special_floor_codes"].get(floor)
    if not code:
        raise ValueError(f"楼层 {floor} 缺少 TEMP 显示代码配置")
    width = rules["sequence_width_by_floor"].get(floor, 2)
    sequence = (
        1
        + db.execute(
            """
        SELECT coalesce(max(sequence),0) FROM dwelling_temporaries
        WHERE project=? AND building=? AND floor=?
    """,
            (project, building, floor),
        ).fetchone()[0]
    )
    if sequence >= 10**width:
        raise ValueError(f"楼层 {floor} 流水号用尽")
    suffix = f"{code}{sequence:0{width}d}"
    label = f"TEMP{building}-{suffix}" if rules["namespace_building"] else f"TEMP{suffix}"
    if db.execute(
        "SELECT 1 FROM dwelling_temporaries WHERE project=? AND temp_id=?", (project, label)
    ).fetchone():
        raise ValueError(f"TEMP 显示编号冲突 {label}，请核对楼栋和编号配置")
    db.execute(
        "INSERT INTO dwelling_temporaries VALUES (?,?,?,?,?,?)",
        (dwelling, project, building, floor, sequence, label),
    )
    return label


def _confirm(db, batch, project, dwelling, floor, building, item, rules):
    if item.get("occupancy_verified") is not True or item.get("overlap_checked") is not True:
        raise ValueError("须核实住宅用途、房间归组及跨图纸重叠")
    page = item.get("page_id")
    meta = db.execute(
        """SELECT p.*,f.file_hash FROM pdf_pages p JOIN pdf_files f USING(file_id)
                         JOIN spatial_pages s USING(page_id)
                         WHERE p.page_id=? AND f.batch_id=? AND f.processing_status='DONE'""",
        (page, batch),
    ).fetchone()
    if not meta or meta["text_layer_status"] != "VECTOR_TEXT_USABLE":
        raise ValueError("复核页面须来自所选批次且原生文本可用")
    correction = db.execute(
        """
        SELECT e.action,e.decision FROM review_events e JOIN review_packages rp USING(package_id)
        WHERE rp.batch_id=? AND e.kind='page' AND e.subject_id=?
        ORDER BY e.event_id DESC LIMIT 1
    """,
        (batch, page),
    ).fetchone()
    if correction and correction["action"] == "EXCLUDE":
        raise ValueError("该页已人工排除")
    approved = (
        json.loads(correction["decision"])
        if correction and correction["action"] == "MODIFY"
        else {}
    )
    if approved.get("building", meta["building_id"]) not in (None, building) or approved.get(
        "floor", meta["floor_id"]
    ) not in (None, floor):
        raise ValueError("楼栋或楼层与图纸冲突")
    reasons = json.loads(meta["review_reasons"] or "[]")
    if any("范围" in reason or "典型" in reason for reason in reasons):
        raise ValueError("典型层或范围图需提供具体楼层的原始证据")
    keys = item.get("regions")
    if (
        not isinstance(keys, list)
        or not keys
        or not all(isinstance(k, str) for k in keys)
        or len(set(keys)) != len(keys)
    ):
        raise ValueError("须指定一个或多个不同的区域 ID")
    faces = db.execute("SELECT region_key,polygon FROM spatial_regions WHERE page_id=?", (page,))
    polygons = {row["region_key"]: row["polygon"] for row in faces}
    if not set(keys) <= polygons.keys():
        raise ValueError("确认的区域不属于选定页面")
    number_key, type_key = item.get("number_candidate"), item.get("type_candidate")
    if number_key is not None and number_key == type_key:
        raise ValueError("同一条候选不可同时作为住宅号和房型")
    number = _candidate(db, number_key, page, "UNIT_ID", keys) if number_key is not None else None
    family = _candidate(db, type_key, page, "UNIT_TYPE", keys) if type_key is not None else None
    if item.get("manual_number") is not None:
        if number_key is not None:
            raise ValueError("编号只能选择原文候选或人工录入")
        number = _text(item["manual_number"], "manual_number")
    if item.get("manual_type") is not None:
        if type_key is not None:
            raise ValueError("房型只能选择原文候选或人工录入")
        family = _text(item["manual_type"], "manual_type")
    if number is None and item.get("number_absent") is not True:
        raise ValueError("住宅号未解决，须继续复核")
    if number is None:
        dismissed = item.get("dismissed_number_candidates", {})
        if not isinstance(dismissed, dict):
            raise ValueError("dismissed_number_candidates 须为候选 ID 到理由的映射")
        for label in db.execute(
            """
            SELECT c.candidate_id,c.candidate_type,c.details,l.region_key
            FROM spatial_labels l JOIN text_candidates c USING(candidate_id)
            WHERE l.page_id=? AND c.is_unit_candidate=1
        """,
            (page,),
        ):
            hints = json.loads(label["details"])
            plausible = (
                label["candidate_type"] == "UNIT_ID"
                or hints.get("neighbors")
                or hints.get("residential_context")
            )
            if label["region_key"] in keys and plausible:
                _text(dismissed.get(str(label["candidate_id"])), "区域内住宅号候选的排除理由")
        for candidate, reason in dismissed.items():
            _text(reason, "住宅号候选排除理由")
            if not candidate.isdecimal():
                raise ValueError("排除的住宅号候选 ID 无效")
            _candidate(db, int(candidate), page, "UNIT_ID", keys)
    if number and item.get("number_absent") is True:
        raise ValueError("住宅号存在与缺失标记冲突")
    if family is None and (not number or item.get("type_absent") is not True):
        raise ValueError("需确认房型，或确认有真实号但房型缺失")
    if family and item.get("type_absent") is True:
        raise ValueError("房型存在与缺失标记冲突")
    for row in db.execute(LATEST, (project,)):
        if row["status"] == "RETIRED" or row["dwelling_id"] == dwelling:
            continue
        if (
            number
            and row["unit_id"]
            and (row["building"], row["floor"], row["unit_id"].casefold())
            == (building, floor, number.casefold())
        ):
            raise ValueError("相同楼栋楼层的住宅号已确认")
    for (existing,) in db.execute(
        """
        SELECT region_key FROM dwelling_faces WHERE project=? AND source_hash=? AND page_number=?
    """,
        (project, meta["file_hash"], meta["page_number"]),
    ):
        if existing in polygons and any(
            from_wkt(polygons[existing]).intersection(from_wkt(polygons[key])).area > 0
            for key in keys
        ):
            raise ValueError("该来源区域与已确认住宅重叠")
    db.executemany(
        "INSERT INTO dwelling_faces VALUES (?,?,?,?,?)",
        ((project, meta["file_hash"], meta["page_number"], key, dwelling) for key in keys),
    )
    status = "MATCHED" if number and family else "TYPE_NOT_FOUND" if number else "TEMP"
    if item.get("manual_number"):
        status = "MANUAL_UNVERIFIED"
    temp = None if number else _number(db, project, building, floor, dwelling, rules)
    return status, number, family, temp


def apply(db: sqlite3.Connection, batch: str, path: Path, rules: dict) -> str:
    return apply_decisions(db, batch, json.loads(path.read_text(encoding="utf-8-sig")), rules)


def apply_decisions(db, batch, data, rules, *, in_transaction=False):
    """One transaction per decision document, with replay and revision checks."""
    decision_id = _text(data.get("decision_id"), "decision_id")
    reviewer = _text(data.get("reviewer"), "reviewer")
    items = data.get("decisions")
    if not isinstance(items, list) or not items:
        raise ValueError("缺少复核决定")
    payload = encode({"batch_id": batch, "decisions": data})
    with nullcontext() if in_transaction else db:
        if not in_transaction:
            db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            """SELECT project_label FROM processing_batches JOIN batch_projects USING(batch_id)
                           WHERE batch_id=? AND command='match' AND processing_status IN ('COMPLETED','COMPLETED_WITH_ERRORS')""",
            (batch,),
        ).fetchone()
        if not row:
            raise ValueError("须指定成功完成且带项目标识的 match 批次")
        project = row[0]
        old = db.execute(
            "SELECT payload FROM dwelling_imports WHERE project=? AND decision_id=?",
            (project, decision_id),
        ).fetchone()
        if old:
            if json.loads(old[0]) != json.loads(payload):
                raise ValueError("decision_id 已用于不同的内容")
            return project
        applied = set()
        for item in items:
            building = _text(item.get("building"), "building").upper()
            floor = _text(item.get("floor"), "floor").upper()
            if re.fullmatch(r"[0-9]+", floor):
                floor = str(int(floor))
            key = _text(item.get("space_key"), "space_key")
            note = _text(item.get("note"), "note")
            dwelling = uid(project, building, floor, key)
            if dwelling in applied:
                raise ValueError("同一文档不可更新同一住宅两次")
            applied.add(dwelling)
            revision = db.execute(
                "SELECT coalesce(max(revision),0) FROM dwelling_events WHERE dwelling_id=?",
                (dwelling,),
            ).fetchone()[0]
            if type(item.get("revision")) is not int or revision != item["revision"]:
                raise ValueError(f"住宅 {key} 的复核版本不符，当前版本 {revision}")
            action = item.get("action")
            if action not in ("confirm", "retire") or (action == "retire" and not revision):
                raise ValueError("操作须为 confirm 或针对既有记录的 retire")
            db.execute(
                "INSERT OR IGNORE INTO dwelling_registry VALUES (?,?,?,?,?)",
                (dwelling, project, building, floor, key),
            )
            db.execute("DELETE FROM dwelling_faces WHERE dwelling_id=?", (dwelling,))
            result = (
                _confirm(db, batch, project, dwelling, floor, building, item, rules)
                if action == "confirm"
                else ("RETIRED", None, None, None)
            )
            db.execute(
                "INSERT INTO dwelling_events VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    dwelling,
                    revision + 1,
                    batch,
                    action,
                    *result,
                    encode(dict(item, reviewer=reviewer, note=note, decision_id=decision_id)),
                    now(),
                ),
            )
        db.execute("INSERT INTO dwelling_imports VALUES (?,?,?)", (project, decision_id, payload))
    return project


def export(db, project, root):
    from openpyxl import Workbook
    from .excel_exporter import write_sheet
    from uuid import uuid4

    root.mkdir(parents=True, exist_ok=True)
    path = root / f"Dwellings_{uuid4().hex}.xlsx"
    book = Workbook(write_only=True)
    write_sheet(
        book,
        "Dwelling_Register",
        "住宅UUID 楼栋 楼层 空间键 版本 状态 真实号 房型 TEMP 号来源 证据",
        (
            (
                r["dwelling_id"],
                r["building"],
                r["floor"],
                r["space_key"],
                r["revision"],
                r["status"],
                r["unit_id"],
                r["unit_type"],
                r["temp_id"],
                "GENERATED"
                if r["temp_id"]
                else "MANUAL_UNVERIFIED"
                if r["status"] == "MANUAL_UNVERIFIED"
                else "PDF"
                if r["unit_id"]
                else None,
                r["evidence"],
            )
            for r in db.execute(LATEST, (project,))
        ),
    )
    write_sheet(
        book,
        "Confirmed_Counts",
        "楼栋 楼层 房型 已确认住宅数 TEMP数",
        db.execute(
            f"""SELECT building,floor,unit_type,count(*),count(temp_id) FROM ({LATEST})
                               WHERE status!='RETIRED' GROUP BY 1,2,3 ORDER BY 1,2,3""",
            (project,),
        ),
    )
    write_sheet(
        book,
        "History",
        "住宅UUID 版本 批次 操作 状态 真实号 房型 TEMP 证据 时间UTC",
        db.execute(
            """SELECT e.* FROM dwelling_events e JOIN dwelling_registry r USING(dwelling_id)
                              WHERE r.project=? ORDER BY e.dwelling_id,e.revision""",
            (project,),
        ),
    )
    book.save(path)
    return path
