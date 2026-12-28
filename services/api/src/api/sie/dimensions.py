"""The dimensions an SIE file mentions (port of src/lib/import/sie-dimensions.ts): declared (#DIM/#UNDERDIM), valued
(#OBJEKT) or only referenced by a line's object list. The SIE job inserts the missing `dimensions` and
`dimension_values` rows from it and never touches the existing ones, so an import cannot rename a user's own. Names that
the file leaves out are made up exactly as the export makes them up, which keeps parse, import and re-export lossless.

The rows carry `created_by_import_id`. Undoing the import keeps them: the undo is a batch storno, so the reversed verifikat
and their reversal lines still reference the codes, and the registry must keep declaring them."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from api.common.js_json import js_key_order, js_to_number
from api.reports.service import SIE_RESERVED_DIMENSIONS
from api.sie.object_balances import is_valid_registry_code


@dataclass(slots=True)
class UsedDimension:
  name: str
  parent: int | None = None


@dataclass(slots=True)
class UsedDimensionValue:
  sie_dim_no: int
  code: str
  name: str


@dataclass(slots=True)
class SieDimensionUsage:
  dims: dict[int, UsedDimension] = field(default_factory=dict)
  values: dict[tuple[int, str], UsedDimensionValue] = field(default_factory=dict)
  """By dimension number and code."""
  tagged_lines: int = 0
  invalid_codes: set[str] = field(default_factory=set)
  """`<dimension>:<code>` of the codes the registry cannot hold. The lines keep them."""

  def _ensure_dim(self, dim_no: int, name: str | None = None, parent: int | None = None) -> None:
    existing = self.dims.get(dim_no)
    if existing is not None:
      # A declared name or parent wins over a made-up one.
      existing.name = name or existing.name
      existing.parent = existing.parent if parent is None else parent
      return
    reserved = SIE_RESERVED_DIMENSIONS.get(dim_no)
    self.dims[dim_no] = UsedDimension(
      name=name or (reserved.name if reserved else f"Dimension {dim_no}"),
      parent=reserved.parent if parent is None and reserved else parent,
    )

  def _ensure_value(self, dim_no: int, code: str, name: str | None = None) -> None:
    if not is_valid_registry_code(code):
      self.invalid_codes.add(f"{dim_no}:{code}")
      return
    self._ensure_dim(dim_no)
    existing = self.values.get((dim_no, code))
    if existing is None:
      self.values[dim_no, code] = UsedDimensionValue(dim_no, code, name or code)
    elif name and existing.name == existing.code:
      existing.name = name


def _dimension_number(raw: str) -> int | None:
  number = js_to_number(raw)
  return int(number) if number.is_integer() and number >= 1 else None


def collect_sie_dimension_usage(parsed: Mapping[str, Any]) -> SieDimensionUsage:
  """collectSIEDimensionUsage. A file parsed before the dimension records were read (a stored preview) lacks their lists."""
  usage = SieDimensionUsage()
  for dim in parsed.get("dimensions") or []:
    usage._ensure_dim(dim["sieDimNo"], dim["name"], dim.get("parentSieDimNo"))
  for value in parsed.get("dimensionValues") or []:
    usage._ensure_value(value["sieDimNo"], value["code"], value["name"])
  for voucher in parsed.get("vouchers") or []:
    for line in voucher["lines"]:
      dimensions = line.get("dimensions")
      if dimensions is None:
        continue
      usage.tagged_lines += 1
      for raw in js_key_order(dimensions):
        if (dim_no := _dimension_number(raw)) is not None:
          usage._ensure_value(dim_no, dimensions[raw])
  # The opening balance entry tags its lines with the objects of #OIB/#OUB, so the registry must know them before it posts.
  # A code the registry cannot hold is left out rather than reported: the split skips that row with a note of its own, and
  # an object balance never fails an import.
  for row in [*(parsed.get("objectOpeningBalances") or []), *(parsed.get("objectClosingBalances") or [])]:
    dim_no = _dimension_number(row["dimNo"])
    if dim_no is not None and is_valid_registry_code(row["code"]):
      usage._ensure_value(dim_no, row["code"])
  return usage
