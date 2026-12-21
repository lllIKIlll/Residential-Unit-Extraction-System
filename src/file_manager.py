"""Portable path handling and content identity."""

import hashlib
import os
from pathlib import Path


def discover(source: Path) -> list[Path]:
    """Return deterministic recursive results or a single explicitly requested PDF."""
    if source.is_file() and source.suffix.lower() == ".pdf":
        return [source.absolute()]
    if not source.is_dir():
        raise ValueError(f"请输入 PDF 文件或有效目录 {source}")

    def fail(error: OSError) -> None:
        raise error

    return sorted(Path(root).absolute() / name
                  for root, _, names in os.walk(source, onerror=fail)
                  for name in names if name.lower().endswith(".pdf"))


def digest(path: Path) -> str:
    """Stream the byte hash without relying on path, timestamp or size."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()
