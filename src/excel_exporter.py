"""Stream safe, filterable inspection sheets without retaining all spans."""

from collections.abc import Iterable
from pathlib import Path

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

MAX_ROWS = 1_048_576
MAX_CHARS = 32_767
HEADER = PatternFill("solid", fgColor="164963")
WARNING = PatternFill("solid", fgColor="FFE2A8")
ERROR = PatternFill("solid", fgColor="FFC4BC")
HEADER_FONT = Font(bold=True, color="FFFFFF")


def safe_text(value: str) -> str:
    """Escape XML controls for display. Full original data stays in SQLite."""
    text = ILLEGAL_CHARACTERS_RE.sub(lambda m: f"\\u{ord(m[0]):04x}", value)
    text = text.replace("\uffff", "\\uffff").replace("\ufffe", "\\ufffe")
    if len(text.encode("utf-16-le")) > MAX_CHARS * 2:
        return text[: MAX_CHARS // 2 - 24] + "…[完整值见 SQLite]"
    return text


def write_sheet(book: Workbook, name: str, headers: str, rows: Iterable[tuple], *, widths=None) -> None:
    """Rotate sheets at the Excel row limit. Never interpret input as a formula."""
    labels = headers.split()
    last_col = get_column_letter(len(labels))
    part = 0

    def new_sheet():
        sheet = book.create_sheet(name if not part else f"{name}_{part + 1}")
        sheet.freeze_panes = (
            "D2" if name in {"Candidate_Review", "Exclusion_Log", "Dimension_Risk"} else "A2"
        )
        for i, label in enumerate(labels, 1):
            wide = (
                "文字",
                "证据",
                "原因",
                "路径",
                "矩阵",
                "哈希",
                "信息",
                "坐标",
                "指标",
                "文件名",
                "复核说明",
                "可能类别",
                "校准",
                "原文",
            )
            default_width = 44 if any(k in label for k in wide) else max(15, len(label) * 2 + 6)
            sheet.column_dimensions[get_column_letter(i)].width = (
                widths[i - 1] if widths else default_width
            )
        cells = [WriteOnlyCell(sheet, value=h) for h in labels]
        for cell in cells:
            cell.font, cell.fill = HEADER_FONT, HEADER
        sheet.append(cells)
        return sheet

    sheet = new_sheet()
    count = 1
    for row in rows:
        if count == MAX_ROWS:
            sheet.auto_filter.ref = f"A1:{last_col}{count}"
            part += 1
            sheet = new_sheet()
            count = 1
        if len(row) != len(labels):
            raise ValueError(f"{name} 列数错误")
        cells = []
        for value in row:
            cell = WriteOnlyCell(sheet)
            if isinstance(value, str):
                cell.value = safe_text(value)
                cell.data_type = "s"
                cell.number_format = "@"
                if value in {"PROCESSING_ERROR", "TEXT_LAYER_CORRUPTED", "TEXT_LAYER_UNAVAILABLE"}:
                    cell.fill = ERROR
                elif value in {"LOW", "PARTIALLY_USABLE", "NEEDS_REVIEW", "PARTIAL_ERROR"}:
                    cell.fill = WARNING
            else:
                cell.value = value
            cells.append(cell)
        sheet.append(cells)
        count += 1
    sheet.auto_filter.ref = f"A1:{last_col}{count}"


def export(
    path: Path,
    files: Iterable[tuple],
    pages: Iterable[tuple],
    objects: Iterable[tuple] | None,
    extra: Iterable[tuple] = (),
) -> None:
    """Write inspection-only workbook. No residential decisions are produced."""
    book = Workbook(write_only=True)
    write_sheet(
        book,
        "File_Report",
        "文件ID 文件名 原路径 SHA256哈希 字节数 页数 可用页 不可用页 损坏页 待复核页 失败页 "
        "文本层状态 处理状态 错误信息 处理秒数 处理时间UTC 项目标识 重复数 重复路径",
        files,
    )
    write_sheet(
        book,
        "Page_Report",
        "文件ID 文件名 页面ID 页码 宽pt 高pt 旋转角 楼栋 楼层 来源 标题原文 楼层证据分 "
        "楼层复核原因 楼层证据 文本层状态 检查原因 检查指标 坐标系 旋转矩阵 PDF变换矩阵 项目标识 图示楼层范围",
        pages,
    )
    if objects is not None:
        write_sheet(
            book,
            "Raw_Text",
            "文件ID 文件名 页码 页面ID 文字ID 块 行 Span 原始文字 规范化文字 字体 字号 方向 "
            "x0 y0 x1 y1 可见标志 页面旋转角 项目标识",
            objects,
        )
    for name, headers, rows in extra:
        write_sheet(book, name, headers, rows)
    book.save(path)
