"""Evaluate immutable batch outputs against independently annotated PDF pages."""

import json
import math
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path
from uuid import uuid4

from .database_manager import encode
from .candidate_store import type_label
from .acceptance_audit import audit as audit_history
from .dwellings import LATEST


def _norm(value):
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("编号与房型须为非空文本")
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def _ratio(n, d):
    return n / d if d else None


def _metrics(tp, fp, fn):
    return dict(tp=tp, fp=fp, fn=fn, precision=_ratio(tp, tp + fp), recall=_ratio(tp, tp + fn))


def _multiset(expected, observed):
    truth, predicted = Counter(expected), Counter(observed)
    return _metrics(
        sum((truth & predicted).values()),
        sum((predicted - truth).values()),
        sum((truth - predicted).values()),
    )


def _box(value):
    if (
        not isinstance(value, list)
        or len(value) != 4
        or any(type(n) not in (int, float) or not math.isfinite(n) for n in value)
        or not (value[0] < value[2] and value[1] < value[3])
    ):
        raise ValueError("bbox 须为未旋转页面上的有效 [x0,y0,x1,y1]")
    return value


def _iou(a, b):
    area = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))
    return (
        area / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - area) if area else 0
    )


def _match_regions(truth, preds, overlap):
    # Maximum bipartite matching by augmenting path. Each rectangle can count once.
    adjacency = [
        [
            j
            for j, p in enumerate(preds)
            if t[0] == p[0] and t[1] == p[1] and _iou(t[2], p[2]) >= overlap
        ]
        for t in truth
    ]
    matched = {}
    for origin in range(len(truth)):
        queue = [origin]
        seen = {origin}
        parent = {}
        terminal = None
        for i in queue:
            for j in adjacency[i]:
                if j in parent:
                    continue
                parent[j] = i
                if j not in matched:
                    terminal = j
                    break
                if matched[j] not in seen:
                    seen.add(matched[j])
                    queue.append(matched[j])
            if terminal is not None:
                break
        if terminal is not None:
            previous = {i: j for j, i in matched.items()}
            j = terminal
            while j is not None:
                i = parent[j]
                matched[j] = i
                j = previous.get(i)
    return set(matched.values())


def _dataset(path, project, actual, known_db_hashes=()):
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if data.get("schema_version") != 1 or not data.get("dataset_id") or not data.get("annotator"):
        raise ValueError("标注文件须有 schema_version=1、dataset_id 和 annotator")
    kind = data.get("split")
    if kind not in ("synthetic", "development", "independent"):
        raise ValueError("split 须为 synthetic、development 或 independent")
    pages = data.get("pages")
    overlap = data.get("bbox_iou", 0.5)
    if (
        not isinstance(pages, list)
        or not pages
        or type(overlap) not in (int, float)
        or not 0 < overlap <= 1
    ):
        raise ValueError("缺少完整标注页或 bbox_iou 无效")
    seen = set()
    local_development = {"11145", "approved"}
    known_hashes = set(data.get("development_hashes", [])) | set(known_db_hashes)
    known_projects = local_development | {
        p.casefold() for p in data.get("development_projects", [])
    }
    for page in pages:
        key = (page.get("file_hash"), page.get("page_number"))
        if (
            not isinstance(key[0], str)
            or not re.fullmatch(r"[0-9a-f]{64}", key[0])
            or type(key[1]) is not int
            or key not in actual
            or key in seen
            or page.get("complete") is not True
        ):
            raise ValueError(f"标注页无效、重复、不完整或不在批次内 {key}")
        for required in ("floor", "building", "units", "labels"):
            if required not in page:
                raise ValueError(f"页面 {key} 缺少 {required}")
        if not isinstance(page["units"], list) or not isinstance(page["labels"], list):
            raise ValueError(f"页面 {key} 的 units 和 labels 须为列表")
        keys = set()
        numbers = set()
        for unit in page["units"]:
            uid = _norm(unit["space"])
            num = _norm(unit["number"])
            _norm(unit["type"])
            if (
                not uid
                or uid in keys
                or (num and num in numbers)
                or (num and num.startswith("temp"))
            ):
                raise ValueError("真实标注内的住宅空间或编号有冲突")
            keys.add(uid)
            if num:
                numbers.add(num)
        for label in page["labels"]:
            if label["kind"] not in ("UNIT_ID", "UNIT_TYPE") or _norm(label["value"]) is None:
                raise ValueError("标注类别或值无效")
            if type(label["requires_review"]) is not bool:
                raise ValueError("requires_review 须为布尔值")
            _box(label["bbox"])
        _norm(page["floor"])
        _norm(page["building"])
        seen.add(key)
    if kind == "independent" and (
        project.casefold() in known_projects or known_hashes.intersection(key[0] for key in seen)
    ):
        raise ValueError("独立评估集与已知开发项目或文件重叠")
    return data, overlap


