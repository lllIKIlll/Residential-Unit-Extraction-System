"""Read explicit floor prefixes in native room tags, preserving suite suffixes."""

import re

ROOM_TAG = re.compile(r"(?P<prefix>\d{1,3}(?:\s*[-–,]\s*\d{1,3})*)\.(?P<suffix>\d{2}[A-Z]?)", re.I)

ROOM_LABEL = re.compile(r"RM\s+\d+[A-Z]?(?:\s+\([A-Z0-9]+\))?", re.I)


def covered_numbers(number, members):
    """Intersect a printed list or range with the drawing's floor list."""
    tag = ROOM_TAG.fullmatch(number)
    if not tag or not re.search(r"[-–,]", tag["prefix"]):
        return []
    floors = set()
    for item in tag["prefix"].split(","):
        ends = re.split(r"[-–]", item)
        if len(ends) > 2 or int(ends[-1]) < int(ends[0]):
            return []
        floors.update(range(int(ends[0]), int(ends[-1]) + 1))
    width = len(re.match(r"\d+", tag["prefix"])[0]) if tag["prefix"].startswith("0") else 0
    return [(n, f'{n:0{width}d}.{tag["suffix"]}') for n in members if n in floors]
