"""Särskild löneskatt på pensionskostnader (src/lib/bokslut/tax-provision/sarskild-loneskatt-calculator.ts)."""

from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.entry_lines import fetch_entry_lines
from api.bookkeeping.slp_lines import SLP_RATE
from api.common.js_json import js_number
from api.money import from_double, js_math_round, js_round2, round_ore, to_double
from api.tax.ink2.balances import amount_of

_PENSION_ACCOUNTS = [f"741{digit}" for digit in range(10)]
_SLP_ACCOUNT = "7533"


def _net_debit(rows: Iterable[Mapping[str, Any]]) -> Decimal:
  return sum((amount_of(row["debit_amount"]) - amount_of(row["credit_amount"]) for row in rows), Decimal(0))


async def calculate_sarskild_loneskatt(
  session: AsyncSession, company_id: UUID, fiscal_period_id: str, input_: Mapping[str, Any] | None = None
) -> dict[str, Any] | None:
  """The SLP proposal, or None when nothing is owed. SLP gäller arbetsgivares kostnader för avtalspension samt pensionsavsättningar
  (men inte allmän pension som finansieras av arbetsgivaravgifterna): counted on 7410-7419 (tjänstepensionspremier).

  `input_.manualAdjustment` includes pensionsavsättningar made on 2210 that are not in 7410-7419: common when companies book
  direct to the avsättningskonto rather than via a cost account."""
  try:
    # Reversed originals count beside their posted storno, for pension costs and booked SLP alike, as in the ledger reports.
    rows = await fetch_entry_lines(
      session,
      line_columns="account_number, debit_amount, credit_amount",
      filter_entries=lambda q: q.eq("company_id", company_id).eq("fiscal_period_id", fiscal_period_id).in_("status", ["posted", "reversed"]),
      filter_lines=lambda q: q.in_("account_number", [*_PENSION_ACCOUNTS, _SLP_ACCOUNT]),
      attach_entries_as=None,
    )
  except Exception as error:
    raise RuntimeError(f"Failed to fetch pension costs: {error}") from error

  pension_costs = _net_debit(row for row in rows if row["account_number"] != _SLP_ACCOUNT)
  # Premiums flagged apply_slp on supplier invoices have already booked their 7533/2514 pair during the year: subtracting them
  # leaves the unprovisioned remainder, never below zero.
  already_posted = _net_debit(row for row in rows if row["account_number"] == _SLP_ACCOUNT)

  manual_adjustment = amount_of((input_ or {}).get("manualAdjustment"))
  base = max(Decimal(0), pension_costs + manual_adjustment)
  slp = max(0, int(js_math_round(to_double(base) * SLP_RATE - to_double(already_posted))))
  if slp == 0:
    return None

  slp_already_posted = round_ore(already_posted)
  described = f"SLP 24,26 % på {js_number(to_double(base))} kr pensionskostnader"
  if already_posted > 0:
    described += f", minus {js_number(to_double(slp_already_posted))} kr redan bokförd SLP"
  return {
    "kind": "sarskild_loneskatt",
    "label": "Särskild löneskatt på pensionskostnader (24,26 %)",
    "description": "Debet 7533, kredit 2514.",
    "amount": slp,
    "lines": [
      {"account_number": _SLP_ACCOUNT, "debit_amount": slp, "credit_amount": 0, "line_description": described},
      {"account_number": "2514", "debit_amount": 0, "credit_amount": slp, "line_description": "Beräknad särskild löneskatt på pensionskostnader"},
    ],
    "warnings": [],
    "computation": {
      "pensionCostsBooked": js_round2(pension_costs),
      "manualAdjustment": manual_adjustment,
      "base": base,
      "rate": from_double(SLP_RATE),
      "slpAlreadyPosted": slp_already_posted,
      "slpAmount": slp,
    },
  }
