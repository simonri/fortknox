"""Checks a detected column mapping against the file's data (port of src/lib/import/shared/column-checks.ts).

Detection reads headers only: "InvoicePostalCode" was once read as the e-mail column, and every row failed. A column whose
every filled cell fails the shape of its field is not that field, whatever its header says."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from api.common.zod import js_trim
from api.sie.shared.column_utils import cell_or_null

# The wizard opens the mapping step below this (register-import-flow.ts).
COLUMN_MAPPING_CONFIDENCE = 0.8
_BELOW_MAPPING_GATE = COLUMN_MAPPING_CONFIDENCE - 0.05
# One bad e-mail is a typo in that row; two or more and none valid is a wrong column.
_MIN_CELLS_TO_OVERRULE = 2


@dataclass(frozen=True, slots=True)
class ColumnShapeCheck:
  """`key` is the detected-columns key, `field` the name the mapping step gives it, `accepts` a filled cell's shape."""

  key: str
  field: str
  accepts: Callable[[str], bool]


def column_name(headers: Sequence[str], index: int) -> str:
  """The header as the user wrote it, or its position when it is blank."""
  return (js_trim(headers[index]) if index < len(headers) else "") or f"kolumn {index + 1}"


def unmap_columns_the_data_contradicts[C: Mapping[str, Any]](
  columns: C, headers: Sequence[str], data_rows: Sequence[Sequence[Any]], checks: Sequence[ColumnShapeCheck]
) -> tuple[C, list[str]]:
  """unmapColumnsTheDataContradicts: the columns with every contradicted one unmapped, and a warning for each. The
  confidence then drops below the mapping gate, so the user picks the column. For a detected mapping only."""
  result: Any = dict(columns)
  warnings: list[str] = []
  for check in checks:
    index = result.get(check.key)
    if index is None or index < 0:
      continue
    cells = [value for row in data_rows if index < len(row) and (value := cell_or_null(row[index])) is not None]
    if len(cells) < _MIN_CELLS_TO_OVERRULE or any(check.accepts(cell) for cell in cells):
      continue
    result[check.key] = None
    warnings.append(
      f'Kolumnen "{column_name(headers, index)}" läses inte in som {check.field}: '
      + f'inget värde i den passar fältet (till exempel "{cells[0]}"). '
      + "Välj rätt kolumn i kolumnmappningen."
    )
  if warnings and result["confidence"] >= _BELOW_MAPPING_GATE:
    result["confidence"] = _BELOW_MAPPING_GATE
  return result, warnings
