"""The (period_type, year, period) triple every VAT tool takes, checked before anything reads the ledger or calls Skatteverket (port
of src/lib/reports/vat-period-args.ts). A tool's schema marks the three required but tools/call enforces neither that nor the enum, so
a call without `year` reached Skatteverket as the period "undefinedundefined"."""

from collections.abc import Mapping
from typing import Any, Literal, NamedTuple, cast

from api.common.js_json import js_stringify, js_to_number
from api.common.refusal import coded_refusal
from api.common.zod import js_trim

type VatPeriodType = Literal["monthly", "quarterly", "yearly"]

_EXAMPLE_CALL = '{"period_type":"quarterly","year":2026,"period":3}'
_MAX_PERIOD = {"monthly": 12, "quarterly": 4}


class VatPeriodArgs(NamedTuple):
  period_type: VatPeriodType
  year: int
  period: int


def parse_vat_period_args(args: Mapping[str, Any]) -> VatPeriodArgs:
  """parseVatPeriodArgs: the triple, or a VALIDATION_ERROR refusal naming the argument at fault. Helårsmoms has one period per year,
  resolved from the räkenskapsår that ends in `year`, so its period number is not demanded."""
  period_type = args.get("period_type")
  if period_type not in ("monthly", "quarterly", "yearly"):
    raise _invalid(f"period_type must be one of monthly, quarterly, yearly (got {_describe(args, 'period_type')})")
  year = _whole_number(args.get("year"))
  if year is None or not 2000 <= year <= 2100:
    raise _invalid(f"year must be between 2000 and 2100, as a whole year (got {_describe(args, 'year')})")
  asked = cast(VatPeriodType, period_type)
  if asked == "yearly":
    return VatPeriodArgs(asked, year, 1)
  period = _whole_number(args.get("period"))
  if period is None or not 1 <= period <= _MAX_PERIOD[asked]:
    raise _invalid(f"period must be 1-{_MAX_PERIOD[asked]} for period_type={asked} (got {_describe(args, 'period')})")
  return VatPeriodArgs(asked, year, period)


def _whole_number(value: Any) -> int | None:
  if isinstance(value, bool) or not isinstance(value, int | float | str):
    return None
  number = (js_to_number(value) if js_trim(value) else float("nan")) if isinstance(value, str) else float(value)
  return int(number) if number.is_integer() else None


def _describe(args: Mapping[str, Any], name: str) -> str:
  return js_stringify(args[name]) if name in args else "nothing"


def _invalid(reason: str) -> Exception:
  return coded_refusal("VALIDATION_ERROR", f"{reason}. A working call looks like: {_EXAMPLE_CALL}")
