"""The report routes' dimension filter, ?dim_no=6&dim_code=P001 (port of src/lib/reports/dimension-filter.ts).

Only the P&L-safe reports may import parse_dimension_filter_params (resultatrapport, income statement, general ledger, KPI,
dimension P&L, monthly breakdown): a statutory output filtered by dimension is a wrong filing."""

import json
from collections.abc import Mapping
from typing import Any

from fastapi import Request
from pydantic import TypeAdapter, ValidationError

from api.dimensions.resolver import DimensionsBagSchema
from api.reports.xlsx_export import slugify_company_name

_BAG = TypeAdapter(DimensionsBagSchema)


class DimensionFilterError(ValueError):
  """The filter is refused; str() is the 400's text."""


def parse_dimension_filter_params(request: Request) -> dict[str, str] | None:
  """parseDimensionFilterParams: the filter, None without one. A half-given pair or a value the bag refuses is an error, never
  ignored: the user would read an unfiltered report as a filtered one."""
  dim_no, dim_code = (next(iter(request.query_params.getlist(name)), None) for name in ("dim_no", "dim_code"))
  if dim_no is None and dim_code is None:
    return None
  if not dim_no or not dim_code:
    raise DimensionFilterError("dim_no and dim_code must be provided together")
  try:
    return dict(_BAG.validate_json(json.dumps({dim_no: dim_code})))
  except ValidationError as error:
    raise DimensionFilterError("Invalid dimension filter") from error


def _in_number_order(dimensions: Mapping[str, str]) -> list[tuple[str, str]]:
  return sorted(dimensions.items(), key=lambda item: int(item[0]))


def dimension_filter_file_suffix(dimensions: Mapping[str, str] | None) -> str:
  """dimensionFilterFileSuffix: {"6": "P001"} -> "-dim6-p001"; empty when unfiltered. A filtered file must not share its name with
  the authoritative report (BFNAR 2013:2)."""
  parts = []
  for dim_no, code in _in_number_order(dimensions or {}):
    slug = slugify_company_name(code)
    parts.append(f"-dim{dim_no}" if slug == "foretag" else f"-dim{dim_no}-{slug}")
  return "".join(parts)


def dimension_filter_disclosure(dimensions: Mapping[str, str] | None) -> str | None:
  """dimensionFilterDisclosure: the partial-view line inside an exported file, None when unfiltered."""
  if not dimensions:
    return None
  parts = ", ".join(f"dimension {dim_no}: {code}" for dim_no, code in _in_number_order(dimensions))
  return f"Filtrerad ({parts}), ej fullständig rapport"


def dimension_filter_partial_view(dimensions: Mapping[str, str], *, scoped_opening_balances: bool = False, balance_check: bool = False) -> dict[str, Any]:
  """dimensionFilterPartialView: the same disclosure for a filtered report answered as JSON to a machine (v1, MCP).

  `scoped_opening_balances`: the report carries IB, scoped to the filter; opening_balances_included is the flag readers knew
  before that. `balance_check`: is_balanced says nothing under a filter, as tagged lines need not balance."""
  return {
    "complete": False,
    "disclosure": dimension_filter_disclosure(dimensions) or "",
    **({"opening_balances": "dimension_scoped", "opening_balances_included": True} if scoped_opening_balances else {}),
    **({"is_balanced_meaningful": False} if balance_check else {}),
  }