def run(db, batch: str, annotations: Path, output: Path) -> Path:
    config = db.execute(
        """SELECT b.*,p.project_label FROM processing_batches b
                           JOIN batch_projects p USING(batch_id) WHERE batch_id=?""",
        (batch,),
    ).fetchone()
    if (
        not config
        or config["command"] != "match"
        or config["processing_status"] not in ("COMPLETED", "COMPLETED_WITH_ERRORS")
    ):
        raise ValueError("评估需要已完成的项目 match/run 批次")
    project = config["project_label"]
    actual = {
        (p["file_hash"], p["page_number"]): p
        for p in db.execute(
            """
        SELECT p.*,f.file_hash,f.file_name FROM pdf_pages p JOIN pdf_files f USING(file_id)
        WHERE f.batch_id=?""",
            (batch,),
        )
    }
    known = (
        r[0]
        for r in db.execute("""
        SELECT DISTINCT f.file_hash FROM pdf_files f JOIN batch_projects p USING(batch_id)
        WHERE lower(p.project_label) IN ('11145','approved') AND f.file_hash IS NOT NULL
    """)
    )
    data, overlap = _dataset(annotations, project, actual, known)
    by_page = defaultdict(list)
    for row in db.execute(LATEST, (project,)):
        if row["batch_id"] == batch and row["status"] != "RETIRED":
            by_page[json.loads(row["evidence"]).get("page_id")].append(row)
    comparisons = defaultdict(lambda: ([], []))
    audit = Counter()
    failures = []
    for label_page in data["pages"]:
        page = actual[label_page["file_hash"], label_page["page_number"]]
        pid = page["page_id"]
        truth, observed = label_page["units"], by_page[pid]
        audit["pages"] += 1
        audit["annotated_units"] += len(truth)
        audit["registered_units"] += len(observed)
        expected_num = [_norm(u["number"]) for u in truth if u["number"] is not None]
        pdf_rows = [u for u in observed if u["unit_id"] and u["status"] != "MANUAL_UNVERIFIED"]
        expected_pairs = [
            (_norm(u["number"]), _norm(u["type"])) for u in truth if u["number"] and u["type"]
        ]
        suggestions = [
            (_norm(r["number"]), _norm(type_label(r)))
            for r in db.execute(
                """SELECT n.candidate_value AS number,t.candidate_value,t.normalized_label
                   FROM spatial_pairs m JOIN text_candidates n ON n.candidate_id=m.number_id
                   JOIN text_candidates t ON t.candidate_id=m.type_id
                   WHERE m.page_id=? AND m.decision IN ('PROVISIONAL','LABEL_GROUP')""",
                (pid,),
            )
        ]
        audit["pair_suggestion_rows"] += len(suggestions)
        for key, want, have in (
            ("pdf_unit_numbers", expected_num, [_norm(u["unit_id"]) for u in pdf_rows]),
            (
                "unit_types",
                [_norm(u["type"]) for u in truth if u["type"]],
                [_norm(u["unit_type"]) for u in observed if u["unit_type"]],
            ),
            (
                "number_type_pairs",
                expected_pairs,
                [(_norm(u["unit_id"]), _norm(u["unit_type"])) for u in pdf_rows if u["unit_type"]],
            ),
        ):
            comparisons[key][0].extend((pid, x) for x in want)
            comparisons[key][1].extend((pid, x) for x in have)
        comparisons["suggested_pairs"][0].extend((pid, x) for x in expected_pairs)
        comparisons["suggested_pairs"][1].extend((pid, x) for x in suggestions)
        floor_ok = _norm(page["floor_id"]) == _norm(label_page["floor"])
        audit["floor_exact"] += floor_ok
        audit["building_exact"] += _norm(page["building_id"]) == _norm(label_page["building"])
        # A missing register is pending even when the reference page has zero dwellings.
        signed_off = db.execute(
            """SELECT e.action,e.decision FROM review_events e
            JOIN review_packages p USING(package_id) WHERE p.batch_id=? AND e.kind='page'
            AND e.subject_id=? ORDER BY event_id DESC LIMIT 1""",
            (batch, pid),
        ).fetchone()
        if signed_off and signed_off["action"] in ("CONFIRM", "MODIFY", "EXCLUDE"):
            audit["verified_count_pages"] += 1
            audit["count_exact"] += len(observed) == len(truth)
            audit["temp_exact"] += sum(r["temp_id"] is not None for r in observed) == sum(
                u["number"] is None and u["type"] is not None for u in truth
            )
        labels = [(t["kind"], _norm(t["value"]), _box(t["bbox"])) for t in label_page["labels"]]
        labelled_types = {value for kind, value, _ in labels if kind == "UNIT_TYPE"}
        preds = []
        for c in db.execute("SELECT * FROM text_candidates WHERE page_id=?", (pid,)):
            if c["decision_status"] != "REVIEW":
                continue
            audit["candidate_review_rows"] += 1
            available = 0
            sources = json.loads(c["sources"])
            for ref in sources:
                source = db.execute(
                    "SELECT character_sources FROM pdf_text_objects WHERE page_id=? AND text_id=?",
                    (pid, ref["text_id"]),
                ).fetchone()
                if source:
                    span = json.loads(source[0])[ref["start"] : ref["end"]]
                    if (
                        span
                        and [x["id"] for x in span] == ref["char_ids"]
                        and "".join(x["c"] for x in span) == ref["raw"]
                    ):
                        x0, y0, x1, y1 = json.loads(c["source_bbox"])
                        if all(
                            x0 <= x["bbox"][0] <= x["bbox"][2] <= x1
                            and y0 <= x["bbox"][1] <= x["bbox"][3] <= y1
                            for x in span
                        ):
                            available += 1
            audit["traceable_review_rows"] += bool(sources) and available == len(sources)
            for k in ("UNIT_ID", "UNIT_TYPE"):
                if k in json.loads(c["candidate_categories"]):
                    box = json.loads(c["source_bbox"])
                    if box[0] < box[2] and box[1] < box[3]:
                        value = _norm(c["candidate_value"])
                        if k == "UNIT_TYPE" and (printed := _norm(type_label(c))) in labelled_types:
                            value = printed
                        preds.append((k, value, box))
        matches = _match_regions(labels, preds, overlap)
        unmet = [label_page["labels"][i] for i in range(len(labels)) if i not in matches]
        audit["reference_labels"] += len(labels)
        audit["retained_labels"] += len(matches)
        audit["review_reference_labels"] += sum(t["requires_review"] for t in label_page["labels"])
        audit["review_retained_labels"] += sum(
            label_page["labels"][i]["requires_review"] for i in matches
        )
        if not floor_ok or len(observed) != len(truth) or unmet:
            failures.append(
                dict(
                    file_hash=page["file_hash"],
                    file_name=page["file_name"],
                    page_number=page["page_number"],
                    expected_floor=label_page["floor"],
                    detected_floor=page["floor_id"],
                    annotated_units=len(truth),
                    registered_units=len(observed),
                    missing_labels=unmet,
                )
            )
    diagnostics = {name: _multiset(want, have) for name, (want, have) in comparisons.items()}
    suggested_pairs = diagnostics.pop("suggested_pairs")
    trail = audit_history(db, batch, project)
    pending = [
        name
        for name in ("isolated_numeric_false_accepts", "manual_history_retention")
        if trail[name] is None
    ]
    files = db.execute(
        """SELECT count(*),avg(elapsed_seconds) FROM pdf_files WHERE batch_id=?""", (batch,)
    ).fetchone()
    scored = db.execute(
        """SELECT count(*),sum(grade='LOW') FROM review_scores WHERE package_id=(
        SELECT package_id FROM review_packages WHERE batch_id=? ORDER BY exported_at DESC,rowid DESC LIMIT 1)
        AND kind IN ('UNIT_ID','UNIT_TYPE')""",
        (batch,),
    ).fetchone()
    dup = sum(
        n - 1
        for n in Counter(
            u["temp_id"] for units in by_page.values() for u in units if u["temp_id"]
        ).values()
    )
    result = dict(
        batch_id=batch,
        dataset_id=data["dataset_id"],
        annotator=data["annotator"],
        split=data["split"],
        independent_declared=data["split"] == "independent",
        complete_batch_coverage=len(data["pages"]) == len(actual)
        and config["processing_status"] == "COMPLETED",
        acceptance_status="UNVERIFIED",
        registered_output=diagnostics,
        suggested_pairs=suggested_pairs,
        mean_candidate_rows_per_page=_ratio(audit["candidate_review_rows"], audit["pages"]),
        mean_pair_suggestions_per_page=_ratio(audit["pair_suggestion_rows"], audit["pages"]),
        audit=dict(audit),
        floor_accuracy=_ratio(audit["floor_exact"], audit["pages"]),
        building_accuracy=_ratio(audit["building_exact"], audit["pages"]),
        dwelling_count_accuracy=_ratio(audit["count_exact"], audit["verified_count_pages"]),
        temp_count_accuracy=_ratio(audit["temp_exact"], audit["verified_count_pages"]),
        active_temp_duplicate_ids=dup,
        review_candidate_retention=_ratio(
            audit["review_retained_labels"], audit["review_reference_labels"]
        ),
        source_traceability=_ratio(audit["traceable_review_rows"], audit["candidate_review_rows"]),
        low_score_fraction=_ratio(scored[1] or 0, scored[0]),
        metrics_requiring_separate_audit=pending,
        review_trail=trail,
        files_processed=files[0],
        mean_pdf_seconds=files[1],
        failures=failures,
        note="候选保留与登记准确率独立。空分母保留 null。独立性由标注者申报，自动检查已知重叠。",
    )
    output.mkdir(parents=True, exist_ok=True)
    path = output / f"Evaluation_{batch}_{uuid4().hex[:8]}.json"
    with path.open("x", encoding="utf-8") as stream:
        stream.write(encode(result) + "\n")
    return path


