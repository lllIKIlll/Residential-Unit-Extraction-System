"""Show explicit apartment numbers on floor plans when a type is missing."""

import re
from collections import defaultdict

from .floor_detector import plan_title_floor

UNIT_NUMBER = re.compile(r"[A-Z0-9]+(?:[./-][A-Z0-9]+)*", re.I)
SECONDARY_PLAN = re.compile(
    r"\b(?:CONCRETE SET[ -]?OUT|WALL SET[ -]?OUT|WALL TYPE|REFLECTED CEILING|"
    r"FLOOR FINISHES|FIRE RATING|HYDRAULIC|SECTION|ELEVATIONS?|DETAILS?|SCHEDULE|"
    r"GENERAL NOTES|COVER SHEET|GRID SET[ -]?OUT)\b",
    re.I,
)


def unit_scope(page, number):
    """Use full plan titles, excluding unnamed/conflicting and secondary views."""
    if SECONDARY_PLAN.search(page["file_name"]) or not (
        UNIT_NUMBER.fullmatch(number) and any(ch.isdigit() for ch in number)
    ):
        return None
    evidence = page["floor_evidence"]
    titles = plan_title_floor(evidence.get("lines", {}))
    if len(titles) != 1 or evidence.get("coverage"):
        return None
    floor = next(iter(titles))
    if page["floor_id"] not in (None, floor):
        return None
    if page["floor_id"] is not None and page.get("floor_confidence") is None:
        return None
    return page["building_id"], floor, number.casefold()


def rows(labels, pages, paired=()):
    """Coalesce exact numbered labels on full plans and keep all source references."""
    groups = defaultdict(list)
    for page_id, number in labels:
        page = pages.get(page_id)
        if not page:
            continue
        key = unit_scope(page, number)
        if key is not None and key not in paired:
            groups[key].append((page, number))
    for group in groups.values():
        _, number = min(group, key=lambda item: (item[0]["file_name"], item[0]["page_number"]))
        locations = sorted({(item["file_name"], item["page_number"]) for item, _ in group})
        references = "、".join(f"{name} 第 {page_number} 页" for name, page_number in locations)
        yield number, None, f"仅识别到住宅号，房型待核 · {references}"
