"""Effective per-employee payroll figures: what the booking, the AGI and the bank file use once the review-step
overrides are applied (port of src/lib/salary/effective-figures.ts, ported early by salary.delta.02;
declaredAvgifterNote by salary.delta.09).

The stored salary_run_employees columns keep the engine's raw values; every surface that shows a figure reads it here.
The rules mirror salary_run_data_from_rows (salary_entries), which feeds the booking: an override replaces its figure,
the net moves by the amount the tax override moves the tax, and an F-skatt payee's avgifter override is ignored (no
underlag for arbetsgivaravgifter).
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from api.money import round_ore_double, to_double
from api.salary.declared_avgifter import declared_avgifter_for_run, is_f_skatt_status
from api.salary.payment.effective_net import effective_net_payout_double


def _num(value: Any) -> float:
  return to_double(value) if value is not None else 0.0


@dataclass(frozen=True, slots=True)
class EffectiveFigures:
  gross_salary: float
  tax_withheld: float
  extra_tax_withheld: float
  net_salary: float
  avgifter_amount: float
  vacation_accrual: float
  employer_cost: float
  tax_overridden: bool
  avgifter_overridden: bool


@dataclass(slots=True)
class EffectiveRunTotals:
  total_gross: float = 0.0
  total_tax: float = 0.0
  total_net: float = 0.0
  total_avgifter: float = 0.0
  total_vacation_accrual: float = 0.0
  total_employer_cost: float = 0.0


def effective_row(sre: Mapping[str, Any]) -> EffectiveFigures:
  gross = _num(sre.get("gross_salary"))
  raw_tax = _num(sre.get("tax_withheld"))
  tax_override = sre.get("tax_withheld_override")
  net = round_ore_double(
    effective_net_payout_double({"net_salary": _num(sre.get("net_salary")), "tax_withheld": raw_tax, "tax_withheld_override": tax_override})
  )
  f_skatt = is_f_skatt_status((sre.get("employee") or {}).get("f_skatt_status"))
  avgifter_override = None if f_skatt else sre.get("avgifter_amount_override")
  avgifter = _num(sre.get("avgifter_amount")) if avgifter_override is None else to_double(avgifter_override)
  vacation = _num(sre.get("vacation_accrual"))
  vacation_avgifter = _num(sre.get("vacation_accrual_avgifter"))
  return EffectiveFigures(
    gross_salary=gross,
    tax_withheld=raw_tax if tax_override is None else to_double(tax_override),
    # An override is one figure and has no split.
    extra_tax_withheld=_num(sre.get("extra_tax_withheld")) if tax_override is None else 0.0,
    net_salary=net,
    avgifter_amount=avgifter,
    vacation_accrual=vacation,
    employer_cost=round_ore_double(gross + avgifter + vacation + vacation_avgifter),
    tax_overridden=tax_override is not None,
    avgifter_overridden=avgifter_override is not None,
  )


def effective_run_totals(rows: Iterable[Mapping[str, Any]]) -> EffectiveRunTotals:
  """Run totals summed from the effective figures, each step rounded to whole öre."""
  totals = EffectiveRunTotals()
  for sre in rows:
    eff = effective_row(sre)
    totals.total_gross = round_ore_double(totals.total_gross + eff.gross_salary)
    totals.total_tax = round_ore_double(totals.total_tax + eff.tax_withheld)
    totals.total_net = round_ore_double(totals.total_net + eff.net_salary)
    totals.total_avgifter = round_ore_double(totals.total_avgifter + eff.avgifter_amount)
    totals.total_vacation_accrual = round_ore_double(totals.total_vacation_accrual + eff.vacation_accrual)
    totals.total_employer_cost = round_ore_double(totals.total_employer_cost + eff.employer_cost)
  return totals


@dataclass(frozen=True, slots=True)
class DeclaredAvgifterNote:
  # The öre-exact sum of the per-employee avgifter.
  computed: float
  # Whole kronor: what the AGI declares and Skatteverket draws, and the underlag it is computed on.
  declared: float
  declared_underlag: float


def declared_avgifter_note(rows: Sequence[Mapping[str, Any]], calculation_params: dict[str, Any] | None) -> DeclaredAvgifterNote | None:
  """The run's öre-exact avgifter next to the whole-krona amount its AGI declares, for the "Deklarerad avgift (hela
  kronor)" line (crm#1149): Skatteverket computes the avgift on whole-krona underlag with öretal dropped, so the
  declared amount is usually a krona or so below the sum of the per-employee avgifter. The declared side is the call the
  AGI generator files FK487 with, so the two cannot disagree. None when the two agree: nothing to explain."""
  computed = effective_run_totals(rows).total_avgifter
  declared = declared_avgifter_for_run(rows, calculation_params)
  if declared.total_amount == computed:
    return None
  return DeclaredAvgifterNote(computed=computed, declared=declared.total_amount, declared_underlag=declared.total_underlag)
