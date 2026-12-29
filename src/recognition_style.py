"""Sample-based recognition styles shared by the desktop and CLI."""

import json
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

from .text_extractor import normalize

MODES = ("both", "unit_number_only", "unit_type_only")
NUMBER_CODE = re.compile(r"[A-Z0-9]+(?:[ ./_-][A-Z0-9]+)*(?: \([A-Z0-9]+\))?", re.I)


def _canonical_code(value: str) -> str:
    normalized = normalize(value).upper().translate(str.maketrans("–—−", "---"))
    return re.sub(r" *([./_-]) *", r"\1", normalized)


def make_style(numbers: list[str], families: list[str], mode: str | None = None) -> dict:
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
    if any(not NUMBER_CODE.fullmatch(_canonical_code(value))
           or not re.search(r"[0-9]", value) for value in fields["unit_numbers"]):
        raise ValueError("住宅号示例须含数字，可包含英文字母、空格、点、斜杠、下划线、连字符和括号后缀")
    inferred = "both" if numbers and families else "unit_number_only" if numbers else "unit_type_only"
    if mode is not None and mode != inferred:
        raise ValueError("识别样式的图纸标注范围与示例不一致")
    return {"mode": inferred, **fields}


def read_style(path: Path) -> dict:
    """Load a reusable style file."""
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or data.keys() - {"mode"} != {"unit_numbers", "unit_types"}:
        raise ValueError("识别样式须包含 unit_numbers 和 unit_types")
    return make_style(data["unit_numbers"], data["unit_types"], data.get("mode"))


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
    """Compare complete codes using numeric slots and segmented letter slots."""
    if not samples:
        return False
    normalized = _canonical_code(label)
    for sample in samples:
        example = _canonical_code(sample)
        tokens = re.findall(r"[A-Z]+|[0-9]+|[^A-Z0-9]+", example)
        compound = bool(re.search(r"[./_-]", example))
        pattern = []
        for index, token in enumerate(tokens):
            if token.isascii() and token.isdecimal():
                # Keep the width of padded IDs and simple numeric examples.
                width = str(len(token)) if token.startswith("0") or not compound else f"1,{max(3, len(token))}"
                pattern.append(r"[0-9]{" + width + "}")
            elif (compound and len(token) == 1 and token.isalpha()
                  and index > 0 and tokens[index - 1][-1] in "./_-" and "(" not in example):
                pattern.append("[A-Z]")
            else:
                pattern.append(re.escape(token))
        if re.fullmatch("".join(pattern), normalized):
            return True
    return False
