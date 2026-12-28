"""The resultatrapport's rows, labels and sign, shared by its per-dimension sibling (from src/lib/reports/resultatrapport.ts:
resultatrapportRows, signedAmount; src/lib/reports/result-class-labels.ts). One definition: the two reports restated these once
and drifted apart."""

from decimal import Decimal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.reports.trial_balance import TrialBalanceRow, generate_trial_balance

# Report labels: Swedish in both locales.
RESULT_CLASS_LABELS: dict[int, str] = {
  3: "3 Rörelsens inkomster/intäkter",
  4: "4 Material- och varukostnader",
  5: "5 Övriga externa kostnader",
  6: "6 Övriga externa kostnader",
  7: "7 Personalkostnader",
  8: "8 Finansiella poster och bokslutsdispositioner",
}


async def resultatrapport_rows(
  session: AsyncSession,
  company_id: UUID | str,
  fiscal_period_id: UUID | str,
  *,
  from_date: str | None = None,
  to_date: str | None = None,
  dimensions: dict[str, str] | None = None,
) -> list[TrialBalanceRow]:
  """resultatrapportRows: the trial-balance row of every class 3-8 account in the window. 'exclude-all-year-end' and not
  'exclude-final', so it shows the same profit as the formal resultaträkning."""
  balance = await generate_trial_balance(
    session, company_id, fiscal_period_id, closing_entry="exclude-all-year-end", from_date=from_date, to_date=to_date, dimensions=dimensions
  )
  return [row for row in balance["rows"] if row["account_class"] is not None and 3 <= row["account_class"] <= 8]


def signed_amount(row: TrialBalanceRow) -> Decimal:
  """signedAmount: credit minus debit, so revenue is positive and a positive net is a profit. The window's activity and not the
  closing columns: those would report year-to-date amounts in a month's window."""
  return row["period_credit"] - row["period_debit"]
