"""Index documented floor labels within one batch and retain every source page."""

import json
from collections import defaultdict

HEADERS = "楼栋 图示楼层 来源页数 覆盖情况 来源文件及页码"


def rows(db, batch):
    """Coalesce page references, without merging units or selecting a revision."""
    groups = defaultdict(list)
    for r in db.execute(
        """SELECT p.floor_id,p.building_id,p.floor_evidence,f.file_name,p.page_number,
                  f.file_path,p.floor_confidence FROM pdf_pages p JOIN pdf_files f USING(file_id)
           WHERE f.batch_id=? ORDER BY f.file_id,p.page_number""", (batch,)
    ):
        floor, building, payload, name, page, path, confidence = r
        evidence = json.loads(payload or "{}")
        coverage = evidence.get("coverage")
        members = evidence.get("members") or ([floor] if floor is not None else [])
        for member in members:
            ref = f"{path or name} · p{page}"
            if coverage:
                ref += f" · 图示 {coverage}（待核）"
            elif confidence is None:
                ref += " · 待核"
            groups[building, str(member)].append(ref)
    def order(key):
        building, floor = key
        return (building or "", 0 if floor == "G" else 1, int(floor) if floor.isdecimal() else 1000, floor)
    for building, floor in sorted(groups, key=order):
        refs = groups[building, floor]
        status = "多个来源待核" if len(refs) > 1 else "单一来源"
        yield building, floor, len(refs), status, "\n".join(refs)
