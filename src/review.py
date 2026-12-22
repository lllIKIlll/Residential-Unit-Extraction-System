"""Versioned Excel review packages and auditable, transactional import."""

import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from openpyxl import Workbook, load_workbook
from openpyxl.styles import PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from . import candidate_store, confidence, dwellings
from .database_manager import encode, now
from .excel_exporter import MAX_ROWS, write_sheet

CANDIDATE_INPUT = ("人工决定", "人工类别", "人工确认值", "复核人员", "复核理由")
PAGE_INPUT = ("人工决定", "确认楼栋", "确认楼层", "确认住宅数量", "复核人员", "复核理由")
DWELLING_INPUT = (
    "人工决定",
    "页面ID",
    "楼栋",
    "楼层",
    "空间键",
    "当前版本",
    "区域ID列表",
    "号候选ID",
    "型候选ID",
    "人工住宅号",
    "人工房型",
    "无住宅号",
    "无房型",
    "确认住宅用途",
    "核对跨图重叠",
    "排除号候选JSON",
    "复核人员",
    "复核理由",
)
ACTIONS = ("CONFIRM", "MODIFY", "EXCLUDE", "UNSURE")
FINAL_ACTIONS = ("CONFIRM", "MODIFY", "EXCLUDE")


def batch_project(db, batch: str) -> str:
    row = db.execute(
        """SELECT project_label FROM processing_batches JOIN batch_projects USING(batch_id)
                        WHERE batch_id=? AND command='match' AND processing_status IN ('COMPLETED','COMPLETED_WITH_ERRORS')""",
        (batch,),
    ).fetchone()
    if not row:
        raise ValueError("需要成功完成并带项目标识的 match 批次")
    return row[0]


def baseline(db, project: str) -> str:
    stats = db.execute(
        """
        SELECT (SELECT count(*) FROM review_events e JOIN review_packages p USING(package_id)
                JOIN batch_projects b USING(batch_id) WHERE b.project_label=?),
               (SELECT count(*) FROM dwelling_events e JOIN dwelling_registry d USING(dwelling_id)
                WHERE d.project=?),
               (SELECT b.batch_id FROM processing_batches b JOIN batch_projects p USING(batch_id)
                WHERE p.project_label=? AND b.command='match' AND b.processing_status IN ('COMPLETED','COMPLETED_WITH_ERRORS')
                ORDER BY b.finished_at DESC,b.batch_id DESC LIMIT 1)
    """,
        (project, project, project),
    ).fetchone()
    return encode(tuple(stats))


def _latest(db, batch) -> dict:
    return {
        (r["kind"], r["subject_id"]): dict(r)
        for r in db.execute(
            """
        SELECT e.* FROM review_events e JOIN review_packages p USING(package_id)
        WHERE p.batch_id=? ORDER BY event_id""",
            (batch,),
        )
    }


def _pages(db, batch):
    return db.execute(
        """SELECT p.*, f.file_name,f.file_hash FROM pdf_pages p
                         JOIN pdf_files f USING(file_id) WHERE f.batch_id=? ORDER BY p.page_id""",
        (batch,),
    )


def _candidates(db, batch):
    return db.execute(
        """
        SELECT c.*,f.file_name,p.page_number,p.building_id,p.floor_id,l.region_key
        FROM text_candidates c JOIN pdf_pages p USING(page_id) JOIN pdf_files f USING(file_id)
        LEFT JOIN spatial_labels l USING(candidate_id,page_id)
        WHERE f.batch_id=? AND c.decision_status IN ('REVIEW','EXCLUDED') ORDER BY c.candidate_id
    """,
        (batch,),
    )


def _score_map(db, package):
    return {
        (r["kind"], r["subject_id"]): (r["score"], r["grade"], r["evidence"])
        for r in db.execute("SELECT * FROM review_scores WHERE package_id=?", (package,))
    }


