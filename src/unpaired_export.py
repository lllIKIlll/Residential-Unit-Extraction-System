"""Show explicit apartment numbers on floor plans when a type is missing."""

import re
from collections import defaultdict

from .floor_detector import plan_title_floor
from .floor_review import is_secondary_plan
from .room_number import ROOM_LABEL

UNIT_NUMBER = re.compile(r"[A-Z0-9]+(?:[./-][A-Z0-9]+)*", re.I)


def unit_scope(page, number):
    """Use full plan titles, excluding unnamed/conflicting and secondary views."""
    if is_secondary_plan(page) or not (
        (UNIT_NUMBER.fullmatch(number) and any(ch.isdigit() for ch in number))
        or ROOM_LABEL.fullmatch(number)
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
    for (_, floor, _), group in groups.items():
        _, number = min(group, key=lambda item: (item[0]["file_name"], item[0]["page_number"]))
        locations = sorted({(item["file_name"], item["page_number"]) for item, _ in group})
        references = "、".join(f"{name} 第 {page_number} 页" for name, page_number in locations)
        yield number, None, f"仅识别到住宅号，房型待核 · {references}", floor
