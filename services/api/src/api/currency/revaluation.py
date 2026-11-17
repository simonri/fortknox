"""Currency revaluation at balansdagen (port of src/lib/bookkeeping/currency-revaluation.ts, ledger.api.07).

ÅRL 4 kap. 13 § values the monetary items on the balance sheet at the closing-date rate: open foreign-currency
receivables (1510) and payables (2440) are revalued and the difference posted to 3960 (orealiserade kursvinster) or
7960 (orealiserade kursförluster) as one verifikat with source_type 'currency_revaluation'.

The TS computed in doubles (`Math.round(x * 100) / 100` per item, `+=` accumulators, one final rounding), so the
arithmetic here runs on floats exactly as the TS did and only the results become Decimals (`from_double`, the digits
`String(n)` printed). The owner functions are read as module attributes at call time (the reports reskontra helpers,
the bookkeeping engine and error classes, the Riksbanken rate), so a stub is replaced in one place when its owner lands.
"""

import math
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import service as bookkeeping_service
from api.common.js_error import database_error_fields
from api.common.shared_types import CreateJournalEntryLineInput, Currency, JournalEntry, RevaluationItem
from api.currency import riksbanken
from api.money import from_double, js_math_round
from api.reports import service as reports_service

FX_CLOSING_RATE_UNAVAILABLE = "FX_CLOSING_RATE_UNAVAILABLE"


class MissingClosingRate(TypedDict):
  """A currency whose balansdagen rate could not be established."""

  currency: Currency
  date: str


class ClosingRateUnavailableError(Exception):
  """Raised when the revaluation would have to invent a closing rate.

  The balansdagen valuation of monetary items (ÅRL 4 kap. 13 §) posts a real verifikat to 3960/7960, so the rate
  behind it must be a real Riksbanken observation. `code` is in the structured-error registry, so REST routes and MCP
  tools translate it without any per-caller handling (get_error_message reads `missingRates` from its own props).
  """

  def __init__(self, missing_rates: list[MissingClosingRate]) -> None:
    joined = ", ".join(f"{m['currency']} on {m['date']}" for m in missing_rates)
    super().__init__(f"No Riksbanken exchange rate available for {joined}: currency revaluation refused rather than posted from an estimated rate.")
    # The TS's own enumerable props, in its order: the `code` field, the `missingRates` parameter property, `name`.
    self.code = FX_CLOSING_RATE_UNAVAILABLE
    self.missingRates = missing_rates
    self.name = "ClosingRateUnavailableError"

  @property
  def message(self) -> str:
    return str(self.args[0])


class UnconvertedFxItem(TypedDict):
  """An open foreign-currency row that carries no exchange rate at all."""

  type: Literal["receivable", "payable"]
  source_id: str
  reference: str
  currency: Currency
  amount_in_currency: Decimal


class CurrencyRevaluationPreviewWithExclusions(TypedDict):
  """The preview plus the two exclusion channels a caller must be able to show: rows that carry no original rate
  (`unconvertedFx`, the largest unmeasured exposure, counted and returned instead of silently dropped) and currencies
  with no Riksbanken observation for the closing date (`missingClosingRates`)."""

  items: list[RevaluationItem]
  lines: list[CreateJournalEntryLineInput]
  closingRates: dict[str, Decimal]
  totalGain: Decimal
  totalLoss: Decimal
  netEffect: Decimal
  unconvertedFx: list[UnconvertedFxItem]
  unconvertedFxCount: int
  missingClosingRates: list[MissingClosingRate]


class CurrencyRevaluationResultWithExclusions(TypedDict):
  entry: JournalEntry
  preview: CurrencyRevaluationPreviewWithExclusions


type FxExposureScope = Literal["all", "booked_only"]


class _FxSettings(TypedDict):
  accounting_method: NotRequired[str | None]
  defer_invoice_booking: NotRequired[bool | None]


def _num(value: Any) -> float:
  """`Number(value) || 0`: the double of a numeric column, 0 for null and NaN."""
  if value is None:
    return 0.0
  f = float(value)
  return 0.0 if math.isnan(f) else f


def _round2(f: float) -> float:
  """`Math.round(f * 100) / 100` on a double, kept a double for the arithmetic that follows."""
  return js_math_round(f * 100) / 100