def _editable(book, name, fixed, editable, rows, options, text_fields=()):
    """Style only input columns and limit dropdown choices; validate again on import."""
    fields = (*fixed, *editable)
    data = [tuple(r) + (None,) * len(editable) for r in rows]
    if not data:
        data = [(None,) * len(fields)]
    if len(data) >= MAX_ROWS:
        raise ValueError("复核表超过 Excel 行数上限，请按项目或图纸拆分批次")
    write_sheet(book, name, " ".join(fields), data)
    sh = book[name]
    sh.sheet_view.showGridLines = False
    sh.auto_filter.ref = f"A1:{get_column_letter(len(fields))}{len(data) + 1}"
    for col, label in enumerate(fields, 1):
        if label not in editable:
            continue
        letter = get_column_letter(col)
        dimension = sh.column_dimensions[letter]
        dimension.width = 24 if label not in ("复核理由", "排除号候选JSON", "区域ID列表") else 42
        sh.cell(1, col).fill = PatternFill("solid", fgColor="23775C")
        for line in range(2, len(data) + 1):
            cell = sh.cell(line, col)
            cell.fill = PatternFill("solid", fgColor="E4F5EA")
            if label in text_fields:
                cell.number_format = "@"
        if label in options:
            dv = DataValidation(type="list", formula1='"' + ",".join(options[label]) + '"')
            dv.showErrorMessage = True
            dv.error = "请选择下拉选项中的值"
            sh.add_data_validation(dv)
            dv.add(f"{letter}2:{letter}{len(data) + 1}")


def _report_rows(db, project, batch, scores, events):
    counts = Counter()
    details = []
    pages = {r["page_id"]: dict(r) for r in _pages(db, batch)}
    sources = {r["candidate_id"]: dict(r) for r in _candidates(db, batch)}
    for r in db.execute(dwellings.LATEST, (project,)):
        if r["status"] == "RETIRED":
            continue
        ev = json.loads(r["evidence"])
        current_source = r["batch_id"] == batch
        page = pages.get(ev.get("page_id"), {}) if current_source else {}
        ids = [ev.get("number_candidate"), ev.get("type_candidate")]
        labels = [sources.get(i, {}) if current_source and i is not None else {} for i in ids]
        if not current_source:
            prior = db.execute(
                """SELECT p.*,f.file_name FROM pdf_pages p JOIN pdf_files f USING(file_id)
                                  WHERE p.page_id=? AND f.batch_id=?""",
                (ev.get("page_id"), r["batch_id"]),
            ).fetchone()
            page = dict(prior) if prior else {}
            labels = [
                dict(source)
                if (
                    source := db.execute(
                        "SELECT * FROM text_candidates WHERE candidate_id=? AND page_id=?",
                        (i, page.get("page_id")),
                    ).fetchone()
                )
                else {}
                for i in ids
            ]
        evidence_scores = [
            scores.get((kind, str(ref)), (None, None, None))[0] if current_source else None
            for kind, ref in (
                ("UNIT_ID", ids[0]),
                ("UNIT_TYPE", ids[1]),
                ("PAIR", f"{ids[0]}:{ids[1]}"),
            )
        ]
        present = [n for n in evidence_scores if n is not None]
        origin = (
            "GENERATED"
            if r["temp_id"]
            else "MANUAL_UNVERIFIED"
            if ev.get("manual_number")
            else "PDF_TEXT"
        )
        details.append(
            (
                r["dwelling_id"],
                page.get("file_name"),
                r["building"],
                r["floor"],
                page.get("floor_source"),
                page.get("page_number"),
                r["space_key"],
                r["unit_id"] or r["temp_id"],
                labels[0].get("candidate_value"),
                r["temp_id"],
                origin,
                r["unit_type"],
                labels[0].get("source_bbox"),
                labels[1].get("source_bbox"),
                *evidence_scores,
                min(present) if present else None,
                ev.get("note"),
                page.get("text_layer_status"),
                r["status"],
                r["unit_id"],
                r["unit_type"],
                "已复核",
                r["recorded_at"],
                f"版本 {r['revision']}",
            )
        )
        counts[(r["building"], r["floor"], r["unit_type"], "total")] += 1
        counts[(r["building"], r["floor"], r["unit_type"], "pdf")] += int(origin == "PDF_TEXT")
        counts[(r["building"], r["floor"], r["unit_type"], "temp")] += int(bool(r["temp_id"]))
    summary = []
    for building, floor, family in sorted({k[:3] for k in counts}, key=str):
        temps = [r[9] for r in details if r[2:4] == (building, floor) and r[11] == family and r[9]]
        summary.append(
            (
                building,
                floor,
                family,
                counts[(building, floor, family, "total")],
                counts[(building, floor, family, "pdf")],
                counts[(building, floor, family, "temp")],
                ", ".join(sorted(temps)),
                "已登记",
                None,
                None,
                None,
            )
        )
    pending = Counter()
    for r in sources.values():
        if (
            r["decision_status"] == "REVIEW"
            and events.get(("candidate", r["candidate_id"]), {}).get("action") not in FINAL_ACTIONS
        ):
            pending[r["page_id"]] += 1
    for i, p in pages.items():
        terminal = events.get(("page", i), {}).get("action") in FINAL_ACTIONS
        if not terminal or pending[i]:
            summary.append(
                (
                    p["building_id"],
                    p["floor_id"],
                    None,
                    "未确定",
                    None,
                    None,
                    None,
                    "待复核",
                    pending[i],
                    "未确定",
                    f"页面ID {i}",
                )
            )
    return details, summary, pending, pages, sources


