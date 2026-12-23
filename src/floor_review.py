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

SECONDARY_PLAN = re.compile(
    r"\b(?:CONCRETE SET[ -]?OUT|WALL SET[ -]?OUT|WALL TYPE|REFLECTED CEILING|"
    r"FLOOR FINISHES|FIRE RATING|HYDRAULIC|SECTION|ELEVATIONS?|DETAILS?|SCHEDULE|"
    r"GENERAL NOTES|COVER SHEET|GRID SET[ -]?OUT|FURNITURE MOVEMENT)\b",
    re.I,
)



def is_secondary_plan(page):
    """Identify drawing types that typically repeat annotations from floor plans."""
    return bool(SECONDARY_PLAN.search(page["file_name"].replace("_", " ")))


def revision_groups(pages):
    """Group comparable versions by drawing scope, keeping unknown scopes separate."""
    groups = defaultdict(list)
    for page in pages:
        match = REVISION_NAME.fullmatch(Path(page["file_name"]).stem)
        if match and page["floor_id"] is not None:
            key = (page["building_id"], page["floor_id"], match["drawing"].upper())
            groups[key].append((page, match["revision"].upper(), match["version"]))
    return groups


def revision_keys(group):
    """Only compare revisions in one naming system on unambiguous source floors."""
    letters = all(revision.isalpha() for _, revision, _ in group)
    numbers = all(revision.isdecimal() for _, revision, _ in group)
    if not (letters or numbers) or any(page.get("floor_confidence") is None for page, _, _ in group):
        return None
    return [(revision if letters else int(revision), int(version or 0))
            for _, revision, version in group]


def sheets(pages):
    """Use page and filename evidence to prepare review rows."""
    pages = list(pages)
    single = defaultdict(list)
    ranges = []
    for page in pages:
        evidence = page["floor_evidence"] or {}
        if evidence.get("coverage"):
            ranges.append(page)
        if page["floor_id"] is not None and page.get("floor_confidence") is not None:
            single[page["building_id"], page["floor_id"]].append(page)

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
    for (building, floor, drawing), group in revision_groups(pages).items():
        if len(group) < 2:
            continue
        keys = revision_keys(group)
        preferred = max(keys) if keys else None
        counts = Counter(keys or ())
        for (page, revision, version), key in zip(group, keys or [None] * len(group), strict=True):
            if keys is None or counts[preferred] > 1:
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


def pages(db, batch):
    """Read page metadata for the current project batch."""
    for row in db.execute("""
        SELECT p.page_id,p.floor_id,p.building_id,p.floor_confidence,p.floor_evidence,
               p.review_reasons,f.file_id,f.file_name,f.file_hash,p.page_number,
               EXISTS(SELECT 1 FROM pdf_text_objects t WHERE t.page_id=p.page_id AND t.visible=1
                   AND upper(t.normalized_text) IN ('GENERAL NOTES AND LEGENDS','COVER SHEET')
               ) AS non_plan_title,
               (SELECT count(*) FROM spatial_pairs m WHERE m.page_id=p.page_id
                AND m.decision IN ('PROVISIONAL','LABEL_GROUP')) AS pair_suggestions
        FROM pdf_pages p JOIN pdf_files f USING(file_id)
        WHERE f.batch_id=? ORDER BY f.file_id,p.page_number
    """, (batch,)):
        page = dict(row)
        for name, default in (("floor_evidence", "{}"), ("review_reasons", "[]")):
            page[name] = json.loads(page[name] or default)
        yield page


def load(db, batch):
    """Review sheets count paired suggestions on the physical source page."""
    return sheets(pages(db, batch))