def _has_usable_rate(rate: Any) -> bool:
  """A stored rate is usable only when present and strictly positive (`Number(rate) > 0`; NaN is not)."""
  return rate is not None and float(rate) > 0


def fx_exposure_scope(settings: _FxSettings | dict[str, Any] | None) -> FxExposureScope:
  """Which invoice rows can carry balance-sheet FX exposure for this company.

  ÅRL 4 kap. 13 § revalues monetary items ON THE BALANCE SHEET, and an invoice row only puts anything on 1510/2440
  once its registration is booked. Under #967 "Registrera men bokför inte" (and under kontantmetoden) a registered
  invoice can sit in the reskontra with nothing on the balance sheet at all. The predicate is per row ("is this one
  booked?"), never per company: kontantmetoden companies must still book their outstanding fordringar/skulder at
  balansdagen (BFL 5 kap 2 § 3 st).
  - 'booked_only': only rows carrying a registration entry are on the balance sheet (kontantmetoden, or
    faktureringsmetoden with defer_invoice_booking)
  - 'all': inline booking at issue, the historical default, legacy/SIE-imported rows included.
  """
  # No settings row: historical default (accrual, book at issue).
  if not settings:
    return "all"
  if (settings.get("accounting_method") or "accrual") != "accrual":
    return "booked_only"
  return "booked_only" if settings.get("defer_invoice_booking") else "all"


async def fetch_fx_exposure_scope(session: AsyncSession, company_id: UUID | str) -> FxExposureScope:
  """Never raises: the preview is the read-only surface and the year-end preview must still render. A settings row
  that cannot be read falls back to the historical default, which is also what a missing row means. The read runs in
  a savepoint so a refused statement leaves the surrounding transaction usable, as the PostgREST read did."""
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text("SELECT accounting_method, defer_invoice_booking FROM company_settings WHERE company_id = :c"),
            {"c": company_id},
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError:
    return "all"
  return fx_exposure_scope(dict(row) if row is not None else None)


def _row(mapping: Any) -> dict[str, Any]:
  """A table row as PostgREST returned it to the TS: uuids and dates as their text (numerics stay Decimal)."""
  out: dict[str, Any] = {}
  for key, value in mapping.items():
    if isinstance(value, UUID):
      out[key] = str(value)
    elif isinstance(value, datetime | date):
      out[key] = value.isoformat()
    else:
      out[key] = value
  return out


def _db_cause(error: DBAPIError) -> str:
  fields = database_error_fields(error)
  return str(fields["message"]) if fields else str(error)


_RECEIVABLES = """
  SELECT * FROM invoices
  WHERE company_id = :c AND document_type = 'invoice' AND currency <> 'SEK' AND status = ANY(:statuses)
  {date_ceiling}
  ORDER BY id
"""

_PAYABLES = """
  SELECT * FROM supplier_invoices
  WHERE company_id = :c AND currency <> 'SEK' AND status = ANY(:statuses)
  {date_ceiling}
  ORDER BY id
"""


async def _fetch_open(session: AsyncSession, sql: str, company_id: UUID | str, statuses: list[str], as_of_date: str | None) -> list[dict[str, Any]]:
  params: dict[str, Any] = {"c": company_id, "statuses": statuses}
  ceiling = ""
  if as_of_date is not None:
    ceiling = "AND invoice_date <= :as_of"
    params["as_of"] = date.fromisoformat(as_of_date)
  rows = await session.execute(text(sql.format(date_ceiling=ceiling)), params)
  return [_row(r) for r in rows.mappings()]


async def get_open_foreign_currency_receivables(session: AsyncSession, company_id: UUID | str, as_of_date: str | None = None) -> list[dict[str, Any]]:
  """Open foreign-currency receivables (invoices): status 'sent', 'overdue' or 'partially_paid' and non-SEK, ordered
  by id, INCLUDING rows with no exchange_rate (the caller partitions and reports them). Proformas, delivery notes and
  quotes are never receivables (document_type 'invoice' only).

  With `as_of_date` the population is measured as of that date: the date ceiling (`invoice_date <= as_of_date`) is
  unconditional, and the status widening to 'paid' applies only to a historical date (an invoice settled since was
  still open then). The caller recomputes each row's outstanding from the payment history."""
  historical = as_of_date is not None and as_of_date < reports_service.today_iso_date()
  statuses = ["sent", "overdue", "partially_paid", "paid"] if historical else ["sent", "overdue", "partially_paid"]
  try:
    return await _fetch_open(session, _RECEIVABLES, company_id, statuses, as_of_date)
  except DBAPIError as err:
    raise bookkeeping_service.BookkeepingDatabaseError("fetch_currency_receivables", _db_cause(err)) from err


