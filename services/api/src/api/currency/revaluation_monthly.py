"""Monthly currency revaluation (port of src/lib/bookkeeping/currency-revaluation-monthly.ts, ledger.api.09), an option
for a company that wants its monthly reports at current rates (deferred in #523 until a K3 customer asked; behind
company_settings.fx_revaluation_monthly, default off).

At a month end inside the financial year the open foreign-currency receivables and payables are valued at that day's
Riksbanken rate, the difference against their original rate is booked to 3960/7960 exactly as the balansdagen
revaluation does, and the verifikat is reversed on the first day of the next month (storno). The revaluation is always
measured from the original rate, so each month stands alone, the ledger never carries two months at once, and the
balansdagen revaluation of the year-end close is unaffected: it counts only posted revaluations, and a reversed one is
not.

The balansdag itself is refused here: the year-end close values it and keeps it (ÅRL 4 kap. 13 §).

It posts and reverses through the posting port, which hands the engine its input unchanged and, only while POSTING_EVENTS
is on, records the business events first (currency_revaluation_business_event, year_end_storno_business_event).
"""

from datetime import date
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import posting_port
from api.bookkeeping import service as bookkeeping_service
from api.common.dates import add_days_iso
from api.common.js_error import database_error_fields
from api.currency import revaluation

type MonthlyRevaluationErrorCode = Literal["FX_MONTHLY_REVALUATION_NOT_ENABLED", "FX_MONTHLY_REVALUATION_DATE_INVALID", "FX_MONTHLY_REVALUATION_EXISTS"]


class MonthlyRevaluationError(Exception):
  def __init__(self, code: MonthlyRevaluationErrorCode, message: str) -> None:
    super().__init__(message)
    self.message = message
    self.name = "MonthlyRevaluationError"
    self.code: MonthlyRevaluationErrorCode = code


class MonthlyRevaluationResult(TypedDict):
  entry: Any
  reversal: Any
  preview: revaluation.CurrencyRevaluationPreviewWithExclusions


def is_month_end(iso: str) -> bool:
  """Whether `iso` is the last day of its month."""
  return add_days_iso(iso, 1)[8:10] == "01"


def assert_month_end_inside_period(month_end: str, period_start: str, period_end: str) -> None:
  """A month end strictly inside [period_start, period_end): the balansdag belongs to the year-end close."""
  if not is_month_end(month_end) or month_end < period_start or month_end >= period_end:
    raise MonthlyRevaluationError(
      "FX_MONTHLY_REVALUATION_DATE_INVALID",
      f"{month_end} är inte ett månadsskifte före räkenskapsårets slut ({period_end})",
    )


def _db_cause(error: DBAPIError) -> str:
  fields = database_error_fields(error)
  return str(fields["message"]) if fields else str(error)


async def _read(session: AsyncSession, sql: str, params: dict[str, Any]) -> Any:
  """One read, its failure answered as the TS did: BookkeepingDatabaseError('check_existing_revaluation')."""
  try:
    async with session.begin_nested():
      return (await session.execute(text(sql), params)).mappings().all()
  except DBAPIError as error:
    raise bookkeeping_service.BookkeepingDatabaseError("check_existing_revaluation", _db_cause(error)) from error


async def execute_monthly_currency_revaluation(
  session: AsyncSession,
  company_id: UUID | str,
  fiscal_period_id: UUID | str,
  month_end: str,
  user_id: UUID | str,
) -> MonthlyRevaluationResult | None:
  settings = await _read(session, "SELECT fx_revaluation_monthly FROM company_settings WHERE company_id = :c", {"c": str(company_id)})
  if not settings or not settings[0]["fx_revaluation_monthly"]:
    raise MonthlyRevaluationError("FX_MONTHLY_REVALUATION_NOT_ENABLED", "Månadsvis valutaomvärdering är inte påslagen")

  periods = await _read(
    session,
    "SELECT period_start, period_end FROM fiscal_periods WHERE id = CAST(:p AS uuid) AND company_id = :c",
    {"p": str(fiscal_period_id), "c": str(company_id)},
  )
  if len(periods) != 1:
    raise bookkeeping_service.BookkeepingDatabaseError("check_existing_revaluation", "not found")
  period = periods[0]
  assert_month_end_inside_period(month_end, period["period_start"].isoformat(), period["period_end"].isoformat())

  # One revaluation per month end, reversed or not.
  existing = await _read(
    session,
    """
    SELECT count(*) AS n FROM journal_entries
     WHERE company_id = :c AND fiscal_period_id = CAST(:p AS uuid) AND source_type = 'currency_revaluation'
       AND entry_date = :d AND status IN ('posted', 'reversed')
    """,
    {"c": str(company_id), "p": str(fiscal_period_id), "d": date.fromisoformat(month_end)},
  )
  if (existing[0]["n"] or 0) > 0:
    raise MonthlyRevaluationError("FX_MONTHLY_REVALUATION_EXISTS", f"Valutaomvärdering per {month_end} finns redan")

  scope = await revaluation.require_fx_exposure_scope(session, company_id)
  preview = await revaluation.preview_currency_revaluation(session, company_id, month_end, scope=scope)
  if len(preview["missingClosingRates"]) > 0:
    raise revaluation.ClosingRateUnavailableError(preview["missingClosingRates"])
  if len(preview["items"]) == 0 or len(preview["lines"]) == 0:
    return None

  entry = await posting_port.post_journal_entry(
    session,
    company_id,
    user_id,
    event=lambda: revaluation.currency_revaluation_business_event(
      fiscal_period_id=str(fiscal_period_id),
      closing_date=month_end,
      net_effect=preview["netEffect"],
      link_basis=dict(posting_port.link_basis_columns("user_created")),
    ),
    input_={
      "fiscal_period_id": str(fiscal_period_id),
      "entry_date": month_end,
      "description": f"Omvärdering utländsk valuta {month_end} (månadsskifte)",
      "source_type": "currency_revaluation",
      "voucher_series": "A",
      "lines": preview["lines"],
    },
  )

  reversal_date = add_days_iso(month_end, 1)
  reversal = await posting_port.reverse_journal_entry(
    session,
    company_id,
    user_id,
    entry_id=str(entry["id"]),
    reversal_date=reversal_date,
    event=lambda: posting_port.year_end_storno_business_event(
      fiscal_period_id=str(fiscal_period_id), occurred_on=reversal_date, link_basis=posting_port.link_basis_columns("user_created")
    ),
  )

  return {"entry": entry, "reversal": reversal, "preview": preview}
