"""Conservative topology and spatial hypotheses from native PDF paths."""

import json
import math
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from shapely import STRtree, box, get_parts, union_all
from shapely.geometry import LineString, Point
from shapely.ops import polygonize_full


def load_rules(path: Path) -> dict:
    rules = json.loads(path.read_text(encoding="utf-8-sig"))
    expected = {
        "snap_pt",
        "min_wall_width_pt",
        "min_wall_length_pt",
        "min_region_area_pt2",
        "opening_min_pt",
        "opening_max_pt",
        "max_wall_segments",
        "link_distance_pt",
        "special_floor_codes",
        "sequence_width_by_floor",
        "namespace_building",
    }
    if not isinstance(rules, dict) or rules.keys() != expected:
        raise ValueError("空间配置字段不匹配")
    for key in expected - {"special_floor_codes", "sequence_width_by_floor", "namespace_building"}:
        value = rules[key]
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"无效空间参数 {key}")
    if rules["opening_min_pt"] > rules["opening_max_pt"]:
        raise ValueError("开口宽度范围无效")
    if type(rules["namespace_building"]) is not bool:
        raise ValueError("namespace_building 须为布尔值")
    codes, widths = rules["special_floor_codes"], rules["sequence_width_by_floor"]
    if (
        not isinstance(codes, dict)
        or not isinstance(widths, dict)
        or any(
            k.isdecimal() or not isinstance(v, str) or not re.fullmatch(r"[A-Z][A-Z0-9]*", v)
            for k, v in codes.items()
        )
        or any(type(v) is not int or not 2 <= v <= 6 for v in widths.values())
    ):
        raise ValueError("特殊楼层代码或流水位数无效")
    return rules


def uid(*parts: object) -> str:
    return str(uuid5(NAMESPACE_URL, json.dumps(parts, ensure_ascii=False, separators=(",", ":"))))


@dataclass
class Region:
    key: str
    shape: object
    state: str
    evidence: dict


def _segments(items):
    for item in items:
        if item[0] == "l":
            yield item[1], item[2]
        elif item[0] == "re":
            x0, y0, x1, y1 = item[1]
            corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
            yield from zip(corners, corners[1:])


def topology(page, candidates, cfg: dict) -> tuple[list[Region], list, dict]:
    """Node deduplicated wall candidates and retain uncertain opening evidence."""
    dimension_paths = set()
    for c in candidates:
        dim = c.hints.get("dimension", {})
        if dim.get("marks") == 4 and dim.get("shared_ends"):
            dimension_paths.add(dim["path_id"])
    walls = {}
    arcs = []
    step = cfg["snap_pt"]
    for path in page.get_cdrawings():
        if any(item[0] == "c" for item in path["items"]):
            arcs.append((box(*path["rect"]), path.get("seqno")))
        if (
            path.get("type") == "f"
            or (path.get("width") or 0) + 1e-6 < cfg["min_wall_width_pt"]
            or path.get("seqno") in dimension_paths
        ):
            continue
        for a, b in _segments(path["items"]):
            if math.dist(a, b) < cfg["min_wall_length_pt"]:
                continue
            edge = tuple(sorted(tuple(round(v / step) * step for v in pt) for pt in (a, b)))
            if edge[0] != edge[1]:
                walls.setdefault(edge, set()).add(path.get("seqno"))
            if len(walls) > cfg["max_wall_segments"]:
                return [], [], {"status": "UNRESOLVED", "reason": "墙线数量超过配置上限"}
    sources = [sorted(v) for v in walls.values()]
    lines = [LineString(edge) for edge in walls]
    if not lines:
        return [], [], {"status": "UNRESOLVED", "reason": "缺少可用墙线"}
    network = union_all(lines)
    closed, cuts, dangles, invalid = polygonize_full(list(get_parts(network)))
    regions = {}
    bounds = box(*(page.rect * page.derotation_matrix))
    wall_tree = STRtree(lines)
    openings = []
    # Candidate gaps need dangling endpoints. Only corroborating curves permit
    # a temporary closure, which remains provisional.
    endpoint_edges = defaultdict(list)
    for line in get_parts(network):
        coords = list(line.coords)
        endpoint_edges[coords[0]].append(coords[1])
        endpoint_edges[coords[-1]].append(coords[-2])
    ends = sorted(k for k, links in endpoint_edges.items() if len(links) == 1)
    points = [Point(p) for p in ends]
    end_tree = STRtree(points)
    arc_tree = STRtree([a for a, _ in arcs])
    bridges = []
    for i, point in enumerate(points):
        for j in end_tree.query(point, predicate="dwithin", distance=cfg["opening_max_pt"]):
            if j <= i:
                continue
            other = points[j]
            gap = LineString([point, other])
            if gap.length < cfg["opening_min_pt"]:
                continue
            left, right = ends[i], ends[j]

            def aligned(a, b):
                connected = LineString([a, endpoint_edges[a][0]])
                return connected.distance(Point(b)) >= gap.length - step and (
                    abs(
                        (b[0] - a[0]) * (endpoint_edges[a][0][1] - a[1])
                        - (b[1] - a[1]) * (endpoint_edges[a][0][0] - a[0])
                    )
                    <= step * connected.length
                )

            if not aligned(left, right) or not aligned(right, left):
                continue
            if any(gap.crosses(lines[k]) for k in wall_tree.query(gap)):
                continue
            nearby_arcs = [
                arcs[k][1]
                for k in arc_tree.query(gap)
                if arcs[k][0].length <= cfg["opening_max_pt"] * 8
            ]
            openings.append(
                {
                    "line": [left, right],
                    "curve_paths": nearby_arcs,
                    "hint": "DOOR_SWING" if nearby_arcs else "UNCLASSIFIED_OPENING",
                }
            )
            if nearby_arcs:
                bridges.append(gap)

    def add(polys, state):
        for poly in get_parts(polys):
            if poly.area < cfg["min_region_area_pt2"] or not bounds.covers(poly):
                continue
            key = uid("region", poly.normalize().wkt)
            if key in regions:
                continue
            ids = set()
            for k in wall_tree.query(poly.boundary, predicate="intersects"):
                if poly.boundary.intersection(lines[k]).length > 0:
                    ids.update(sources[k])
            regions[key] = Region(key, poly, state, {"wall_paths": sorted(ids)})

    add(closed, "CLOSED")
    if bridges:
        closed_with_gaps, *_ = polygonize_full(list(get_parts(union_all([network, *bridges]))))
        add(closed_with_gaps, "SEMI_CLOSED")
    info = {
        "status": "PROVISIONAL",
        "wall_segments": len(lines),
        "wall_sources": sources,
        "wall_edges": list(walls),
        "dimension_paths_removed": sorted(dimension_paths),
        "curve_count": len(arcs),
        "openings": openings,
        "dangles": len(get_parts(dangles)),
        "cuts": len(get_parts(cuts)),
        "invalid": len(get_parts(invalid)),
    }
    return sorted(regions.values(), key=lambda r: r.key), lines, info