def export(db, batch: str, output: Path, rules: dict, *, package: str | None = None) -> Path:
    project = batch_project(db, batch)
    if package is None:
        package = uuid4().hex
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO review_packages VALUES (?,?,?,?,?)",
                (package, batch, baseline(db, project), encode(rules), now()),
            )
            confidence.score_batch(db, batch, package, rules)
    scores = _score_map(db, package)
    events = _latest(db, batch)
    details, summary, pending, pages, sources = _report_rows(db, project, batch, scores, events)
    unresolved_spaces = db.execute(
        """SELECT count(*) FROM review_space_status
        WHERE batch_id=? AND status='unsure'""",
        (batch,),
    ).fetchone()[0]
    complete = (
        bool(pages)
        and not db.execute(
            "SELECT 1 FROM pdf_files WHERE batch_id=? AND processing_status!='DONE'", (batch,)
        ).fetchone()
        and not unresolved_spaces
        and not sum(pending.values())
        and not any(e["action"] == "UNSURE" for e in events.values())
        and all(events.get(("page", i), {}).get("action") in FINAL_ACTIONS for i in pages)
    )
    if complete:
        try:
            _validate_page_totals(db, project, batch)
        except ValueError:
            complete = False
    status = (
        "FINAL"
        if complete
        else "PARTIALLY_REVIEWED"
        if events or details or unresolved_spaces
        else "INITIAL"
    )
    folder = output / package
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"Residential_Extraction_{status}.xlsx"
    book = Workbook()
    book.remove(book.active)
    write_sheet(
        book,
        "Review_Info",
        "复核包ID 批次ID 项目 状态 说明",
        [
            (
                package,
                batch,
                project,
                status,
                "评分用于复核排序。绿色为空白输入栏。修改后使用 review-import。",
            )
        ],
    )
    write_sheet(
        book,
        "Residential_Details",
        "记录ID 文件名 楼栋 楼层 楼层来源 PDF页码 空间ID 住宅号 PDF原始住宅号 TEMP "
        "号来源 房型 号坐标 型坐标 号得分 型得分 配对得分 综合得分 复核依据 文本层 状态 人工住宅号 "
        "人工房型 复核状态 记录时间 备注",
        details,
    )
    write_sheet(
        book,
        "Floor_Summary",
        "楼栋 楼层 房型 已确认数 PDF号数量 TEMP数量 TEMP列表 数量状态 待复核数量 未确定房型 备注",
        summary,
    )
    options = {"人工决定": ACTIONS, "人工类别": ("UNIT_ID", "UNIT_TYPE")}
    fixed = (
        "复核ID",
        "文件名",
        "PDF页码",
        "楼栋",
        "楼层",
        "原文",
        "坐标",
        "候选号",
        "候选房型",
        "空间ID",
        "支持证据",
        "冲突证据",
        "号分",
        "号等级",
        "型分",
        "型等级",
        "原决定",
        "当前人工值",
        "疑点",
        "复核分组",
        "复核优先级",
    )

    def candidate_row(r):
        cid = r["candidate_id"]
        number = scores.get(("UNIT_ID", str(cid)), (None, None, None))
        family = scores.get(("UNIT_TYPE", str(cid)), (None, None, None))
        prior = events.get(("candidate", cid), {})
        human = json.loads(prior.get("decision", "{}"))
        focus = candidate_store.focus(
            dict(
                r,
                candidate_categories=json.loads(r["candidate_categories"]),
                details=json.loads(r["details"]),
            )
        )
        if r["decision_status"] == "EXCLUDED":
            priority = "规则排除"
        elif focus in ("显式前缀", "前缀邻接", "描述邻接"):
            priority = "优先核对"
        elif focus.startswith("疑似干扰·"):
            priority = "疑似干扰"
        elif focus in ("尺寸链待核", "语义冲突"):
            priority = "冲突核对"
        else:
            priority = "其他待核"
        return (
            cid,
            r["file_name"],
            r["page_number"],
            r["building_id"],
            r["floor_id"],
            " | ".join(x["raw"] for x in json.loads(r["sources"])),
            r["source_bbox"],
            r["candidate_value"] if r["is_unit_candidate"] else None,
            candidate_store.type_label(r) if r["is_type_candidate"] else None,
            r["region_key"],
            r["positive_evidence"],
            r["negative_evidence"],
            *number[:2],
            *family[:2],
            prior.get("action"),
            human.get("value"),
            r["review_notes"],
            focus,
            priority,
        )

    for name, decision in (("Manual_Review", "REVIEW"), ("Exclusion_Log", "EXCLUDED")):
        rows = [candidate_row(r) for r in sources.values() if r["decision_status"] == decision]
        order = {"优先核对": 0, "冲突核对": 1, "其他待核": 2, "疑似干扰": 3, "规则排除": 4}
        rows.sort(key=lambda r: (order[r[-1]], -max(r[12] or 0, r[14] or 0), r[0]))
        _editable(
            book,
            name,
            fixed + ("规则排除原因",),
            CANDIDATE_INPUT,
            (r + (sources[r[0]]["exclusion_reason"],) for r in rows),
            options,
            ("人工确认值",),
        )
    _editable(
        book,
        "Page_Review",
        (
            "页面ID",
            "文件名",
            "PDF页码",
            "机器楼栋",
            "机器楼层",
            "楼层分",
            "人工历史",
            "文本层",
            "待核候选",
        ),
        PAGE_INPUT,
        (
            (
                i,
                p["file_name"],
                p["page_number"],
                p["building_id"],
                p["floor_id"],
                scores.get(("FLOOR", str(i)), (None,))[0],
                events.get(("page", i), {}).get("decision"),
                p["text_layer_status"],
                pending[i],
            )
            for i, p in pages.items()
        ),
        {"人工决定": ACTIONS},
        ("确认楼栋", "确认楼层"),
    )
    for name, headers, query in (
        (
            "Regions",
            "页面ID 区域ID 边界 多边形",
            """SELECT s.page_id,s.region_key,s.boundary_status,s.polygon
          FROM spatial_regions s JOIN pdf_pages p USING(page_id) JOIN pdf_files f USING(file_id)
          WHERE f.batch_id=?""",
        ),
        (
            "Pair_Review",
            "页面ID 住宅号候选ID 房型候选ID 决定 依据",
            """
          SELECT m.* FROM spatial_pairs m JOIN pdf_pages p USING(page_id)
          JOIN pdf_files f USING(file_id) WHERE f.batch_id=?""",
        ),
    ):
        write_sheet(book, name, headers, db.execute(query, (batch,)))
    write_sheet(
        book,
        "Evidence_Scores",
        "对象类别 对象ID 得分 等级 加减分与限制",
        ((kind, ref, *result) for (kind, ref), result in scores.items()),
    )
    _editable(
        book,
        "Dwelling_Decisions",
        (),
        DWELLING_INPUT,
        (() for _ in range(max(30, len(details) + 10))),
        {
            "人工决定": ("CONFIRM", "RETIRE", "UNSURE"),
            **{f: ("YES", "NO") for f in DWELLING_INPUT[11:15]},
        },
        ("楼栋", "楼层", "空间键", "人工住宅号", "人工房型", "区域ID列表", "排除号候选JSON"),
    )
    write_sheet(
        book,
        "File_Report",
        "文件名 SHA256 页数 可用页 待复核页 不可用或失败页 处理状态 耗时秒",
        db.execute(
            """SELECT f.file_name,f.file_hash,f.page_count,
                   sum(p.text_layer_status='VECTOR_TEXT_USABLE'),sum(p.text_layer_status='NEEDS_REVIEW'),
                   sum(p.text_layer_status NOT IN ('VECTOR_TEXT_USABLE','NEEDS_REVIEW')),
                   f.processing_status,f.elapsed_seconds FROM pdf_files f LEFT JOIN pdf_pages p USING(file_id)
                   WHERE f.batch_id=? GROUP BY f.file_id""",
            (batch,),
        ),
    )
    write_sheet(
        book,
        "Review_History",
        "类别 对象ID 决定 原始结果 人工结果 复核人员 理由 复核时间",
        db.execute(
            """SELECT e.kind,e.subject_id,e.action,e.original,e.decision,
                    e.reviewer,e.reason,e.reviewed_at FROM review_events e
                    JOIN review_packages r USING(package_id) WHERE r.batch_id=? ORDER BY e.event_id""",
            (batch,),
        ),
    )
    write_sheet(
        book,
        "Dwelling_History",
        "住宅UUID 版本 批次 操作 状态 住宅号 房型 TEMP 证据 时间",
        db.execute(
            """SELECT e.* FROM dwelling_events e JOIN dwelling_registry d USING(dwelling_id)
                           WHERE d.project=? ORDER BY e.dwelling_id,e.revision""",
            (project,),
        ),
    )
    book.save(path)
    from .simple_excel import export as export_simple

    page_backlog = []
    for page_id, page in pages.items():
        approved = events.get(("page", page_id), {}).get("action") in FINAL_ACTIONS
        if not approved or pending[page_id]:
            reason = "本页尚未完成复核" if not approved else "本页候选尚未全部处置"
            page_backlog.append((
                page["building_id"], page["floor_id"], None, None, None,
                "页面待核", page["file_name"], page["page_number"], None,
                f"页面 {page_id}", f"{reason}，未处置候选 {pending[page_id]} 条",
            ))
    for name, error in db.execute(
        """SELECT file_name,error_message FROM pdf_files
           WHERE batch_id=? AND processing_status!='DONE'""", (batch,)
    ):
        page_backlog.append((None, None, None, None, None, "文件待核", name, None, None,
                             None, error or "文件处理未完成"))
    export_simple(db, batch, path, reviewed=True, page_backlog=page_backlog)
    return path