def template(db, batch: str, output: Path) -> Path:
    """List source identities without copying machine labels into reference truth."""
    rows = db.execute(
        """SELECT f.file_name, f.file_hash,p.page_number
                         FROM pdf_pages p JOIN pdf_files f USING(file_id)
                         WHERE f.batch_id=? AND f.file_hash IS NOT NULL
                         ORDER BY f.file_name,p.page_number""",
        (batch,),
    ).fetchall()
    if not rows:
        raise ValueError("批次没有可标注页面")
    project = db.execute(
        "SELECT project_label FROM batch_projects WHERE batch_id=?", (batch,)
    ).fetchone()
    known = [
        r[0]
        for r in db.execute("""SELECT DISTINCT f.file_hash FROM pdf_files f
                   JOIN batch_projects p USING(batch_id)
                   WHERE lower(p.project_label) IN ('11145','approved') AND f.file_hash IS NOT NULL
                   ORDER BY f.file_hash""")
    ]
    example = dict(
        schema_version=1,
        dataset_id="",
        annotator="",
        split="development",
        project_label=project[0] if project else None,
        developmental_hash_note="补充项目实际使用过的开发文件哈希及项目，验证集须独立标注。",
        development_projects=["11145", "Approved"],
        development_hashes=known,
        bbox_iou=0.5,
        pages=[
            dict(dict(r), floor=None, building=None, complete=False, units=[], labels=[])
            for r in rows
        ],
    )
    output.mkdir(parents=True, exist_ok=True)
    path = output / f"Annotations_{batch}_{uuid4().hex[:8]}.json"
    with path.open("x", encoding="utf-8") as stream:
        json.dump(example, stream, ensure_ascii=False, indent=2)
    return path
