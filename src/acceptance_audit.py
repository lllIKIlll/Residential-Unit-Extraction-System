"""Audit the append-only review trail independently from annotation matching."""

import json


def audit(db, batch: str, project: str) -> dict:
    """Compare accepted input rows with stored events, keeping an empty audit undefined."""
    wanted = kept = 0
    missing = []
    for package, payload in db.execute(
        """SELECT i.package_id,i.payload FROM review_imports i
                    JOIN review_packages p USING(package_id) WHERE p.batch_id=?""",
        (batch,),
    ):
        data = json.loads(payload)
        for kind, key in (("candidate", "复核ID"), ("page", "页面ID")):
            for row in data.get(kind, []):
                wanted += 1
                stored = db.execute(
                    """SELECT original,decision FROM review_events WHERE package_id=?
                    AND kind=? AND subject_id=? AND action=? AND reviewer=? AND reason=?
                    AND length(reviewed_at)>0""",
                    (
                        package,
                        kind,
                        row[key],
                        row["人工决定"],
                        row["复核人员"].strip(),
                        row["复核理由"].strip(),
                    ),
                ).fetchone()
                if (
                    stored
                    and isinstance(json.loads(stored[0]), dict)
                    and isinstance(json.loads(stored[1]), dict)
                ):
                    kept += 1
                else:
                    missing.append(dict(package_id=package, kind=kind, subject_id=row[key]))
    for decision_id, payload in db.execute(
        "SELECT decision_id,payload FROM dwelling_imports WHERE project=?", (project,)
    ):
        data = json.loads(payload)
        if data["batch_id"] != batch:
            continue
        review = data["decisions"]
        for item in review["decisions"]:
            wanted += 1
            floor = item["floor"].strip().upper()
            if floor.isascii() and floor.isdecimal():
                floor = str(int(floor))
            stored = db.execute(
                """
                SELECT e.evidence FROM dwelling_events e JOIN dwelling_registry d USING(dwelling_id)
                WHERE d.project=? AND d.building=? AND d.floor=? AND d.space_key=?
                AND e.batch_id=? AND e.revision=? AND e.action=? AND length(e.recorded_at)>0
            """,
                (
                    project,
                    item["building"].strip().upper(),
                    floor,
                    item["space_key"].strip(),
                    batch,
                    item["revision"] + 1,
                    item["action"],
                ),
            ).fetchone()
            evidence = json.loads(stored[0]) if stored else {}
            if (
                evidence.get("decision_id") == decision_id
                and evidence.get("note") == item["note"].strip()
                and evidence.get("reviewer") == review["reviewer"].strip()
            ):
                kept += 1
            else:
                missing.append(
                    dict(
                        decision_id=decision_id,
                        space_key=item["space_key"],
                        revision=item["revision"] + 1,
                    )
                )
    isolated = []
    numeric = 0
    for row in db.execute(
        """
        SELECT e.dwelling_id,e.revision,e.evidence,e.unit_id,c.candidate_type,c.details
        FROM dwelling_events e
        LEFT JOIN text_candidates c ON c.candidate_id=json_extract(e.evidence,'$.number_candidate')
        WHERE e.batch_id=? AND e.action='confirm' AND e.unit_id IS NOT NULL
    """,
        (batch,),
    ):
        if not row["unit_id"].isdecimal():
            continue
        numeric += 1
        evidence = json.loads(row["evidence"])
        hints = json.loads(row["details"] or "{}")
        if (
            not evidence.get("reviewer")
            and row["candidate_type"] != "UNIT_ID"
            and not hints.get("neighbors")
            and not hints.get("residential_context")
        ):
            isolated.append(dict(dwelling_id=row["dwelling_id"], revision=row["revision"]))
    return dict(
        numeric_registrations_checked=numeric,
        isolated_numeric_false_accepts=len(isolated) if numeric else None,
        suspected_isolated_accepts=isolated,
        expected_history_events=wanted,
        retained_history_events=kept,
        manual_history_retention=kept / wanted if wanted else None,
        missing_history_events=missing,
        method="对照 SQLite 留存的导入决定与事件记录。未登记或未导入时分母为零。",
    )