def _integer(value, label, minimum=0):
    if type(value) is int and value >= minimum:
        return value
    raise ValueError(f"{label} 须为整数且至少为 {minimum}")


def _optional_text(value, name):
    return dwellings._text(value, name) if value is not None else None


def _boolean(value, label):
    if value is None:
        return False
    if value not in ("YES", "NO"):
        raise ValueError(f"{label} 须为 YES 或 NO")
    return value == "YES"


def _read(path: Path):
    """Treat formulas and external data as invalid in cells used for writes."""
    result = {"candidate": [], "page": [], "dwelling": []}
    with closing(load_workbook(path, read_only=True, data_only=False, keep_links=False)) as book:
        if "Review_Info" not in book or book["Review_Info"]["A1"].value != "复核包ID":
            raise ValueError("缺少复核包 ID")
        package = dwellings._text(book["Review_Info"]["A2"].value, "复核包ID")
        for name, kind, fields in (
            ("Manual_Review", "candidate", CANDIDATE_INPUT),
            ("Exclusion_Log", "candidate", CANDIDATE_INPUT),
            ("Page_Review", "page", PAGE_INPUT),
            ("Dwelling_Decisions", "dwelling", DWELLING_INPUT),
        ):
            sheet = book[name]
            rows = iter(sheet)
            headers = [cell.value for cell in next(rows)]
            ref_field = "复核ID" if kind == "candidate" else "页面ID"
            selected = fields if kind == "dwelling" else (*fields, ref_field)
            if any(headers.count(k) != 1 for k in selected):
                raise ValueError(f"{name} 表头缺失或重复")
            indexes = {k: headers.index(k) for k in selected}
            for n, row in enumerate(rows, 2):
                cells = {k: row[i] for k, i in indexes.items()}
                vals = {k: c.value for k, c in cells.items()}
                if all(vals[k] is None for k in fields):
                    continue
                if any(c.data_type in ("f", "e") for c in cells.values()):
                    raise ValueError(f"{name} 第 {n} 行的输入含公式或错误值")
                if vals["人工决定"] is None:
                    raise ValueError(f"{name} 第 {n} 行缺少人工决定")
                result[kind].append(vals)
    return package, result


