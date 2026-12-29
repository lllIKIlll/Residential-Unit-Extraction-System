"""Read-only companion workbook for checking residential pairs."""

import json
from pathlib import Path

from openpyxl import Workbook

from . import candidate_store, dwellings, floor_review, pair_export, unpaired_export
from .excel_exporter import write_sheet
from .noise_filter import DRAWING_TYPE_LABEL
from .room_number import ROOM_LABEL


def companion(path: Path) -> Path:
    return path.with_name(path.stem + "_简易版.xlsx")


def _remark(status: str, file_name: str | None, page: int | None) -> str:
    if file_name and page is not None:
        return f"{status} · {file_name} 第 {page} 页"
    return status


def export(db, batch: str, detailed: Path, *, reviewed=False) -> Path:
    """List registered units and automatic pairs in the same checkable table."""
    dest = companion(detailed)
    book = Workbook(write_only=True)
    rows = []
    used = set()
    registered = set()
    registered_sources = set()
    project = db.execute(
        "SELECT project_label FROM batch_projects WHERE batch_id=?", (batch,)
    ).fetchone()
    if reviewed and project:
        for row in db.execute(dwellings.LATEST, (project[0],)):
            if row["status"] == "RETIRED":
                continue
            ev = json.loads(row["evidence"])
            source = db.execute(
                """SELECT f.file_name,p.page_number FROM pdf_pages p
                   JOIN pdf_files f USING(file_id) WHERE p.page_id=? AND f.batch_id=?""",
                (ev.get("page_id"), row["batch_id"]),
            ).fetchone()
            refs = (ev.get("number_candidate"), ev.get("type_candidate"))
            if row["batch_id"] == batch:
                used.update(ref for ref in refs if ref is not None)
            status = {
                "TYPE_NOT_FOUND": "缺原图房型",
                "TEMP": f"缺原图住宅号，临时号 {row['temp_id']}",
                "MANUAL_UNVERIFIED": f"人工住宅号 {row['unit_id']} 待验证",
            }.get(row["status"], "已登记，原图证据待补")
            if row["status"] == "MATCHED" and source and all(refs):
                count = db.execute(
                    """SELECT count(*) FROM text_candidates WHERE page_id=?
                       AND candidate_id IN (?,?) AND source_bbox IS NOT NULL""",
                    (ev.get("page_id"), *refs),
                ).fetchone()[0]
                if count == 2:
                    status = "已确认"
            number = None if ev.get("manual_number") else row["unit_id"]
            rows.append((number, row["unit_type"], _remark(status, *(source or (None, None))), row["floor"]))
            if number is not None:
                registered.add((row["building"], row["floor"], number.casefold()))
                if row["batch_id"] == batch and source:
                    registered_sources.add((ev.get("page_id"), number.casefold()))

    decisions = {
        (r["kind"], r["subject_id"]): r["action"]
        for r in db.execute(
            """SELECT e.kind,e.subject_id,e.action FROM review_events e
               JOIN review_packages p USING(package_id)
               WHERE p.batch_id=? AND e.kind IN ('page','candidate') ORDER BY e.event_id""",
            (batch,),
        )
    }
    used.update(cid for (kind, cid), action in decisions.items()
                if kind == "candidate" and action in ("EXCLUDE", "MODIFY"))
    pages = [page for page in floor_review.pages(db, batch)
             if decisions.get(("page", page["page_id"])) != "EXCLUDE"]
    by_page = {page["page_id"]: page for page in pages}
    pairs = []
    for pair in db.execute(
        """SELECT m.page_id,m.number_id,m.type_id,m.decision,m.evidence,f.file_name,p.page_number,
                  n.candidate_value AS number,t.candidate_value,t.normalized_label
           FROM spatial_pairs m JOIN pdf_pages p USING(page_id)
           JOIN pdf_files f USING(file_id)
           JOIN text_candidates n ON n.candidate_id=m.number_id
           JOIN text_candidates t ON t.candidate_id=m.type_id
           WHERE f.batch_id=? AND n.decision_status='REVIEW' AND t.decision_status='REVIEW'
             AND (m.decision IN ('PROVISIONAL','LABEL_GROUP','MANUAL_REVIEW') OR
                  (m.decision='UNRESOLVED'
                   AND json_extract(m.evidence,'$.same_floor_overlap') IS NOT NULL))
           ORDER BY f.file_id,p.page_number,n.candidate_value,m.number_id,m.type_id""",
        (batch,),
    ):
        no, ty = pair["number_id"], pair["type_id"]
        if (no in used or ty in used or pair["page_id"] not in by_page
                or DRAWING_TYPE_LABEL.fullmatch(pair["normalized_label"])):
            continue
        status = (
            "待核，同层有多份图" if pair["decision"] == "UNRESOLVED" else "自动配对，待确认"
        )
        evidence = json.loads(pair["evidence"])
        if pair["decision"] == "MANUAL_REVIEW":
            reasons = list(evidence.get("manual_review_reasons", []))
            if evidence.get("same_floor_overlap"):
                reasons.append("同层有多份图")
            status = "人工审核：" + "、".join(reasons)
        pairs.append(pair_export.Pair(
            pair["page_id"], pair["number"], candidate_store.type_label(pair), status, pair["decision"],
        ))
        used.add(no)
        if not evidence.get("apartment_colour_match"):
            used.add(ty)
    for pair, number, floor, status in pair_export.rows(pairs, pages, registered, registered_sources):
        page = by_page[pair.page_id]
        rows.append((number, pair.family, _remark(status, page["file_name"], page["page_number"]), floor))
    paired = registered | {
        key for pair in pairs
        if (key := unpaired_export.unit_scope(by_page[pair.page_id], pair.number)) is not None
    }
    labels = []
    single_seen = set()
    for row in db.execute(
            """SELECT c.candidate_id,c.page_id,c.candidate_value,c.candidate_categories,c.candidate_type,c.details, c.normalized_label
               FROM text_candidates c JOIN pdf_pages p USING(page_id)
               JOIN pdf_files f USING(file_id)
               WHERE f.batch_id=? AND c.decision_status='REVIEW'
                 AND (c.candidate_type='UNIT_ID' OR c.candidate_value LIKE 'RM %'
                      OR json_extract(c.details,'$.style_single_role') IS NOT NULL)
               ORDER BY p.page_id, c.candidate_id""",
            (batch,),
        ):
        if row["candidate_id"] in used or "LEGEND" in json.loads(row["candidate_categories"]):
            continue
        value, pid = row["candidate_value"], row["page_id"]
        details = json.loads(row["details"])
        role = details.get("style_single_role")
        if role:
            page = by_page.get(pid)
            if not page or details.get("qualified_noise"):
                continue
            floor = page["floor_id"] if page["floor_confidence"] is not None else None
            key = (role, row["candidate_id"])
            if role == "UNIT_ID":
                scope = unpaired_export.unit_scope(page, value)
                if scope and scope in registered:
                    continue
                if scope:
                    key = (role, scope)
                number, family, status = value, None, "仅住宅号样式，待核"
            else:
                number, family, status = None, candidate_store.type_label(row), "仅房型样式，待核"
            if key not in single_seen:
                rows.append((number, family, _remark(status, page["file_name"], page["page_number"]), floor))
                single_seen.add(key)
        elif row["candidate_type"] == "UNIT_ID" or (
            ROOM_LABEL.fullmatch(value) and any(n["role"] == "UNIT_ID" for n in details.get("neighbors", ()))
        ):
            labels.append((pid, value))
    rows.extend(unpaired_export.rows(labels, by_page, paired))
    write_sheet(book, "住宅配对核对", "住宅号 房型编号 备注 楼层", rows, widths=(18, 20, 78, 12))
    book.save(dest)
    return dest