async def get_open_foreign_currency_payables(session: AsyncSession, company_id: UUID | str, as_of_date: str | None = None) -> list[dict[str, Any]]:
  """Open foreign-currency payables (supplier invoices) with an open status and non-SEK currency, ordered by id,
  INCLUDING rows with no exchange_rate. `as_of_date` behaves as on the receivables side."""
  historical = as_of_date is not None and as_of_date < reports_service.today_iso_date()
  statuses = ["registered", "approved", "overdue", "partially_paid", "paid"] if historical else ["registered", "approved", "overdue", "partially_paid"]
  try:
    return await _fetch_open(session, _PAYABLES, company_id, statuses, as_of_date)
  except DBAPIError as err:
    raise bookkeeping_service.BookkeepingDatabaseError("fetch_currency_payables", _db_cause(err)) from err


def _empty_preview() -> CurrencyRevaluationPreviewWithExclusions:
  return {
    "items": [],
    "lines": [],
    "closingRates": {},
    "totalGain": Decimal(0),
    "totalLoss": Decimal(0),
    "netEffect": Decimal(0),
    "unconvertedFx": [],
    "unconvertedFxCount": 0,
    "missingClosingRates": [],
  }


def _line(account_number: str, debit: float, credit: float, description: str) -> CreateJournalEntryLineInput:
  return {
    "account_number": account_number,
    "debit_amount": from_double(_round2(debit)) if debit else Decimal(0),
    "credit_amount": from_double(_round2(credit)) if credit else Decimal(0),
    "line_description": description,
  }