def _space_entry(row):
    action = row["人工决定"]
    if action not in ("CONFIRM", "RETIRE", "UNSURE"):
        raise ValueError("住宅操作须为 CONFIRM、RETIRE 或 UNSURE")
    item = {
        "action": action.lower(),
        "note": dwellings._text(row["复核理由"], "复核理由"),
        "building": dwellings._text(row["楼栋"], "楼栋"),
        "floor": dwellings._text(row["楼层"], "楼层"),
        "space_key": dwellings._text(row["空间键"], "空间键"),
        "revision": _integer(row["当前版本"], "当前版本"),
    }
    if action == "CONFIRM":
        item["page_id"] = _integer(row["页面ID"], "页面ID", 1)
        item["regions"] = [
            s.strip()
            for s in dwellings._text(row["区域ID列表"], "区域ID列表").split(",")
            if s.strip()
        ]
        for field, dest in (("号候选ID", "number_candidate"), ("型候选ID", "type_candidate")):
            if row[field] is not None:
                item[dest] = _integer(row[field], field, 1)
        for field, dest in (("人工住宅号", "manual_number"), ("人工房型", "manual_type")):
            if row[field] is not None:
                item[dest] = dwellings._text(row[field], field)
        for field, dest in zip(
            DWELLING_INPUT[11:15],
            ("number_absent", "type_absent", "occupancy_verified", "overlap_checked"),
            strict=True,
        ):
            item[dest] = _boolean(row[field], field)
        if row["排除号候选JSON"] is not None:
            item["dismissed_number_candidates"] = json.loads(row["排除号候选JSON"])
    return item


