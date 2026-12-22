"""Compact, read-only companion workbook for checking residential data."""

import json
from pathlib import Path

from openpyxl import Workbook

from . import candidate_store, dwellings, floor_index, floor_review
from .excel_exporter import write_sheet

HEADERS = "楼栋 楼层 PDF住宅号 房型 TEMP 状态 来源PDF 页码 来源标注 记录ID"


def companion(path: Path) -> Path:
    return path.with_name(path.stem + "_简易版.xlsx")


def export(db, batch: str, detailed: Path, *, reviewed=False, page_backlog=()) -> Path:
    """Show registered dwellings and prioritised unconfirmed annotations."""
    dest = companion(detailed)
    book = Workbook(write_only=True)
    project = db.execute(
        "SELECT project_label FROM batch_projects WHERE batch_id=?", (batch,)
    ).fetchone()
    registered = []
    confirmed = []
    pending = list(page_backlog)
    used = set()
    if reviewed and project:
        for row in db.execute(dwellings.LATEST, (project[0],)):
            if row["status"] == "RETIRED":
                continue
            ev = json.loads(row["evidence"])
            source = db.execute(
                """SELECT f.file_name,p.page_number,f.file_hash FROM pdf_pages p
                       JOIN pdf_files f USING(file_id) WHERE p.page_id=? AND f.batch_id=?""",
                (ev.get("page_id"), row["batch_id"]),
            ).fetchone()
            if row["batch_id"] == batch:
                used.update(
                    cid for cid in (ev.get("number_candidate"), ev.get("type_candidate")) if cid
                )
            number = row["unit_id"]
            label = number if ev.get("manual_number") else None
            status = "人工录入待验证" if ev.get("manual_number") else "已登记"
            registered.append(
                (
                    row["building"],
                    row["floor"],
                    number if label is None else None,
                    row["unit_type"],
                    row["temp_id"],
                    status,
                    *(tuple(source)[:2] if source else (None, None)),
                    label,
                    row["dwelling_id"],
                )
            )
            refs = (ev.get("number_candidate"), ev.get("type_candidate"))
            boxes = dict(db.execute(
                """SELECT candidate_id,source_bbox FROM text_candidates
                   WHERE page_id=? AND candidate_id IN (?,?)""", (ev.get("page_id"), *refs)
            ))
            if row["status"] == "MATCHED" and source and all(boxes.get(ref) for ref in refs):
                confirmed.append((
                    row["building"], row["floor"], number, row["unit_type"], *source,
                    boxes[refs[0]], boxes[refs[1]], row["dwelling_id"],
                ))
            else:
                reason = {
                    "TYPE_NOT_FOUND": "缺原图房型",
                    "TEMP": "缺原图住宅号",
                    "MANUAL_UNVERIFIED": "人工住宅号待验证",
                }.get(row["status"], "缺可定位的原图编号或房型证据")
                pending.append((*registered[-1], reason))
    write_sheet(book, "住宅明细", HEADERS, registered)
    # Only same-region, non-blocked proposals already classified by the matcher.
    ignored = {r[0] for r in db.execute(
        """SELECT subject_id FROM (
               SELECT subject_id,action,row_number() OVER (
                   PARTITION BY subject_id ORDER BY event_id DESC
               ) AS newest
               FROM review_events e JOIN review_packages p USING(package_id)
               WHERE p.batch_id=? AND e.kind='page'
           ) WHERE newest=1 AND action='EXCLUDE'""", (batch,)
    )}
    candidates = {r["candidate_id"]: r for r in candidate_store.records(db, batch, "REVIEW")
                  if r["page_id"] not in ignored}
    proposals = []
    decisions = dict(
        (r["subject_id"], r["action"])
        for r in db.execute(
            """SELECT e.subject_id,e.action
        FROM review_events e JOIN review_packages p USING(package_id)
        WHERE p.batch_id=? AND e.kind='candidate' ORDER BY e.event_id""",
            (batch,),
        )
    )
    used.update(cid for cid, action in decisions.items() if action in ("EXCLUDE", "MODIFY"))
    for p in db.execute(
        """SELECT m.* FROM spatial_pairs m JOIN pdf_pages p USING(page_id)
                           JOIN pdf_files f USING(file_id) WHERE f.batch_id=? AND m.decision IN ('PROVISIONAL','LABEL_GROUP')""",
        (batch,),
    ):
        no, ty = p["number_id"], p["type_id"]
        if no in used or ty in used or no not in candidates or ty not in candidates:
            continue
        a, b = candidates[no], candidates[ty]
        proposals.append(
            (
                a["building_id"],
                a["floor_id"] or a["floor_coverage"],
                a["candidate_value"],
                candidate_store.type_label(b),
                None,
                "待核 · 标注组配对" if p["decision"] == "LABEL_GROUP" else "待核配对",
                a["file_name"],
                a["page_number"],
                f"{a['normalized_label']} / {b['normalized_label']}",
                f"{no}/{ty}",
            )
        )
        used.update((no, ty))
    for cid, r in candidates.items():
        group = r["review_group"]
        if cid in used or group not in ("显式前缀", "前缀邻接", "描述邻接"):
            continue
        kind = r["candidate_type"]
        # Open-format text remains a source annotation until its role is known.
        proposals.append(
            (
                r["building_id"],
                r["floor_id"] or r["floor_coverage"],
                r["candidate_value"] if kind == "UNIT_ID" else None,
                candidate_store.type_label(r) if kind == "UNIT_TYPE" else None,
                None,
                "待核 · " + group,
                r["file_name"],
                r["page_number"],
                r["normalized_label"],
                cid,
            )
        )
    write_sheet(book, "优先待核", HEADERS, proposals)
    write_sheet(book, "已确认配对",
                "楼栋 楼层 PDF住宅号 房型 来源PDF 页码 PDF哈希 住宅号坐标pt 房型坐标pt 住宅UUID",
                confirmed)
    pending.extend((*row, "待人工确认标注关系或角色") for row in proposals)
    write_sheet(book, "待补证据", HEADERS + " 缺项或待核原因", pending)
    write_sheet(book, "图示楼层索引", floor_index.HEADERS, floor_index.rows(db, batch))
    range_rows, revisions = floor_review.load(db, batch)
    write_sheet(book, "典型层待核", floor_review.RANGE_HEADERS, range_rows)
    write_sheet(book, "修订图待核", floor_review.REVISION_HEADERS, revisions)
    book.save(dest)
    return dest
