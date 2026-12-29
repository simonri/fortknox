"""Workbooks written by openpyxl for the import tests."""

import io
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import Any

from openpyxl import Workbook

_FILES = Path(__file__).parent.parent / "fixtures" / "workbooks"


def xlsx(rows: Sequence[Sequence[Any]], sheet: str = "Blad1", *, before: Sequence[Sequence[Any]] | None = None) -> bytes:
  """One sheet of `rows` (a date is a day cell formatted yyyy-mm-dd), after a sheet of `before` when given."""
  workbook = Workbook()
  active = workbook.active
  assert active is not None
  if before is not None:
    active.title = "Omslag"
    for row in before:
      active.append(list(row))
    active = workbook.create_sheet(sheet)
  active.title = sheet
  for row in rows:
    active.append(list(row))
    for cell in active[active.max_row]:
      if isinstance(cell.value, date):
        cell.number_format = "yyyy-mm-dd"
  out = io.BytesIO()
  workbook.save(out)
  return out.getvalue()


def cut_off_xls() -> bytes:
  """The first tenth of an Excel 97 workbook."""
  data = (_FILES / "biff8.xls").read_bytes()
  return data[: len(data) // 10]
