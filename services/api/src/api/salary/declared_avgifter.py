"""The declared arbetsgivaravgifter: Skatteverket's per-sats computation on whole-krona underlag (port of
src/lib/salary/declared-avgifter.ts, ported early by salary.api.01). The booking's 2731 liability, the AGI's FK487
and the payment are this one number. Computed on the TS's doubles; amounts are whole kronor."""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from api.money import js_math_round, to_double, truncate_to_whole_kronor


def is_f_skatt_status(status: str | None) -> bool:
  return status == "f_skatt"


@dataclass(frozen=True, slots=True)
class DeclaredAvgifterParams:
  standard_rate: float
  youth_cap: float | None
  vaxa_cap: float | None


def resolve_declared_avgifter_params(calculation_params: dict[str, Any] | None) -> DeclaredAvgifterParams:
  p = calculation_params or {}

  def num(v: Any) -> float | None:
    """A JSON number (`typeof v === 'number'` and finite); a Decimal is one, as a parsed body or numeric carries it."""
    if isinstance(v, bool) or not isinstance(v, int | float | Decimal):
      return None
    x = to_double(v)
    return x if math.isfinite(x) else None

  standard = num(p.get("avgifterTotal"))
  return DeclaredAvgifterParams(
    standard_rate=0.3142 if standard is None else standard, youth_cap=num(p.get("avgifterYouthSalaryCap")), vaxa_cap=num(p.get("avgifterVaxaStodCap"))
  )


def reporting_category(rate: float, category: str | None) -> str:
  if category == "reduced_65plus":
    return "reduced65plus"
  if category == "youth":
    return "youth"
  if category in ("vaxa_stod", "standard", "exempt"):
    return "standard"
  return "reduced65plus" if rate <= 0.1022 else "youth" if rate <= 0.2082 else "standard"


def _whole(x: float) -> float:
  return float(truncate_to_whole_kronor(x))


def _rate_hundredths(rate: float) -> float:
  return js_math_round(rate * 10000)


def _truncated_avgift(underlag: float, rate_hundredths: float) -> float:
  return float(math.trunc((underlag * rate_hundredths) / 10_000))


@dataclass
class DeclaredAvgifter:
  cells: list[dict[str, Any]] = field(default_factory=list)
  total_underlag: float = 0.0
  total_amount: float = 0.0


def compute_declared_avgifter(rows: list[dict[str, Any]], params: DeclaredAvgifterParams) -> DeclaredAvgifter:
  """rows: {basis, rate, category}. (category, sats) cells of whole-krona underlag, each trunc(underlag × sats)."""
  cells: dict[str, dict[str, Any]] = {}

  def add(category: str, hundredths: float, underlag: float) -> None:
    if underlag <= 0 or hundredths <= 0:
      return
    key = f"{category}:{int(hundredths)}"
    cell = cells.get(key) or {"category": category, "rateHundredths": hundredths, "underlag": 0.0}
    cell["underlag"] += underlag
    cells[key] = cell

  standard_hundredths = _rate_hundredths(params.standard_rate)
  for row in rows:
    underlag = _whole(to_double(row["basis"]))
    if underlag <= 0:
      continue
    rate = to_double(row["rate"])
    hundredths = _rate_hundredths(rate)
    if hundredths <= 0:
      continue
    category = reporting_category(rate, row.get("category"))
    # The reduced sats up to the monthly cap, the rest at the full sats; youth keys on the resolved category, växa on
    # the raw one (legacy rows only).
    cap: float | None = None
    if category == "youth" and params.youth_cap is not None:
      cap = float(math.trunc(params.youth_cap))
    elif row.get("category") == "vaxa_stod" and params.vaxa_cap is not None:
      cap = float(math.trunc(params.vaxa_cap))
    if cap is not None and underlag > cap:
      add(category, hundredths, cap)
      add("standard", standard_hundredths, underlag - cap)
    else:
      add(category, hundredths, underlag)

  out = [{**c, "amount": _truncated_avgift(c["underlag"], c["rateHundredths"])} for c in cells.values()]
  total_underlag = 0.0
  total_amount = 0.0
  for c in out:
    total_underlag += c["underlag"]
    total_amount += c["amount"]
  return DeclaredAvgifter(cells=out, total_underlag=total_underlag, total_amount=total_amount)


