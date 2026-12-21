"""Shared inspection models. Scores describe evidence, never probabilities."""

import json
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path


class Status(StrEnum):
    USABLE = "VECTOR_TEXT_USABLE"
    UNAVAILABLE = "TEXT_LAYER_UNAVAILABLE"
    CORRUPTED = "TEXT_LAYER_CORRUPTED"
    PARTIAL = "PARTIALLY_USABLE"
    REVIEW = "NEEDS_REVIEW"
    ERROR = "PROCESSING_ERROR"


@dataclass(frozen=True)
class Settings:
    """User-tunable inspection limits, loaded before opening the batch."""

    min_body_lines: int
    min_vector_paths: int
    max_image_coverage: float
    max_bad_char_fraction: float
    max_paths_per_body_line: int
    title_confidence: int
    filename_confidence: int
    header_terms: list[str]
    typical_terms: list[str]

    @classmethod
    def load(cls, path: Path) -> "Settings":
        settings = cls(**json.loads(path.read_text(encoding="utf-8-sig")))
        for key, value in vars(settings).items():
            if key.endswith("_terms"):
                valid = isinstance(value, list) and all(
                    isinstance(term, str) and term.strip() for term in value)
            elif key in {"max_image_coverage", "max_bad_char_fraction"}:
                valid = type(value) in (float, int) and 0 < value <= 1
            elif key.endswith("_confidence"):
                valid = type(value) is int and 0 <= value <= 100
            else:
                valid = type(value) is int and value > 0
            if not valid:
                raise ValueError(f"配置值无效 {key}={value!r}")
        return settings


@dataclass(frozen=True)
class TextObject:
    """One native span with unrotated page coordinates in points."""

    block: int
    line: int
    span: int
    raw: str
    normalized: str
    bbox: tuple[float, ...]
    font: str
    size: float
    direction: tuple[float, ...]
    characters: list[dict]
    visible: bool


@dataclass(frozen=True)
class Assessment:
    """Explainable text-layer decision for a single page."""

    status: Status
    reasons: list[str]
    metrics: dict


@dataclass(frozen=True)
class Location:
    """Preliminary metadata only, with both file and page evidence."""

    floor: str | None
    building: str | None
    source: str | None
    confidence: int | None
    evidence: dict
    issues: list[str]