def _candidate_decision(row, original):
    action = row["人工决定"]
    role, value = row["人工类别"], row["人工确认值"]
    if action in ("UNSURE", "EXCLUDE"):
        if role is not None or value is not None:
            raise ValueError("暂不确定或排除时请清空类别及确认值")
        return {}
    if role not in ("UNIT_ID", "UNIT_TYPE"):
        raise ValueError("确认和修改须选择 UNIT_ID 或 UNIT_TYPE")
    if action == "MODIFY":
        return {
            "role": role,
            "value": dwellings._text(value, "人工确认值"),
            "source": "MANUAL_UNVERIFIED",
        }
    if value is not None and value != original["candidate_value"]:
        raise ValueError("确认值与原文不同，请使用 MODIFY")
    return {"role": role, "value": original["candidate_value"], "source": "PDF_TEXT"}


def _page_decision(row):
    if row["人工决定"] in ("UNSURE", "EXCLUDE"):
        if any(row[k] is not None for k in PAGE_INPUT[1:4]):
            raise ValueError("暂不确定或排除时请清空楼栋、楼层及数量")
        return {}
    floor = dwellings._text(row["确认楼层"], "确认楼层").upper()
    if floor.isascii() and floor.isdecimal():
        floor = str(int(floor))
    return {
        "building": dwellings._text(row["确认楼栋"], "确认楼栋").upper(),
        "floor": floor,
        "count": _integer(row["确认住宅数量"], "确认住宅数量"),
    }