def declared_avgifter_by_category(declared: DeclaredAvgifter) -> dict[str, dict[str, float]]:
  by: dict[str, dict[str, float]] = {}
  for cell in declared.cells:
    entry = by.get(cell["category"]) or {"basis": 0.0, "amount": 0.0}
    entry["basis"] += cell["underlag"]
    entry["amount"] += cell["amount"]
    by[cell["category"]] = entry
  return by


@dataclass
class DeclaredAvgifterWithOverrides:
  total_amount: float
  total_underlag: float
  by_category: dict[str, dict[str, float]]


def compute_declared_avgifter_with_overrides(rows: list[dict[str, Any]], params: DeclaredAvgifterParams) -> DeclaredAvgifterWithOverrides:
  """rows: {basis, rate, category, overrideAmount}. A row with a manual amount bypasses the underlag computation:
  its amounts are summed per category and truncated once, as the AGI's override path files them."""
  declared = compute_declared_avgifter([r for r in rows if r.get("overrideAmount") is None], params)
  by = declared_avgifter_by_category(declared)
  total_amount = declared.total_amount
  total_underlag = declared.total_underlag
  ore_amount: dict[str, float] = {}
  ore_basis: dict[str, float] = {}
  for row in rows:
    if row.get("overrideAmount") is None:
      continue
    category = reporting_category(to_double(row["rate"]), row.get("category"))
    ore_amount[category] = ore_amount.get(category, 0.0) + to_double(row["overrideAmount"])
    ore_basis[category] = ore_basis.get(category, 0.0) + to_double(row["basis"])
  for category, amount_sum in ore_amount.items():
    amount = _whole(amount_sum)
    basis = _whole(ore_basis.get(category, 0.0))
    entry = by.get(category) or {"basis": 0.0, "amount": 0.0}
    entry["amount"] += amount
    entry["basis"] += basis
    by[category] = entry
    total_amount += amount
    total_underlag += basis
  return DeclaredAvgifterWithOverrides(total_amount=total_amount, total_underlag=total_underlag, by_category=by)


def declared_avgifter_rows_for_run(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """The stored salary_run_employees rows (with the `employee` join) as the AGI declares them: borttag tombstones
  dropped, F-skatt rows at basis 0 with their overrides ignored, amount overrides carried with their
  override-coalesced basis, every other row at its FILED basis. Shared with the regionalt stöd underlag, so FK471 reads
  the rows FK487 reads."""
  out: list[dict[str, Any]] = []
  for sre in rows:
    if sre.get("removed_from_agi"):
      continue
    f_skatt = is_f_skatt_status((sre.get("employee") or {}).get("f_skatt_status"))
    override = None if f_skatt else sre.get("avgifter_amount_override")
    basis = sre["avgifter_basis"]
    if override is not None and sre.get("avgifter_basis_override") is not None:
      basis = sre["avgifter_basis_override"]
    out.append(
      {"basis": 0.0 if f_skatt else to_double(basis or 0), "rate": sre["avgifter_rate"], "category": sre.get("avgifter_category"), "overrideAmount": override}
    )
  return out


def declared_avgifter_for_run(rows: Sequence[Mapping[str, Any]], calculation_params: dict[str, Any] | None) -> DeclaredAvgifterWithOverrides:
  """The arbetsgivaravgifter a run's AGI declares (FK487) and Skatteverket draws, from the stored roster rows. The AGI
  generator files exactly this number, and every screen or PDF that shows the declared figure calls it too (crm#1149).

  A basis override of 0 reaches the IU (pay that is no underlag, FK131-FK134) and is only saved or filed together with
  an amount override of 0 (crm#1372). A partial one is refused at save and at generation (#91), so a legacy row stored
  with one stays inert here."""
  return compute_declared_avgifter_with_overrides(declared_avgifter_rows_for_run(rows), resolve_declared_avgifter_params(calculation_params))
