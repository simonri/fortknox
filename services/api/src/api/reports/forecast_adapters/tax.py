"""Taxes: what has to be paid in to the skattekonto, and when (port of src/lib/forecast/adapters/tax.ts; its loader, loadTaxInputs, is
reports.api.11's).

The money leaves the bank when the company pays in, not when Skatteverket draws, so every charge is met first by what is on the
skattekonto (the synced saldo) and by the bank payments to it already under way, in the order the charges fall due; only the rest is a
bank outflow, on the day the charge is due (62 kap. 3 § SFL).

Where each charge comes from, so that each krona counts once:

  - Skatteverket's own upcoming debits (skattekonto_transactions, status upcoming), when the company syncs its skattekonto: debited
    preliminary tax and every declaration already filed are in them.
  - F-skatt (company_settings.preliminary_tax_monthly) on its förfallodag, from the first one the company states
    (preliminary_tax_first_due_date), unless Skatteverket's upcoming debits already hold preliminary tax that day.
  - Each momsdeklaration due inside the horizon: as filed (known) when it is filed and the skattekonto is not synced; as the books show
    it so far (an estimate) when it is not filed yet, the open period included.
  - Each AGI due inside the horizon: as declared when it is on record and not yet paid (left to Skatteverket's debits once filed on a
    synced skattekonto); else the month's salary runs, or the salary estimate (salary.py) for a month without one.

A refund (negative ruta 49) and Skatteverket's credits are not projected: they land on the skattekonto, not in the bank."""

import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any, Literal, TypedDict, cast

from api.money import Number, round_ore
from api.reports.forecast_adapters.salary import SalaryTaxBasis
from api.reports.forecast_calendar import month_of
from api.reports.forecast_types import CashFlow, CashFlowKind, CashFlowRef, ForecastWindow
from api.tax.deadline_config import TAX_DEADLINE_CONFIGS, CompanySettingsForDeadlines
from api.tax.swedish_holidays import get_next_banking_day

_PRELIMINARY_TAX = re.compile("preliminärskatt", re.IGNORECASE)


class TaxCharge(TypedDict):
  due_date: str
  amount: Decimal
  """SEK, > 0."""
  kind: CashFlowKind
  source: Literal["skattekonto", "vat", "agi", "f_skatt"]
  estimate: bool
  reference: str | None
  ref: CashFlowRef | None


class UpcomingSkattekontoRow(TypedDict):
  due_date: str
  amount: Number
  """Skatteverket's sign: negative is a debit."""
  text: str


class VatPeriodDue(TypedDict):
  period: str
  """YYYY-MM, YYYY-QN or the räkenskapsår label."""
  due_date: str
  declared: Number
  """Ruta 49, signed: negative is a refund."""
  filed: bool
  open: bool
  """The period has not ended: the books so far."""


class AgiMonthDue(TypedDict):
  month: str
  """YYYY-MM, the redovisningsperiod."""
  due_date: str
  declared: Number | None
  """The declaration's tax plus avgifter, or None when there is no declaration on record."""
  filed: bool
  paid: bool


def tax_outflows(charges: Iterable[TaxCharge], available: Number, window: ForecastWindow) -> list[CashFlow]:
  """taxOutflows: the bank outflows the charges need: each met first by `available` (the skattekonto saldo plus payments to it under
  way), in due order."""
  flows: list[CashFlow] = []
  left = max(Decimal(0), round_ore(available))
  for charge in sorted(charges, key=lambda c: c["due_date"]):
    covered = min(left, charge["amount"])
    left = round_ore(left - covered)
    amount = round_ore(charge["amount"] - covered)
    day = max(charge["due_date"], window["today"])
    if amount <= 0 or day > window["end"]:
      continue
    flows.append(
      CashFlow(
        date=day,
        direction="out",
        amount=amount,
        kind=charge["kind"],
        source=charge["source"],
        estimate=charge["estimate"],
        counterparty="Skatteverket",
        reference=charge["reference"],
        ref=charge["ref"],
        confidence=None,
      )
    )
  return flows


def tax_charges(
  *,
  synced: bool,
  upcoming: Sequence[UpcomingSkattekontoRow],
  f_skatt_monthly: Number | None,
  f_skatt_dates: Sequence[str],
  vat: Sequence[VatPeriodDue],
  agi: Sequence[AgiMonthDue],
  salary_basis: Mapping[str, SalaryTaxBasis],
  window: ForecastWindow,
) -> list[TaxCharge]:
  """taxCharges: every charge inside the horizon, each krona from one source (see the module comment)."""
  charges: list[TaxCharge] = []

  def in_window(day: str) -> bool:
    return window["today"] <= day <= window["end"]

  debits = [row for row in upcoming if in_window(row["due_date"])] if synced else []
  for row in debits:
    if row["amount"] < 0:
      ref: CashFlowRef = {"type": "skattekonto", "id": row["due_date"]}
      charges.append(
        TaxCharge(
          due_date=row["due_date"], amount=round_ore(-row["amount"]), kind="known", source="skattekonto", estimate=False, reference=row["text"], ref=ref
        )
      )

  f_skatt = round_ore(f_skatt_monthly or 0)
  if f_skatt > 0:
    for due in filter(in_window, f_skatt_dates):
      if any(row["due_date"] == due and _PRELIMINARY_TAX.search(row["text"]) for row in debits):
        continue
      charges.append(TaxCharge(due_date=due, amount=f_skatt, kind="known", source="f_skatt", estimate=False, reference=month_of(due), ref=None))

  for v in vat:
    if not in_window(v["due_date"]) or v["declared"] <= 0 or (v["filed"] and synced):
      continue
    charges.append(
      TaxCharge(
        due_date=v["due_date"],
        amount=round_ore(v["declared"]),
        kind="known" if v["filed"] else "derived",
        source="vat",
        estimate=not v["filed"],
        reference=v["period"],
        ref={"type": "vat_period", "id": v["period"]},
      )
    )

  for a in agi:
    if not in_window(a["due_date"]) or a["paid"]:
      continue
    if a["declared"] is not None:
      if a["filed"] and synced:
        continue
      amount, known, estimate = round_ore(a["declared"]), a["filed"], False
    elif basis := salary_basis.get(a["month"]):
      amount, known, estimate = round_ore(basis["tax"] + basis["avgifter"]), False, basis["estimate"]
    else:
      continue
    if amount <= 0:
      continue
    charges.append(
      TaxCharge(
        due_date=a["due_date"],
        amount=amount,
        kind="known" if known else "derived",
        source="agi",
        estimate=estimate,
        reference=a["month"],
        ref={"type": "agi_period", "id": a["month"]},
      )
    )
  return charges


def f_skatt_due_dates(window: ForecastWindow, settings: Mapping[str, Any]) -> list[str]:
  """fSkattDueDates: the F-skatt förfallodagar inside the window, as the deadline calendar places them, moved to a banking day."""
  config = next(c for c in TAX_DEADLINE_CONFIGS if c.type == "f_skatt")
  generator_settings = cast(
    CompanySettingsForDeadlines,
    {
      "vat_registered": settings["vat_registered"] is True,
      "vat_taxable_base_over_40m": settings["vat_taxable_base_over_40m"] is True,
      "preliminary_tax_first_due_date": settings.get("preliminary_tax_first_due_date"),
    },
  )
  years = dict.fromkeys(int(window[edge][:4]) for edge in ("today", "end"))
  instances = [instance for year in years for instance in config.generate_dates(year, generator_settings)]
  days = [get_next_banking_day(date(i.year, i.month + 1, i.day)).isoformat() for i in instances]
  return [day for day in days if window["today"] <= day <= window["end"]]