def save_page(db, page_id, page, candidates, candidate_ids, cfg, usable, match):
    """Record containment and alternatives without interpreting cells as units."""
    from .database_manager import encode

    entries = [
        (i, c) for i, c in zip(candidate_ids, candidates, strict=True) if c.status == "REVIEW"
    ]
    if usable:
        regions, walls, evidence = topology(page, candidates, cfg)
    else:
        regions, walls, evidence = (
            [],
            [],
            {"status": "UNRESOLVED", "reason": "文本层待复核或不可用"},
        )
    db.execute("INSERT INTO spatial_pages VALUES (?,?)", (page_id, encode(evidence)))
    for r in regions:
        db.execute(
            "INSERT INTO spatial_regions VALUES (?,?,?,?,?)",
            (page_id, r.key, r.state, r.shape.wkt, encode(r.evidence)),
        )
    region_index = STRtree([r.shape for r in regions])
    assignment = {}
    for i, c in entries:
        label_box = box(*c.box)
        covered = [regions[j] for j in region_index.query(label_box, predicate="within")]
        if len(covered) == 1:
            key, status = covered[0].key, "INSIDE"
        elif len(covered) > 1:
            key, status = None, "AMBIGUOUS"
        else:
            key = None
            status = (
                "BOUNDARY"
                if len(region_index.query(label_box, predicate="intersects"))
                else "OUTSIDE"
            )
        assignment[i] = key
        db.execute("INSERT INTO spatial_labels VALUES (?,?,?,?)", (page_id, i, key, status))
    if not match:
        return
    from .unit_matcher import save_pairs

    save_pairs(db, page_id, entries, assignment, regions, walls, cfg)


def flag_repeated_sheets(db, batch):
    """Retain same-floor and cross-sheet overlap as review hazards."""
    from .database_manager import encode

    groups = defaultdict(list)
    for r in db.execute(
        """SELECT p.page_id,p.floor_id,p.building_id,f.file_id,s.evidence
                           FROM spatial_pages s JOIN pdf_pages p USING(page_id)
                           JOIN pdf_files f USING(file_id)
                           WHERE f.batch_id=? AND p.floor_id IS NOT NULL""",
        (batch,),
    ):
        groups[r["floor_id"]].append(r)
    for group in groups.values():
        for page in group:
            peers = [
                other["page_id"]
                for other in group
                if other["file_id"] != page["file_id"]
                and (
                    not other["building_id"]
                    or not page["building_id"]
                    or other["building_id"] == page["building_id"]
                )
            ]
            if peers:
                evidence = json.loads(page["evidence"])
                evidence["possible_same_floor_duplicates"] = peers
                db.execute(
                    "UPDATE spatial_pages SET evidence=? WHERE page_id=?",
                    (encode(evidence), page["page_id"]),
                )
                db.execute(
                    """UPDATE spatial_pairs SET decision=CASE WHEN decision='MANUAL_REVIEW'
                                       THEN decision ELSE 'UNRESOLVED' END,
                                 evidence=json_set(evidence, '$.same_floor_overlap', json(?))
                              WHERE page_id=? AND decision IN ('PROVISIONAL','LABEL_GROUP','MANUAL_REVIEW')""",
                    (encode(peers), page["page_id"]),
                )