async def preview_currency_revaluation(session: AsyncSession, company_id: UUID | str, closing_date: str) -> CurrencyRevaluationPreviewWithExclusions:
  """Preview the revaluation without persisting: per-item differences and the aggregated journal lines.

  Receivables (1510): closing > original is a gain (Debit 1510, Credit 3960), closing < original a loss (Credit 1510,
  Debit 7960). Payables (2440): closing > original is a loss (Debit 7960, Credit 2440), closing < original a gain
  (Debit 2440, Credit 3960).

  Never raises on a missing rate: the year-end preview must still render. Both exclusion channels come back on the
  result; execute_currency_revaluation is what refuses to post."""
  preview = _empty_preview()

  scope = await fetch_fx_exposure_scope(session, company_id)

  # Sequential where the TS ran Promise.all: one AsyncSession runs one statement at a time.
  receivables = await get_open_foreign_currency_receivables(session, company_id, closing_date)
  payables = await get_open_foreign_currency_payables(session, company_id, closing_date)

  # For a historical balansdagen the live status/paid_amount columns describe today, not the balance sheet being
  # valued: reconstruct each row's outstanding from the payment history.
  is_historical = closing_date < reports_service.today_iso_date()
  receivable_payments = (
    await reports_service.fetch_payments_as_of(session, "invoice_payments", "invoice_id", company_id, closing_date)
    if is_historical and len(receivables) > 0
    else None
  )
  payable_payments = (
    await reports_service.fetch_payments_as_of(session, "supplier_invoice_payments", "supplier_invoice_id", company_id, closing_date)
    if is_historical and len(payables) > 0
    else None
  )

  # Partition into rows we can revalue and rows with no original rate, and collect the distinct currencies of the
  # revaluable rows in first-seen order (a JS Set iterates in insertion order).
  currencies: dict[Currency, None] = {}
  unconverted_fx: list[UnconvertedFxItem] = []
  revaluable_receivables: list[tuple[dict[str, Any], float]] = []
  revaluable_payables: list[tuple[dict[str, Any], float]] = []

  for inv in receivables:
    # Deferred booking: an unbooked registration is not on 1510, so it is not a monetary item to revalue (nor
    # unmeasured exposure to report).
    if scope == "booked_only" and not inv.get("journal_entry_id"):
      continue
    # Only the OUTSTANDING amount is a monetary item at balansdagen: total - paid_amount, öre-rounded.
    total = _num(inv.get("total"))
    live = _round2(total - _num(inv.get("paid_amount")))
    outstanding = (
      float(reports_service.outstanding_as_of(inv, from_double(total), from_double(live), receivable_payments, closing_date))
      if receivable_payments is not None
      else live
    )
    # Nothing outstanding on balansdagen: nothing to revalue, no exposure.
    if outstanding <= 0:
      continue
    if not _has_usable_rate(inv.get("exchange_rate")):
      unconverted_fx.append(
        {
          "type": "receivable",
          "source_id": inv["id"],
          "reference": inv.get("invoice_number") if inv.get("invoice_number") is not None else "",
          "currency": inv["currency"],
          "amount_in_currency": from_double(outstanding),
        }
      )
      continue
    currencies[inv["currency"]] = None
    revaluable_receivables.append((inv, outstanding))

  for si in payables:
    # See the receivables note: unbooked registrations carry no 2440 balance.
    if scope == "booked_only" and not si.get("registration_journal_entry_id"):
      continue
    total = _num(si.get("total"))
    live = _num(si.get("remaining_amount"))
    outstanding = (
      float(reports_service.outstanding_as_of(si, from_double(total), from_double(live), payable_payments, closing_date))
      if payable_payments is not None
      else live
    )
    if outstanding <= 0:
      continue
    if not _has_usable_rate(si.get("exchange_rate")):
      unconverted_fx.append(
        {
          "type": "payable",
          "source_id": si["id"],
          "reference": si["supplier_invoice_number"],
          "currency": si["currency"],
          "amount_in_currency": from_double(outstanding),
        }
      )
      continue
    currencies[si["currency"]] = None
    revaluable_payables.append((si, outstanding))

  if len(currencies) == 0:
    preview["unconvertedFx"] = unconverted_fx
    preview["unconvertedFxCount"] = len(unconverted_fx)
    return preview

  # Closing rates one currency at a time through fetch_exchange_rate, the booking path: it returns None rather than
  # one of the display-only fallback constants, and with the session it reads the shared exchange_rates cache, so a
  # balansdagen rate stays reproducible.
  rate_map: dict[Currency, Decimal] = {}
  missing_closing_rates: list[MissingClosingRate] = []
  for currency in currencies:
    observed = await riksbanken.fetch_exchange_rate(currency, closing_date, session)
    rate = observed["rate"] if observed else None
    if rate is not None and rate.is_finite() and rate > 0:
      rate_map[currency] = rate
    else:
      missing_closing_rates.append({"currency": currency, "date": closing_date})

  closing_rates: dict[str, Decimal] = dict(rate_map)

  items: list[RevaluationItem] = []

  # Receivables at their outstanding amount (partial payments), mirroring the payables' remaining_amount.
  for kind, rows, reference_key in (
    ("receivable", revaluable_receivables, "invoice_number"),
    ("payable", revaluable_payables, "supplier_invoice_number"),
  ):
    for row, outstanding in rows:
      closing_rate = rate_map.get(row["currency"])
      original = row.get("exchange_rate")
      if not closing_rate or not original:
        continue
      original_rate = float(original)
      closing = float(closing_rate)
      original_sek = _round2(outstanding * original_rate)
      closing_sek = _round2(outstanding * closing)
      difference = _round2(closing_sek - original_sek)
      if abs(difference) < 0.01:
        continue
      reference = row.get(reference_key)
      if reference is None:
        reference = ""  # the receivable's `invoice_number ?? ''` (supplier_invoice_number is NOT NULL)
      items.append(
        {
          "type": kind,  # type: ignore[typeddict-item]
          "source_id": row["id"],
          "reference": reference,
          "currency": row["currency"],
          "amount_in_currency": from_double(outstanding),
          "original_rate": from_double(original_rate),
          "closing_rate": closing_rate,
          "original_sek": from_double(original_sek),
          "closing_sek": from_double(closing_sek),
          "difference_sek": from_double(difference),
        }
      )

  # Aggregated journal lines, summed in doubles as the TS did.
  debit_1510 = 0.0  # Receivable gain (revalue up)
  credit_1510 = 0.0  # Receivable loss (revalue down)
  debit_2440 = 0.0  # Payable gain (liability shrank)
  credit_2440 = 0.0  # Payable loss (liability grew)
  credit_3960 = 0.0  # Gains
  debit_7960 = 0.0  # Losses

  for item in items:
    diff = float(item["difference_sek"])
    if item["type"] == "receivable":
      if diff > 0:
        debit_1510 += diff
        credit_3960 += diff
      else:
        credit_1510 += abs(diff)
        debit_7960 += abs(diff)
    elif diff > 0:
      debit_7960 += diff
      credit_2440 += diff
    else:
      debit_2440 += abs(diff)
      credit_3960 += abs(diff)

  lines: list[CreateJournalEntryLineInput] = []
  if debit_1510 > 0:
    lines.append(_line("1510", debit_1510, 0, "Omvärdering kundfordringar: orealiserad kursvinst"))
  if credit_1510 > 0:
    lines.append(_line("1510", 0, credit_1510, "Omvärdering kundfordringar: orealiserad kursförlust"))
  if debit_2440 > 0:
    lines.append(_line("2440", debit_2440, 0, "Omvärdering leverantörsskulder: orealiserad kursvinst"))
  if credit_2440 > 0:
    lines.append(_line("2440", 0, credit_2440, "Omvärdering leverantörsskulder: orealiserad kursförlust"))
  if credit_3960 > 0:
    lines.append(_line("3960", 0, credit_3960, "Orealiserade valutakursvinster"))
  if debit_7960 > 0:
    lines.append(_line("7960", debit_7960, 0, "Orealiserade valutakursförluster"))

  total_gain = _round2(credit_3960)
  total_loss = _round2(debit_7960)
  net_effect = _round2(total_gain - total_loss)

  return {
    "items": items,
    "lines": lines,
    "closingRates": closing_rates,
    "totalGain": from_double(total_gain),
    "totalLoss": from_double(total_loss),
    "netEffect": from_double(net_effect),
    "unconvertedFx": unconverted_fx,
    "unconvertedFxCount": len(unconverted_fx),
    "missingClosingRates": missing_closing_rates,
  }