def import_workbook(
    db: sqlite3.Connection, path: Path, spatial_rules: dict
) -> tuple[str, str, dict]:
    """Recheck authoritative rows, freshness and decisions inside one transaction."""
    package, data = _read(path)
    payload = encode(data)
    with db:
        db.execute("BEGIN IMMEDIATE")
        record = db.execute(
            "SELECT * FROM review_packages WHERE package_id=?", (package,)
        ).fetchone()
        if not record:
            raise ValueError("复核包不属于当前数据库")
        batch = record["batch_id"]
        rules = json.loads(record["rules"])
        project = batch_project(db, batch)
        old = db.execute(
            "SELECT payload FROM review_imports WHERE package_id=?", (package,)
        ).fetchone()
        if old:
            if json.loads(old[0]) != data:
                raise ValueError("该工作簿已有导入记录，请导出新版后修改")
            return package, batch, rules
        if baseline(db, project) != record["baseline"]:
            raise ValueError("工作簿版本过期，请重新导出")
        if not any(data.values()):
            raise ValueError("工作簿尚未填写复核决定")
        db.execute("INSERT INTO review_imports VALUES (?,?,?)", (package, payload, now()))
        originals = {
            "candidate": {r["candidate_id"]: dict(r) for r in _candidates(db, batch)},
            "page": {r["page_id"]: dict(r) for r in _pages(db, batch)},
        }
        for kind, ref, parse in (
            ("candidate", "复核ID", _candidate_decision),
            ("page", "页面ID", lambda row, _: _page_decision(row)),
        ):
            seen = set()
            for row in data[kind]:
                key = _integer(row[ref], ref, 1)
                action = row["人工决定"]
                if key not in originals[kind] or key in seen or action not in ACTIONS:
                    raise ValueError(f"{ref} 无效、重复或决定无效 {key}")
                seen.add(key)
                original = originals[kind][key]
                decision = parse(row, original)
                db.execute(
                    """INSERT INTO review_events
                    (package_id,kind,subject_id,action,original,decision,reviewer,reason,reviewed_at)
                    VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        package,
                        kind,
                        key,
                        action,
                        encode(original),
                        encode(decision),
                        dwellings._text(row["复核人员"], "复核人员"),
                        dwellings._text(row["复核理由"], "复核理由"),
                        now(),
                    ),
                )
        if data["dwelling"]:
            decisions = [_space_entry(r) for r in data["dwelling"]]
            reviewers = {dwellings._text(r["复核人员"], "复核人员") for r in data["dwelling"]}
            if len(reviewers) != 1:
                raise ValueError("同一工作簿的住宅登记操作须由同一复核人员提交")
            entries = [r for r in decisions if r["action"] != "unsure"]
            for r in decisions:
                key = encode([r["building"].upper(), r["floor"].upper(), r["space_key"]])
                db.execute(
                    """
                    INSERT INTO review_space_status VALUES (?,?,?,?)
                    ON CONFLICT(batch_id,space_key) DO UPDATE SET
                        package_id=excluded.package_id,status=excluded.status
                """,
                    (batch, key, package, r["action"]),
                )
            if entries:
                dwellings.apply_decisions(
                    db,
                    batch,
                    {
                        "decision_id": "xlsx:" + package,
                        "reviewer": reviewers.pop(),
                        "decisions": entries,
                    },
                    spatial_rules,
                    in_transaction=True,
                )
        _validate_page_totals(db, project, batch)
    return package, batch, rules


def _validate_page_totals(db, project, batch):
    """Compare signed-off page totals with current dwelling events."""
    registered = Counter()
    for r in db.execute(dwellings.LATEST, (project,)):
        if r["batch_id"] == batch and r["status"] != "RETIRED":
            evidence = json.loads(r["evidence"])
            registered[evidence.get("page_id"), r["building"], r["floor"]] += 1
    for (kind, key), event in _latest(db, batch).items():
        if kind != "page" or event["action"] not in FINAL_ACTIONS:
            continue
        decision = json.loads(event["decision"])
        total = sum(n for (page, _, _), n in registered.items() if page == key)
        if event["action"] == "EXCLUDE" and total:
            raise ValueError(f"页面 {key} 有现行住宅登记，不能排除")
        if decision and (
            decision["count"] != total
            or decision["count"] != registered[key, decision["building"], decision["floor"]]
        ):
            raise ValueError(f"页面 {key} 的确认数量或楼栋楼层与现行登记不符")
