"""Sample-based recognition styles shared by the desktop and CLI."""

import json
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

from .text_extractor import normalize


def make_style(numbers: list[str], families: list[str]) -> dict:
    """Validate example labels and keep their original case and leading zeros."""
    fields = {"unit_numbers": numbers, "unit_types": families}
    for key, values in fields.items():
        if (not isinstance(values, list)
                or any(not isinstance(value, str) or len(normalize(value)) < 2
                       or not any(char.isalnum() for char in value) for value in values)):
            raise ValueError(f"请填写有效的识别样式示例：{key}")
        fields[key] = list(dict.fromkeys(normalize(value) for value in values))
    if not any(fields.values()):
        raise ValueError("请至少填写一类识别样式示例")
    if any(not re.fullmatch(r"[A-Za-z0-9]+(?:[ ./-][A-Za-z0-9]+)*", value)
           or not re.search(r"[0-9]", value) for value in fields["unit_numbers"]):
        raise ValueError("住宅号示例须含数字，可包含英文字母、空格、点、斜杠和连字符")
    return fields


def read_style(path: Path) -> dict:
    """Load a reusable style file."""
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or data.keys() != {"unit_numbers", "unit_types"}:
        raise ValueError("识别样式须包含 unit_numbers 和 unit_types")
    return make_style(data["unit_numbers"], data["unit_types"])


def write_style(path: Path, style: dict) -> None:
    """Replace a style only after the complete JSON has been written."""
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
    try:
        temporary.write_text(json.dumps(style, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def matches_number(label: str, samples: list[str]) -> bool:
    """Generalize digits while preserving their count and all other characters."""
    shape = re.sub(r"[0-9]", "0", label.casefold())
    return any(shape == re.sub(r"[0-9]", "0", sample.casefold()) for sample in samples)
