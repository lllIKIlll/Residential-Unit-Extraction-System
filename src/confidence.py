"""Bounded evidence scores for review triage. Business decisions are external."""

import json
from pathlib import Path

from .database_manager import encode

DEFAULT = Path(__file__).resolve().parents[1] / "config/confidence_rules.json"


SCREEN_WEIGHTS = dict(peripheral=-10, interior=8, large_font=-12, normal_font=7,
                      address=-35, room_type=40)


def load(path: Path) -> dict:
    rules = json.loads(path.read_text(encoding="utf-8-sig"))
    defaults = json.loads(DEFAULT.read_text(encoding="utf-8"))
    if (
        set(rules) != set(defaults)
        or any(type(rules[k]) is not int for k in ("high", "medium"))
        or not 0 < rules["medium"] < rules["high"] <= 100
        or set(rules["weights"]) != set(defaults["weights"])
        or any(
            type(v) is not int or not -100 <= v <= 100 or (v < 0) != (defaults["weights"][k] < 0)
            for k, v in rules["weights"].items()
        )
    ):
        raise ValueError("置信度配置无效")
    return rules


def score(rules: dict, signals: list[str], blockers: list[str] = ()) -> tuple:
    weights = SCREEN_WEIGHTS | rules["weights"]
    applied = {key: weights[key] for key in signals}
    value = max(0, min(100, sum(applied.values())))
    if blockers:
        value = min(value, rules["medium"] - 1)
    grade = "HIGH" if value >= rules["high"] else "MEDIUM" if value >= rules["medium"] else "LOW"
    return value, grade, {"weights": applied, "blockers": list(blockers)}


def candidate(row, role: str, rules: dict) -> tuple:
    tags = set(json.loads(row["candidate_categories"]))
    hints = json.loads(row["details"])
    signals, blockers = [], []
    screen = hints.get("candidate_screen")
    if screen:
        signals.extend(("peripheral" if screen["peripheral"] else "interior",
                        "large_font" if screen["large_font"] else "normal_font"))
        if screen["address"]:
            signals.append("address")
        if role == "UNIT_TYPE" and screen["room_type"]:
            signals.append("room_type")
    if row["candidate_type"] == role:
        signals.append("explicit")
    if any(ch.isdigit() for ch in row["candidate_value"]):
        signals.append("format")
    neighbors = [n for n in hints.get("neighbors", []) if n["role"] == role]
    if neighbors:
        signals.append("adjacency")
    if any(n.get("repeat_count", 0) >= 3 for n in neighbors):
        signals.append("repetition")
    if role == "UNIT_ID" and hints.get("residential_context"):
        signals.append("descriptor")
    if row["assignment"] == "INSIDE":
        signals.append("inside")
        if row["boundary_status"] == "CLOSED":
            signals.append("closed")
    for risk in ("dimension", "door_window", "axis", "legend"):
        if risk.upper() in tags:
            signals.append(risk)
            if risk != "dimension" or hints.get("dimension", {}).get("marks", 0) >= 3:
                blockers.append(risk)
    if row["text_layer_status"] != "VECTOR_TEXT_USABLE":
        blockers.append("文本层待核")
    if row["assignment"] in ("AMBIGUOUS", "BOUNDARY"):
        blockers.append("空间归属冲突")
    if (
        row["candidate_value"].isdecimal()
        and row["candidate_type"] != role
        and not (neighbors or (role == "UNIT_ID" and hints.get("residential_context")))
    ):
        blockers.append("裸数字缺少住宅语义")
    if len(neighbors) > 1 or "OTHER" in tags:
        blockers.append("语义歧义")
    return score(rules, signals, blockers)


def role_scores(row, rules):
    scores = {}
    if row["decision_status"] == "REVIEW":
        for role, flag in (("UNIT_ID", "is_unit_candidate"), ("UNIT_TYPE", "is_type_candidate")):
            if row[flag]:
                value, grade, evidence = candidate(row, role, rules)
                scores[role] = dict(score=value, grade=grade, evidence=evidence)
    return scores


def best_score(scores):
    return max(scores.values(), key=lambda result: result["score"], default={})


