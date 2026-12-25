"""Why a balance report does not balance, and which years never booked their result (port of
src/lib/reports/imbalance-diagnosis.ts)."""

from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.format import format_currency
from api.money import ORE_TOLERANCE, round_ore
from api.reports.trial_balance import generate_trial_balance


async def find_untransferred_results(session: AsyncSession, company_id: UUID | str, *, before_period_start: str | None = None) -> list[dict[str, Any]]:
  """findUntransferredResults: [{fiscal_period_id, period_name, pl_net}] for the years whose P&L accounts (class 3-8) do not net
  to zero although a later year exists. The latest year legitimately carries its result there until bokslut. One trial
  balance per candidate, so it runs right after an SIE import only."""
  periods = (
    await session.execute(
      text("SELECT id, name, period_start FROM fiscal_periods WHERE company_id = CAST(:c AS uuid) ORDER BY period_start"), {"c": str(company_id)}
    )
  ).all()
  culprits = []
  for period in periods[:-1]:
    if before_period_start and period.period_start.isoformat() >= before_period_start:
      continue
    balance = await generate_trial_balance(session, company_id, period.id, closing_entry="include")
    net = round_ore(
      sum((r["closing_credit"] - r["closing_debit"] for r in balance["rows"] if r["account_class"] is not None and 3 <= r["account_class"] <= 8), Decimal(0))
    )
    if abs(net) >= ORE_TOLERANCE:
      culprits.append({"fiscal_period_id": str(period.id), "period_name": period.name, "pl_net": net})
  return culprits


def build_imbalance_diagnosis(differens: Decimal) -> dict[str, Any] | None:
  """buildImbalanceDiagnosis: {differens, message}, or None below one öre."""
  rounded = round_ore(differens)
  if abs(rounded) < Decimal("0.01"):
    return None
  return {
    "differens": rounded,
    "message": (
      f"Balansrapporten balanserar inte (differens {format_currency(abs(rounded), 'SEK', minimum_fraction_digits=2)}). "
      + "Ingen orsak kunde fastställas automatiskt: kontrollera tidigare års bokslut och ingående balanser."
    ),
  }
