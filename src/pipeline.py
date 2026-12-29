"""Batch orchestration with immutable file versions and isolated failures."""

import logging
import sqlite3
from collections import defaultdict
from dataclasses import asdict, replace
from pathlib import Path
from time import perf_counter

import pymupdf as fitz

from . import candidate_detector, candidate_store, dimension_analyzer, noise_filter
from . import apartment_legend, confidence, native_room_tags, spatial
from .database_manager import encode, now, save_page, savepoint
from .file_manager import digest, discover
from .floor_detector import detect
from .models import Assessment, Location, Settings, Status
from .pdf_validator import MAX_CANDIDATE_IMAGE_COVERAGE, aggregate, assess
from .text_extractor import extract, visible_lines


def _metadata(lines: dict[str, str], paths: list[Path], settings: Settings) -> Location:
    location = detect(lines, paths[0], settings)
    if len(paths) == 1:
        return location
    names = [detect({}, path, settings).evidence["filename"] for path in paths]
    location.evidence["all_filenames"] = names
    if location.evidence.get("coverage_source") == "FILENAME":
        scopes = {name["coverage"] for name in names if name["coverage"] or name["floors"] or name["multi"]}
        if len(scopes) > 1:
            for key in ("coverage", "members", "coverage_source"):
                location.evidence.pop(key, None)
    for key in ("floors", "buildings"):
        values = {v for name in names for v in name[key]}
        if len(values) > 1 or (key == "floors" and any(n["multi"] for n in names)):
            location.issues.append("同内容文件名存在多义楼层或楼栋，需复核")
            if key == "floors":
                location = replace(location, confidence=None)
                if location.source == "FILENAME":
                    location = replace(location, floor=None, source=None)
            elif not any(v["buildings"] for v in location.evidence["lines"].values()):
                location = replace(location, building=None)
    return location


