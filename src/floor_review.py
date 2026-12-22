"""Review typical floor coverage and competing drawing revisions."""

import json
import re
from collections import Counter, defaultdict
from pathlib import Path

RANGE_HEADERS = "楼栋 范围 图示楼层 来源文件 页码 来源页配对建议数（非本层户数） 本层独立图纸 复核事项"
REVISION_HEADERS = "楼栋 楼层 图号 修订 文件版本 来源文件 页码 比较结果 文件哈希"
REVISION_NAME = re.compile(
    r"(?P<drawing>[A-Z0-9]+(?:[-_][A-Z0-9]+)+)\s+\((?P<revision>[A-Z]|\d+)\)"
    r"(?:\s+V(?P<version>\d+))?", re.I
)


def sheets(pages):
    """Use page and filename evidence to prepare review rows."""
    single = defaultdict(list)
    revisions = defaultdict(list)
    ranges = []
    for page in pages:
        evidence = page["floor_evidence"] or {}
        if evidence.get("coverage"):
            ranges.append(page)
        if page["floor_id"] is None:
            continue
        floor_key = (page["building_id"], page["floor_id"])
        if page.get("floor_confidence") is not None:
            single[floor_key].append(page)
        match = REVISION_NAME.fullmatch(Path(page["file_name"]).stem)
        if match:
            drawing = match["drawing"].upper()
            revisions[*floor_key, drawing].append((page, match["revision"].upper(), match["version"]))

    range_rows = []
    for page in ranges:
        evidence = page["floor_evidence"]
        building = page["building_id"]
        for floor in evidence["members"]:
            other = single[building, str(floor)]
            if other:
                action = "核对单层图与范围图的逐户标注"
                if building is None:
                    action += "，先确认楼栋"
            else:
                action = "待补本层逐户编号及房型来源"
            range_rows.append((
                building, evidence["coverage"], str(floor), page["file_name"], page["page_number"],
                page.get("pair_suggestions"),
                "\n".join(f'{s["file_name"]} · p{s["page_number"]}' for s in other), action,
            ))

    revision_rows = []
    for (building, floor, drawing), group in revisions.items():
        if len(group) < 2:
            continue
        letters = all(revision.isalpha() for _, revision, _ in group)
        numbers = all(revision.isdecimal() for _, revision, _ in group)
        ordered = ((letters or numbers) and all(
            page.get("floor_confidence") is not None for page, _, _ in group
        ))
        keys = [((revision if letters else int(revision)) if ordered else None, int(version or 0))
                for _, revision, version in group]
        counts = Counter(keys)
        preferred = max(keys) if ordered else None
        for (page, revision, version), key in zip(group, keys, strict=True):
            if not ordered or counts[preferred] > 1:
                result = "修订优先顺序待核"
            elif key == preferred:
                result = "较新修订候选，待人工确认"
            else:
                result = "较早修订，保留供比较"
            if building is None:
                result += "，楼栋待核"
            revision_rows.append((building, floor, drawing, revision, version, page["file_name"],
                                  page["page_number"], result, page.get("file_hash")))
    return range_rows, revision_rows


def load(db, batch):
    """Read one batch, with suggestions counted on the physical source page."""
    pages = []
    for row in db.execute("""
        SELECT p.floor_id,p.building_id,p.floor_confidence,p.floor_evidence,
               f.file_name,f.file_hash,p.page_number,
               (SELECT count(*) FROM spatial_pairs m WHERE m.page_id=p.page_id
                AND m.decision IN ('PROVISIONAL','LABEL_GROUP')) AS pair_suggestions
        FROM pdf_pages p JOIN pdf_files f USING(file_id)
        WHERE f.batch_id=? ORDER BY f.file_id,p.page_number
    """, (batch,)):
        page = dict(row)
        page["floor_evidence"] = json.loads(page["floor_evidence"] or "{}")
        pages.append(page)
    return sheets(pages)