async def execute_currency_revaluation(
  session: AsyncSession,
  company_id: UUID | str,
  closing_date: str,
  fiscal_period_id: UUID | str,
  user_id: UUID | str | None = None,
) -> CurrencyRevaluationResultWithExclusions | None:
  """Post the revaluation for a fiscal period as one verifikat with source_type 'currency_revaluation' (series A).

  Returns None when nothing is to be revalued. Raises CurrencyRevaluationAlreadyExistsError when a posted revaluation
  already exists for the period (idempotency), and ClosingRateUnavailableError when any balansdagen rate is missing:
  this entry must never be computed from an estimated rate."""
  try:
    count = (
      await session.execute(
        text("""
          SELECT count(*) FROM journal_entries
          WHERE company_id = :c AND fiscal_period_id = :p AND source_type = 'currency_revaluation' AND status = 'posted'
        """),
        {"c": company_id, "p": fiscal_period_id},
      )
    ).scalar_one()
  except DBAPIError as err:
    raise bookkeeping_service.BookkeepingDatabaseError("check_existing_revaluation", _db_cause(err)) from err

  if (count or 0) > 0:
    raise bookkeeping_service.CurrencyRevaluationAlreadyExistsError()

  preview = await preview_currency_revaluation(session, company_id, closing_date)

  # Refuse before anything is posted, ahead of the empty-preview shortcut: when every currency lacks a closing rate
  # the item list is empty too, and None there would say "nothing to revalue" for "we could not value it". A partial
  # post is refused too: it would understate the FX result on 3960/7960 (ÅRL 4 kap. 13 §).
  if len(preview["missingClosingRates"]) > 0:
    raise ClosingRateUnavailableError(preview["missingClosingRates"])

  if len(preview["items"]) == 0 or len(preview["lines"]) == 0:
    return None

  entry = await bookkeeping_service.create_journal_entry(
    session,
    company_id,
    user_id if user_id is not None else company_id,
    {
      "fiscal_period_id": str(fiscal_period_id),
      "entry_date": closing_date,
      "description": f"Omvärdering utländsk valuta {closing_date}",
      "source_type": "currency_revaluation",
      "voucher_series": "A",
      "lines": preview["lines"],
    },
  )

  return {"entry": entry, "preview": preview}  # type: ignore[typeddict-item]
