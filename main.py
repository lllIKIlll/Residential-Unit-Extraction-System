"""Local PDF inspection entry point for Phase 1–8."""

import argparse
import logging
import sys
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from src.candidate_detector import rules_from
from src.candidate_store import write_json
from src.database_manager import connect, encode, now
from src.models import Settings
from src.pipeline import Batch
from src import spatial
from src.report_generator import generate, write_debug

ROOT = Path(__file__).resolve().parent


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="住宅图纸原生文本检查 · Phase 1–8")
    parser.add_argument(
        "command",
        choices=(
            "inspect",
            "extract",
            "candidates",
            "analyze",
            "geometry",
            "match",
            "resolve",
            "review-export",
            "review-import",
            "run",
            "resume",
            "batch-export",
            "evaluate",
            "annotation-template",
        ),
        help="inspect 检查文件和页面，extract 另导出原始文字表，candidates 生成待核候选，analyze 另分析干扰与尺寸",
    )
    parser.add_argument("--input", type=Path, default=ROOT / "input_pdfs", help="PDF 文件或目录")
    parser.add_argument(
        "--project", type=str.strip, help="本批项目标识，按项目分别运行，不推测楼栋"
    )
    parser.add_argument("--output", type=Path, default=ROOT / "output", help="报表目录")
    parser.add_argument("--db", type=Path, default=ROOT / "database/inspection.sqlite3")
    parser.add_argument("--config", type=Path, default=ROOT / "config/settings.json")
    parser.add_argument("--rules", type=Path, default=ROOT / "config/recognition_rules.json")
    parser.add_argument("--spatial-rules", type=Path, default=ROOT / "config/spatial_rules.json")
    parser.add_argument("--batch", help="resolve 使用的 match 批次 ID")
    parser.add_argument("--decisions", type=Path, help="resolve 使用的确认 JSON")
    parser.add_argument("--review-file", type=Path, help="待导入的 Phase 6 Excel")
    parser.add_argument(
        "--confidence-rules", type=Path, default=ROOT / "config/confidence_rules.json"
    )
    parser.add_argument("--annotations", type=Path, help="Phase 8 人工标注 JSON")
    parser.add_argument("--debug", action="store_true", help="另存原始字符与坐标 JSONL")
    parser.add_argument("--logs", type=Path, default=ROOT / "logs")
    return parser.parse_args(argv)


def run(args: argparse.Namespace, logger: logging.Logger, batch_id: str) -> int:
    """Mark incomplete batches explicitly even if report creation fails."""
    settings = Settings.load(args.config)
    if args.db.suffix.lower() == ".pdf":
        raise ValueError("不能使用 PDF 作为数据库")
    with closing(connect(args.db)) as db:
        if args.command in ("run", "resume", "batch-export"):
            from src import confidence, integration

            if args.command == "run":
                integration.start(
                    db,
                    batch_id,
                    args.input,
                    args.project,
                    args.output,
                    settings,
                    rules_from(args.rules),
                    spatial.load_rules(args.spatial_rules),
                    confidence.load(args.confidence_rules),
                    args.debug,
                )
                target = batch_id
                print(f"批次 ID {target}", flush=True)
            else:
                if not args.batch:
                    raise ValueError("resume 和 batch-export 需要 --batch")
                target = args.batch
            location, code = integration.execute(
                db,
                target,
                logger,
                export_only=args.command == "batch-export",
                output=args.output if args.command == "batch-export" else None,
            )
            print(location / "Run_Report.json")
            return code
        if args.command in ("evaluate", "annotation-template"):
            from src import evaluation

            if args.command == "annotation-template":
                if not args.batch:
                    raise ValueError("annotation-template 需要 --batch")
                print(evaluation.template(db, args.batch, args.output))
                return 0
            if not args.batch or not args.annotations:
                raise ValueError("evaluate 需要 --batch 和 --annotations")
            print(evaluation.run(db, args.batch, args.annotations, args.output))
            return 0
        if args.command in ("review-export", "review-import"):
            from src import confidence, review

            if args.command == "review-export":
                if not args.batch:
                    raise ValueError("review-export 需要 --batch")
                print(
                    review.export(
                        db, args.batch, args.output, confidence.load(args.confidence_rules)
                    )
                )
            else:
                if not args.review_file:
                    raise ValueError("review-import 需要 --review-file")
                _, batch, cfg = review.import_workbook(
                    db, args.review_file, spatial.load_rules(args.spatial_rules)
                )
                # Export a fresh package for further decisions. Replayed imports
                # remain idempotent and can recover from output failures.
                print(review.export(db, batch, args.output, cfg))
            return 0
        if args.command == "resolve":
            from src import dwellings

            if not args.batch or not args.decisions:
                raise ValueError("resolve 需要 --batch 和 --decisions")
            project = dwellings.apply(
                db, args.batch, args.decisions, spatial.load_rules(args.spatial_rules)
            )
            print(dwellings.export(db, project, args.output / "excel"))
            return 0
        rules = (
            rules_from(args.rules)
            if args.command in ("candidates", "analyze", "geometry", "match")
            else None
        )
        batch = Batch(db, batch_id, settings, logger, rules)
        if args.command in ("geometry", "match"):
            batch.geometry = spatial.load_rules(args.spatial_rules)
        state = "FAILED"
        try:
            batch.process(args.input, args.command, args.project or None)
            report, excel = generate(
                db, batch_id, args.output, args.command != "inspect", bool(rules)
            )
            if rules:
                print(write_json(db, batch_id, args.output))
            if args.command in ("geometry", "match"):
                from src.spatial_reports import write_geometry

                print(write_geometry(db, batch_id, args.output))
            if args.debug:
                print(write_debug(db, batch_id, args.output))
            state = "COMPLETED_WITH_ERRORS" if batch.errors else "COMPLETED"
        finally:
            with db:
                db.execute(
                    "UPDATE processing_batches SET finished_at=?,processing_status=? WHERE batch_id=?",
                    (now(), state, batch_id),
                )
    print(f"{state} | 文件处理出错 {batch.errors} | {args.db}\n{report}\n{excel}")
    return 1 if batch.errors else 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    batch_id = uuid4().hex
    logger = logging.getLogger(batch_id)
    logger.propagate = False
    logger.setLevel(logging.INFO)
    handler = None
    try:
        args.logs.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(args.logs / f"{batch_id}.jsonl", mode="x", encoding="utf-8")
        logger.addHandler(handler)
        return run(args, logger, batch_id)
    except Exception as exc:
        message = f"{type(exc).__name__}: {exc}"
        if handler:
            logger.error(encode(dict(batch_id=batch_id, created_at=now(), error=message)))
        print(message, file=sys.stderr)
        return 2
    finally:
        if handler:
            logger.removeHandler(handler)
            handler.close()


if __name__ == "__main__":
    raise SystemExit(main())
