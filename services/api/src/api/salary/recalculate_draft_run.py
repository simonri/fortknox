"""Pure logic behind the recalculate-draft-run support script (port of src/lib/salary/recalculate-draft-run.ts): what
the script refuses, and what it shows before anything is written. Kept out of the script so it can be unit-tested;
the script itself only does I/O."""

from dataclasses import dataclass
from typing import Any

from api.money import to_double
from api.salary.benefit_payments import GROSS_DEDUCTION_ITEM_TYPES, BenefitLine, find_double_benefit_adjustments, format_kronor, resolve_taxable_benefits

ACKNOWLEDGE_FLAG = "--acknowledge-gross-deduction"


def recalculation_refusal(run: dict[str, Any] | None, company_id: str) -> str | None:
  """Why this run must not be recalculated, or None when it may be.

  Draft only. Everything past draft has been reviewed, approved, paid or booked on the stored totals: recalculating
  it would move numbers a person signed off on, and for a booked run would part the payslip from its verifikat. Those
  go back to draft in the product (revert) or through a correction run, never through this script.
  """
  if not run:
    return "No such salary run."
  if run["company_id"] != company_id:
    return "The salary run does not belong to the company given with --company."
  if run["status"] != "draft":
    return f'The salary run has status "{run["status"]}". Only a draft run is recalculated by this script.'
  return None


@dataclass
class PayslipInspection:
  gross_deductions: list[dict[str, Any]]
  """Every explicit bruttolöneavdrag row, flagged or not: support reads these before --apply."""
  flagged: list[dict[str, Any]]
  """Gross deductions equal to the öre to what the employee's benefit payment takes off the förmånsvärde: the pre-fix
  workaround. Recalculating with one in place lowers the tax base twice."""
  resolution_error: str | None
  """Set when the payslip cannot be calculated at all (a payment next to several benefit types)."""


def inspect_stored_payslip(rows: list[dict[str, Any]]) -> PayslipInspection:
  """Reads the STORED rows, which are what the last calculation produced. The recalculation re-derives benefit and
  recurring rows from their registers, so a register edited since then makes these rows stale: the script prints the
  register next to them for that reason."""
  gross_deductions = [row for row in rows if row["item_type"] in GROSS_DEDUCTION_ITEM_TYPES]
  lines = [BenefitLine(item_type=row["item_type"], amount=to_double(row["amount"])) for row in rows]
  row_of = {id(line): row for line, row in zip(lines, rows, strict=True)}
  resolution = resolve_taxable_benefits(lines)
  if not resolution.ok or resolution.benefits is None:
    return PayslipInspection(gross_deductions=gross_deductions, flagged=[], resolution_error=resolution.error)
  return PayslipInspection(
    gross_deductions=gross_deductions,
    flagged=[row_of[id(line)] for line in find_double_benefit_adjustments(lines, resolution.benefits)],
    resolution_error=None,
  )


def apply_refusal(flagged_count: int, acknowledged: bool) -> str | None:
  """Why --apply must stop, or None. A flagged row is a strong signal, not proof (a real bruttolöneavdrag of the same
  amount is legitimate), so it is a stop that a person can lift after looking, never a silent pass."""
  if flagged_count == 0 or acknowledged:
    return None
  return (
    f"{flagged_count} payslip row(s) look like the pre-fix workaround: a bruttolöneavdrag of exactly the amount the "
    + "employee's benefit payment now takes off the förmånsvärde. Recalculating with it in place lowers the tax base "
    + "TWICE: tax and arbetsgivaravgifter come out too low by that amount. Have the customer remove the row "
    + "(Återkommande lönerader on the employee, or the payslip) first. If it is a real bruttolöneavdrag, re-run with "
    + f"{ACKNOWLEDGE_FLAG}."
  )


def describe_row(row: dict[str, Any]) -> str:
  if row.get("source_recurring_line_id"):
    origin = "recurring line"
  elif row.get("source_benefit_id"):
    origin = "benefit register"
  else:
    origin = "hand-entered"
  sign = "-" if to_double(row["amount"]) < 0 else ""
  amount = f"{sign}{format_kronor(row['amount'])}"
  description = row.get("description")
  return f"{row['item_type'].ljust(32)} {amount.rjust(12)}  {origin.ljust(16)} {'' if description is None else description}"