class Batch:
    """Write one complete transaction per distinct content hash."""

    def __init__(
        self,
        db: sqlite3.Connection,
        batch_id: str,
        settings: Settings,
        logger: logging.Logger,
        rules: dict | None = None,
    ):
        self.rules = rules
        self.candidate_scoring = confidence.load(confidence.DEFAULT) if rules else None
        self.db = db
        self.id = batch_id
        self.settings = settings
        self.logger = logger
        self.errors = 0

    def event(
        self,
        action: str,
        result: str,
        message: str,
        file_id: int | None = None,
        page_id: int | None = None,
    ) -> None:
        record = dict(
            batch_id=self.id,
            file_id=file_id,
            page_id=page_id,
            module_name=__name__,
            action=action,
            result=result,
            message=message,
            created_at=now(),
        )
        self.db.execute(
            """
            INSERT INTO processing_logs (batch_id,file_id,page_id,module_name,action,result,message,created_at)
            VALUES (:batch_id,:file_id,:page_id,:module_name,:action,:result,:message,:created_at)
        """,
            record,
        )
        self.logger.log(logging.ERROR if result == Status.ERROR else logging.INFO, encode(record))

    def process(self, source: Path, command: str, project: str | None = None) -> None:
        """Group identical inputs, including names with different extensions."""
        with self.db:
            self.db.execute(
                """
                INSERT INTO processing_batches (batch_id,command,input_path,started_at,settings,processing_status)
                VALUES (?,?,?,?,?,'RUNNING')
            """,
                (
                    self.id,
                    command,
                    str(source.resolve()),
                    now(),
                    encode(
                        dict(
                            settings=asdict(self.settings),
                            pymupdf=fitz.VersionBind,
                            recognition=self.rules,
                            candidate_scoring=self.candidate_scoring,
                            spatial=getattr(self, "geometry", None),
                        )
                    ),
                ),
            )
            if project:
                self.db.execute(
                    "INSERT INTO batch_projects (batch_id,project_label) VALUES (?,?)",
                    (self.id, project),
                )
        self.analyze = command in ("analyze", "geometry", "match")
        self.match = command in ("analyze", "match")
        files = discover(source)
        if not files:
            raise ValueError(f"未找到 PDF 文件 {source}")
        groups = defaultdict(list)
        for path in files:
            try:
                groups[digest(path)].append(path)
            except OSError as exc:
                self.process_file([path], None, f"{type(exc).__name__}: {exc}")
        for key, paths in groups.items():
            self.process_file(paths, key)
        if getattr(self, "geometry", None):
            with self.db:
                spatial.flag_repeated_sheets(self.db, self.id)

    def process_file(
        self, paths: list[Path], key: str | None, read_error: str | None = None
    ) -> None:
        start = perf_counter()
        path = paths[0]
        with self.db:
            file_id = self.db.execute(
                """
                INSERT INTO pdf_files (batch_id,file_name,file_path,file_hash,
                    text_layer_status,processing_status,processed_at)
                VALUES (?,?,?,?,'PROCESSING_ERROR','RUNNING',?)
            """,
                (self.id, path.name, str(path), key, now()),
            ).lastrowid
            self.db.executemany(
                "INSERT INTO file_aliases VALUES (?,?)", ((file_id, str(p)) for p in paths[1:])
            )
            outcomes, failures = [], []
            size = count = None
            try:
                if read_error:
                    raise OSError(read_error)
                size = path.stat().st_size
                # MuPDF reads from disk. Do not retain the entire PDF in a bytes object.
                # If the second streaming hash differs, discard the whole file's pages.
                with savepoint(self.db):
                    with fitz.open(path) as doc:
                        if not doc.is_pdf or doc.needs_pass or not doc.page_count:
                            raise ValueError("非 PDF、需要密码或无页面")
                        count = doc.page_count
                        for index in range(count):
                            status, error = self._page(doc, index, paths, file_id)
                            outcomes.append(status)
                            if error:
                                failures.append(f"p{index + 1}: {error}")
                    if digest(path) != key:
                        raise ValueError("文件在扫描后发生变化，请重新处理")
            except Exception as exc:
                count = None
                failures.append(f"{type(exc).__name__}: {exc}")
                outcomes = [Status.ERROR]
            status = aggregate(outcomes)
            if failures:
                self.errors += 1
            state = "DONE"
            if failures:
                state = (
                    "PARTIAL_ERROR"
                    if any(s != Status.ERROR for s in outcomes)
                    else "PROCESSING_ERROR"
                )
            error = "\n".join(failures) or None
            self.db.execute(
                """
                UPDATE pdf_files SET file_size=?,page_count=?,text_layer_status=?,
                    processing_status=?,processed_at=?,error_message=?,elapsed_seconds=? WHERE file_id=?
            """,
                (size, count, status, state, now(), error, perf_counter() - start, file_id),
            )
            self.event(
                "file",
                Status.ERROR if failures else status,
                encode(dict(path=str(path), duplicates=len(paths) - 1, error=error)),
                file_id,
            )

    def _page(
        self, doc: fitz.Document, index: int, paths: list[Path], file_id: int
    ) -> tuple[Status, str | None]:
        """Keep native text even if the supplemental page diagnostics fail."""
        error = None
        try:
            with savepoint(self.db):
                page = doc[index]
                objects = extract(page)
                lines = visible_lines(objects)
                location = _metadata(lines, paths, self.settings)
                try:
                    check = assess(page, objects, lines, location, self.settings)
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}"
                    check = Assessment(Status.ERROR, [error], {})
                room_tags = {}
                coverage = check.metrics.get("image_coverage", 0)
                limit = MAX_CANDIDATE_IMAGE_COVERAGE
                over_image_limit = self.analyze and check.metrics.get("image_filter_applied", False)
                if (self.match and check.status in (Status.USABLE, Status.REVIEW)
                        and check.metrics.get("raw_image_coverage", 0) > limit):
                    room_tags = native_room_tags.describe(objects, lines, location, page.rotation)
                    if room_tags:
                        check.metrics["image_backed_room_tags"] = len(room_tags)
                if over_image_limit:
                    check.metrics["candidate_text_excluded"] = not room_tags
                    if room_tags:
                        check.reasons.append(f"有效图片覆盖率超过 {limit:.0%}，仅保留有重复布局证据的原生房号与房型待核")
                    else:
                        check.reasons.append(f"有效图片覆盖率超过 {limit:.0%}，排除本页住宅候选文字")
                page_id = save_page(self.db, file_id, page, objects, location, check)
                if self.rules and not error:
                    try:
                        with savepoint(self.db):
                            ids = self.db.execute(
                                """
                                SELECT text_id FROM pdf_text_objects WHERE page_id=? ORDER BY text_id
                            """,
                                (page_id,),
                            )
                            items = list(zip((r[0] for r in ids), objects, strict=True))
                            assessment = replace(check, status=Status.USABLE) if over_image_limit else check
                            guest_floors = {
                                entry["ffe_floor_code"] for entry in location.evidence.get("lines", {}).values()
                                if entry.get("ffe_floor_code") and entry["floors"] == [location.floor]
                            }
                            guest_floor = next(iter(guest_floors)) if (
                                len(guest_floors) == 1 and location.confidence is not None
                            ) else None
                            candidates = candidate_detector.detect(
                                items, assessment, self.rules, guest_floor=guest_floor
                            )
                            if self.analyze and candidates and not over_image_limit:
                                noise_filter.apply(candidates, self.rules)
                                scale = dimension_analyzer.analyze(
                                    page, candidates, lines, self.rules
                                )
                                self.db.execute(
                                    """
                                    UPDATE pdf_pages SET scale=?,scale_source=? WHERE page_id=?
                                """,
                                    (
                                        scale["ratios"][0] if scale["trusted"] else None,
                                        encode(scale),
                                        page_id,
                                    ),
                                )
                            if room_tags:
                                native_room_tags.attach(candidates, items, room_tags)
                            if self.match and not over_image_limit and candidates:
                                number_first = native_room_tags.describe_number_first(
                                    objects, lines, location, page.rotation
                                )
                                number_first.extend(native_room_tags.describe_area_first(
                                    objects, location, page.rotation
                                ))
                                native_room_tags.attach_number_first(candidates, items, number_first)
                            if self.analyze:
                                noise_filter.filter_review_queue(
                                    candidates, page.rect * page.derotation_matrix, self.rules, coverage,
                                    page_rotation=page.rotation, image_filter_applied=over_image_limit,
                                )
                            if self.match and check.status == Status.USABLE and not over_image_limit:
                                apartment_legend.identify(page, items, candidates, location)
                            allow_pairing = candidate_detector.apply_style_scope(candidates, self.rules)
                            candidate_ids = candidate_store.save(self.db, page_id, candidates)
                            if getattr(self, "geometry", None):
                                spatial.save_page(
                                    self.db,
                                    page_id,
                                    page,
                                    candidates,
                                    candidate_ids,
                                    self.geometry,
                                    check.status == Status.USABLE and not over_image_limit,
                                    self.match and allow_pairing,
                                )
                            confidence.save_page_scores(self.db, page_id, self.candidate_scoring)
                    except Exception as exc:
                        error = f"候选分析失败 {type(exc).__name__}: {exc}"
                        check = Assessment(Status.ERROR, [error], check.metrics)
                        self.db.execute(
                            """
                            UPDATE pdf_pages SET processing_status=?,text_layer_status=?,reasons=?
                            WHERE page_id=?
                        """,
                            (Status.ERROR, Status.ERROR, encode(check.reasons), page_id),
                        )
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            check = Assessment(Status.ERROR, [error], {})
            page_id = self.db.execute(
                """
                INSERT INTO pdf_pages (file_id,page_number,text_layer_status,processing_status,reasons)
                VALUES (?,?,?,?,?)
            """,
                (file_id, index + 1, Status.ERROR, Status.ERROR, encode(check.reasons)),
            ).lastrowid
        self.event("page", check.status, encode(check.reasons), file_id, page_id)
        return check.status, error
