"""Excel (.xlsx) output for exports.

Opening a CSV in Excel lets Excel guess each cell's type: phone numbers lose
their formatting or turn into scientific notation, and long digit strings get
rounded. Here every value is written as text, so the workbook shows exactly
what was scraped. It also arrives ready to use: bold header, frozen top row,
filters on, and sensible column widths.
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Iterable, Mapping

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# Excel refuses a cell longer than this.
_MAX_CELL = 32_767
_MAX_WIDTH = 60
_WIDTH_SAMPLE = 1_000

_HEADER_FONT = Font(bold=True, color="FFFFFF")
_HEADER_FILL = PatternFill("solid", fgColor="1F2937")
_HEADER_ALIGN = Alignment(vertical="center")


def _text(value: object) -> str:
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    # Control characters (stray \x0b from scraped HTML) make openpyxl refuse
    # the whole workbook, not just the cell.
    return ILLEGAL_CHARACTERS_RE.sub("", text)[:_MAX_CELL]


def write_xlsx(
    target: Path | io.BytesIO,
    columns: list[str],
    rows: Iterable[Mapping[str, object]],
    *,
    sheet_title: str = "Sheet1",
) -> int:
    """Write ``rows`` (dicts keyed by column) to ``target``. Returns the row count."""
    rows = [[_text(row.get(col)) for col in columns] for row in rows]

    wb = Workbook(write_only=True)
    ws = wb.create_sheet(title=sheet_title[:31])

    # Widths from the header and a sample of rows: the whole of a 100k-row
    # sheet would cost more than it is worth.
    for i, col in enumerate(columns, start=1):
        longest = max([len(col)] + [len(r[i - 1]) for r in rows[:_WIDTH_SAMPLE]])
        ws.column_dimensions[get_column_letter(i)].width = min(longest + 2, _MAX_WIDTH)

    ws.freeze_panes = "A2"
    if columns:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(columns))}{len(rows) + 1}"

    header = []
    for col in columns:
        cell = WriteOnlyCell(ws, value=col)
        cell.font, cell.fill, cell.alignment = _HEADER_FONT, _HEADER_FILL, _HEADER_ALIGN
        header.append(cell)
    ws.append(header)

    for values in rows:
        out: list = []
        for value in values:
            if not value:
                out.append(None)  # a truly empty cell, not an empty string
                continue
            cell = WriteOnlyCell(ws, value=value)
            # Text, always: openpyxl would read a leading "=" as a formula, and
            # Excel would otherwise reformat phone numbers.
            cell.data_type = "s"
            out.append(cell)
        ws.append(out)

    if isinstance(target, Path):
        target.parent.mkdir(parents=True, exist_ok=True)
    wb.save(target)
    return len(rows)


def csv_to_xlsx(source: Path, target: Path, *, sheet_title: str | None = None) -> int:
    """Convert a CSV export (as the dashboard downloads it) into a workbook."""
    import csv

    with source.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        columns = list(reader.fieldnames or [])
        rows = list(reader)
    return write_xlsx(target, columns, rows, sheet_title=sheet_title or source.stem)