def save_page_scores(db, page_id, rules):
    """Store the strongest supported role grade after spatial processing."""
    candidates = db.execute(
        """SELECT c.*,p.text_layer_status,l.assignment,s.boundary_status
           FROM text_candidates c JOIN pdf_pages p USING(page_id)
           LEFT JOIN spatial_labels l USING(candidate_id,page_id)
           LEFT JOIN spatial_regions s ON s.page_id=p.page_id AND s.region_key=l.region_key
           WHERE c.page_id=? AND c.decision_status='REVIEW'""", (page_id,)
    )
    updates = []
    grades = {}
    for row in candidates:
        by_role = role_scores(row, rules)
        best = best_score(by_role)
        grades[row["candidate_id"]] = by_role
        updates.append((best.get("score"), best.get("grade"), row["candidate_id"]))
    db.executemany(
        "UPDATE text_candidates SET confidence_score=?,confidence_level=? WHERE candidate_id=?", updates
    )


    for pair in db.execute(
        """SELECT m.*, n.region_key AS number_region,t.region_key AS type_region,
                  s.boundary_status
           FROM spatial_pairs m
           JOIN spatial_labels n ON n.candidate_id=m.number_id
           JOIN spatial_labels t ON t.candidate_id=m.type_id
           LEFT JOIN spatial_regions s ON s.page_id=m.page_id AND s.region_key=n.region_key
           WHERE m.page_id=? AND m.decision IN ('PROVISIONAL','LABEL_GROUP')""", (page_id,)
    ).fetchall():
        evidence = json.loads(pair["evidence"])
        reasons = ["房号与显式房型跨文字块对齐"] if evidence.get("cross_block_room_label") else []
        for role, cid, label in (
            ("UNIT_ID", pair["number_id"], "住宅号"), ("UNIT_TYPE", pair["type_id"], "房型"),
        ):
            if grades.get(cid, {}).get(role, {}).get("grade", "LOW") == "LOW":
                reasons.append(f"{label}置信度低")
        if pair["number_region"] != pair["type_region"] or pair["boundary_status"] != "CLOSED":
            reasons.append("缺同一闭合空间证据")
        if reasons:
            evidence["manual_review_reasons"] = reasons
            db.execute(
                """UPDATE spatial_pairs SET decision='MANUAL_REVIEW',evidence=?
                   WHERE page_id=? AND number_id=? AND type_id=?""",
                (encode(evidence), page_id, pair["number_id"], pair["type_id"]),
            )


def score_batch(db, batch, package, rules):
    def put(kind, ref, result):
        n, grade, evidence = result
        db.execute(
            "INSERT INTO review_scores VALUES (?,?,?,?,?,?)",
            (package, kind, str(ref), n, grade, encode(evidence)),
        )

    for r in db.execute(
        """
        SELECT c.*, p.text_layer_status, l.assignment, s.boundary_status
        FROM text_candidates c JOIN pdf_pages p USING(page_id) JOIN pdf_files f USING(file_id)
        LEFT JOIN spatial_labels l USING(candidate_id,page_id)
        LEFT JOIN spatial_regions s ON s.page_id=p.page_id AND s.region_key=l.region_key
        WHERE f.batch_id=? AND c.decision_status='REVIEW'""",
        (batch,),
    ):
        for role, flag in (("UNIT_ID", "is_unit_candidate"), ("UNIT_TYPE", "is_type_candidate")):
            if r[flag]:
                put(role, r["candidate_id"], candidate(r, role, rules))
    for r in db.execute(
        """SELECT p.* FROM pdf_pages p JOIN pdf_files f USING(file_id)
                           WHERE f.batch_id=?""",
        (batch,),
    ):
        signals = {"PDF_TITLE": ["floor_title"], "FILENAME": ["floor_filename"]}.get(
            r["floor_source"], []
        )
        blockers = [
            reason for reason in json.loads(r["review_reasons"] or "[]") if "楼栋" not in reason
        ]
        if not r["floor_id"]:
            blockers.append("楼层未定")
        put("FLOOR", r["page_id"], score(rules, signals, blockers))
    for r in db.execute(
        """
        SELECT s.*, EXISTS(SELECT 1 FROM spatial_labels l WHERE l.page_id=s.page_id
                AND l.region_key=s.region_key) AS has_label
        FROM spatial_regions s JOIN pdf_pages p USING(page_id) JOIN pdf_files f USING(file_id)
        WHERE f.batch_id=?""",
        (batch,),
    ):
        signals = ["space_closed" if r["boundary_status"] == "CLOSED" else "space_partial"]
        if r["has_label"]:
            signals.append("space_label")
        put(
            "SPACE_COUNT",
            f"{r['page_id']}:{r['region_key']}",
            score(rules, signals, ["区域用途及住宅数量待人工确认"]),
        )
    for r in db.execute(
        """SELECT m.* FROM spatial_pairs m JOIN pdf_pages p USING(page_id)
                           JOIN pdf_files f USING(file_id) WHERE f.batch_id=?""",
        (batch,),
    ):
        e = json.loads(r["evidence"])
        signals = [
            v
            for k, v in (
                ("same_region", "pair_same_region"),
                ("source_neighbor", "pair_neighbor"),
                ("same_block", "pair_same_block"),
            )
            if e.get(k)
        ]
        blockers = []
        if r["decision"] == "PROVISIONAL":
            signals.append("pair_provisional")
        else:
            blockers.extend(e.get("manual_review_reasons") or [r["decision"]])
        put("PAIR", f"{r['number_id']}:{r['type_id']}", score(rules, signals, blockers))
