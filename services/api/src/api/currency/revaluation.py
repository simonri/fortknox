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
from functools import partial
from typing import Any, Literal, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import posting_port
from api.bookkeeping import service as bookkeeping_service
from api.common.dates import today_iso_stockholm
from api.common.js_error import database_error_fields
from api.common.shared_types import CreateJournalEntryLineInput, Currency, JournalEntry, RevaluationItem
from api.companies.accounting_method import SettingsRead, require_accounting_method
from api.currency import riksbanken
from api.currency.currency_utils import sek_of_foreign
from api.money import from_double, js_math_round, round_ore_double, to_double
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


async def require_fx_exposure_scope(session: AsyncSession, company_id: UUID | str) -> FxExposureScope:
  """The exposure scope for the posting path. Unlike the preview's read above it fails closed (accounted#58): with the
  settings unreadable or missing, 'all' would revalue a kontantmetod or deferring company's unbooked rows and post a
  write-down of an account standing at zero. Raises AccountingMethodUnavailableError."""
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
  except DBAPIError as err:
    require_accounting_method(SettingsRead(data=None, error=err))
    raise
  data = dict(row) if row is not None else None
  require_accounting_method(SettingsRead(data=data))
  return fx_exposure_scope(data)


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
  historical = as_of_date is not None and as_of_date < today_iso_stockholm()
  statuses = ["sent", "overdue", "partially_paid", "paid"] if historical else ["sent", "overdue", "partially_paid"]
  try:
    return await _fetch_open(session, _RECEIVABLES, company_id, statuses, as_of_date)
  except DBAPIError as err:
    raise bookkeeping_service.BookkeepingDatabaseError("fetch_currency_receivables", _db_cause(err)) from err


async def get_open_foreign_currency_payables(session: AsyncSession, company_id: UUID | str, as_of_date: str | None = None) -> list[dict[str, Any]]:
  """Open foreign-currency payables (supplier invoices) with an open status and non-SEK currency, ordered by id,
  INCLUDING rows with no exchange_rate. `as_of_date` behaves as on the receivables side."""
  historical = as_of_date is not None and as_of_date < today_iso_stockholm()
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


def _fx_difference_line(gain_sek: float, texts: dict[str, str]) -> CreateJournalEntryLineInput:
  """fxDifferenceLine (src/lib/bookkeeping/ore-rounding.ts at f55bc8614, bookkeeping's): a gain credits 3960, a loss
  (gain <= 0) debits 7960, the amount öre-rounded with roundOre. Its body here until bookkeeping brings ore_rounding.py
  to the pin (FOLLOWUPS)."""
  amount = from_double(round_ore_double(abs(gain_sek)))
  if gain_sek > 0:
    return {"account_number": "3960", "debit_amount": Decimal(0), "credit_amount": amount, "line_description": texts["gain"]}
  return {"account_number": "7960", "debit_amount": amount, "credit_amount": Decimal(0), "line_description": texts["loss"]}


def _line(account_number: str, debit: float, credit: float, description: str) -> CreateJournalEntryLineInput:
  return {
    "account_number": account_number,
    "debit_amount": from_double(_round2(debit)) if debit else Decimal(0),
    "credit_amount": from_double(_round2(credit)) if credit else Decimal(0),
    "line_description": description,
  }


async def preview_currency_revaluation(
  session: AsyncSession,
  company_id: UUID | str,
  closing_date: str,
  *,
  scope: FxExposureScope | None = None,
) -> CurrencyRevaluationPreviewWithExclusions:
  """Preview the revaluation without persisting: per-item differences and the aggregated journal lines.

  Receivables (1510): closing > original is a gain (Debit 1510, Credit 3960), closing < original a loss (Credit 1510,
  Debit 7960). Payables (2440): closing > original is a loss (Debit 7960, Credit 2440), closing < original a gain
  (Debit 2440, Credit 3960).

  Never raises on a missing rate: the year-end preview must still render. Both exclusion channels come back on the
  result; execute_currency_revaluation is what refuses to post."""
  preview = _empty_preview()

  # The posting path passes its fail-closed scope; the preview reads its own otherwise.
  if scope is None:
    scope = await fetch_fx_exposure_scope(session, company_id)

  # Sequential where the TS ran Promise.all: one AsyncSession runs one statement at a time.
  receivables = await get_open_foreign_currency_receivables(session, company_id, closing_date)
  payables = await get_open_foreign_currency_payables(session, company_id, closing_date)

  # For a historical balansdagen the live status/paid_amount columns describe today, not the balance sheet being
  # valued: reconstruct each row's outstanding from the payment history.
  is_historical = closing_date < today_iso_stockholm()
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
          "reference": si["supplier_invoice_number"] if si["supplier_invoice_number"] is not None else "",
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
      original_sek = to_double(sek_of_foreign(outstanding, original_rate))
      closing_sek = to_double(sek_of_foreign(outstanding, closing))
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
  unrealised = {"gain": "Orealiserade valutakursvinster", "loss": "Orealiserade valutakursförluster"}
  if credit_3960 > 0:
    lines.append(_fx_difference_line(credit_3960, unrealised))
  if debit_7960 > 0:
    lines.append(_fx_difference_line(-debit_7960, unrealised))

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

  Through the posting port, which hands the engine its input unchanged and, only while POSTING_EVENTS is on, records
  ledger.currency_revaluation first (currency_revaluation_business_event).

  Returns None when nothing is to be revalued. Raises CurrencyRevaluationAlreadyExistsError when a posted revaluation
  already exists for the period (idempotency), AccountingMethodUnavailableError when the settings cannot be read
  (the scope fails closed, accounted#58), and ClosingRateUnavailableError when any balansdagen rate is missing: this
  entry must never be computed from an estimated rate."""
  # The återföring of the previous year's revaluation (source_id set, see sync_currency_revaluation_reversals) sits
  # in this year too and is not one.
  try:
    count = (
      await session.execute(
        text("""
          SELECT count(*) FROM journal_entries
          WHERE company_id = :c AND fiscal_period_id = :p AND source_type = 'currency_revaluation' AND status = 'posted'
            AND source_id IS NULL
        """),
        {"c": company_id, "p": fiscal_period_id},
      )
    ).scalar_one()
  except DBAPIError as err:
    raise bookkeeping_service.BookkeepingDatabaseError("check_existing_revaluation", _db_cause(err)) from err

  if (count or 0) > 0:
    raise bookkeeping_service.CurrencyRevaluationAlreadyExistsError()

  scope = await require_fx_exposure_scope(session, company_id)
  preview = await preview_currency_revaluation(session, company_id, closing_date, scope=scope)

  # Refuse before anything is posted, ahead of the empty-preview shortcut: when every currency lacks a closing rate
  # the item list is empty too, and None there would say "nothing to revalue" for "we could not value it". A partial
  # post is refused too: it would understate the FX result on 3960/7960 (ÅRL 4 kap. 13 §).
  if len(preview["missingClosingRates"]) > 0:
    raise ClosingRateUnavailableError(preview["missingClosingRates"])

  if len(preview["items"]) == 0 or len(preview["lines"]) == 0:
    return None

  entry = await posting_port.post_journal_entry(
    session,
    company_id,
    user_id if user_id is not None else company_id,
    event=lambda: currency_revaluation_business_event(
      fiscal_period_id=str(fiscal_period_id),
      closing_date=closing_date,
      net_effect=preview["netEffect"],
      link_basis=dict(posting_port.link_basis_columns("user_created")),
    ),
    input_={
      "fiscal_period_id": str(fiscal_period_id),
      "entry_date": closing_date,
      "description": f"Omvärdering utländsk valuta {closing_date}",
      "source_type": "currency_revaluation",
      "voucher_series": "A",
      "lines": preview["lines"],
    },
  )

  return {"entry": entry, "preview": preview}  # type: ignore[typeddict-item]


def currency_revaluation_business_event(*, fiscal_period_id: str, closing_date: str, net_effect: Any, link_basis: dict[str, Any]) -> dict[str, Any]:
  """The business event of a balansdagen revaluation (kind ledger.currency_revaluation), for the posting port: recorded
  while POSTING_EVENTS is shadow or strict, never built while it is off. Pure. The subject is the fiscal period valued,
  dated balansdagen; the amount is the net effect on the result (unrealised gains on 3960 less losses on 7960), a SEK
  magnitude, filed under finance.banking. No party: one verifikat values every open receivable and payable."""
  amount = abs(net_effect)
  return {
    "kind": "ledger.currency_revaluation",
    "category": "finance.banking",
    "occurredOn": closing_date,
    "subject": {"type": "fiscal_period", "id": fiscal_period_id},
    "currency": "SEK",
    "amount": amount,
    "amountSek": amount,
    **posting_port.posting_evidence(link_basis),
    "mappingVersion": posting_port.mapping_version("currencyRevaluation"),
    "jurisdiction": "SE",
  }


class PostedRevaluationLine(TypedDict):
  """A revaluation's lines as the återföring reads them back from the ledger."""

  account_number: str
  debit_amount: Any
  credit_amount: Any
  line_description: NotRequired[str | None]


def revaluation_reversal_lines(lines: list[PostedRevaluationLine] | list[dict[str, Any]]) -> list[CreateJournalEntryLineInput]:
  """The lines of a revaluation's återföring: every line of the posted revaluation on the opposite side,
  öre-rounded. Pure."""
  return [
    {
      "account_number": line["account_number"],
      "debit_amount": from_double(_round2(_num(line["credit_amount"]))),
      "credit_amount": from_double(_round2(_num(line["debit_amount"]))),
      "line_description": f"Återföring: {line.get('line_description') or ''}".strip(),
    }
    for line in lines
  ]


def _result_effect(lines: list[CreateJournalEntryLineInput]) -> Decimal:
  """What the lines do to the result (credit less debit on classes 3-8), öre-rounded, in doubles as the TS."""
  net = 0.0
  for line in lines:
    account_class = line["account_number"][:1]
    if "3" <= account_class <= "8":
      net += to_double(line["credit_amount"]) - to_double(line["debit_amount"])
  return from_double(_round2(net))


class CurrencyRevaluationReversals(TypedDict):
  posted: list[JournalEntry]
  """Återföringar posted now: one per revaluation that stood without one."""
  stornoed: list[str]
  """Återföringar stornoed now, because the revaluation they turned back was stornoed since."""


async def sync_currency_revaluation_reversals(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  closed_period_id: UUID | str,
  next_period: Any,
  *,
  link_basis: dict[str, Any] | None = None,
) -> CurrencyRevaluationReversals:
  """Turn the year's revaluations back on the first day of the next year (återföring, accounted#58).

  Every revaluation is measured from the ORIGINAL booking rate, and every payment door clears 1510 / 2440 at that
  rate. A balansdag revaluation left standing into the next year was therefore counted twice on 3960 / 7960. With the
  återföring the ledger is back on the original rate from the next year's first day: the closed year keeps its
  balansdag valuation (ÅRL 4 kap. 13 §), and the next year books only the difference that arises in it.

  Not a storno: the valuation was right on balansdagen, and a storno stays in its original's year (BFL 5 kap 5 §).
  The återföring is an ordinary verifikat in the next year, dated its first day, source_type currency_revaluation,
  naming the revaluation it turns back in source_id, with every line on the opposite side. Through the
  posting port, as execute_currency_revaluation; `link_basis` is the closing door's.

  Idempotent, and it keeps the pair in step: a revaluation that already has its återföring gets none again, and the
  återföring of a revaluation that has been stornoed since is stornoed. `next_period` (an async callable answering
  {id, period_start}) is resolved only when there is something to post or storno."""
  try:
    revaluation_rows = (
      (
        await session.execute(
          text("""
            SELECT id::text AS id, entry_date::text AS entry_date, status FROM journal_entries
            WHERE company_id = :c AND fiscal_period_id = :p AND source_type = 'currency_revaluation'
              AND source_id IS NULL AND status IN ('posted', 'reversed')
          """),
          {"c": company_id, "p": closed_period_id},
        )
      )
      .mappings()
      .all()
    )
  except DBAPIError as err:
    raise bookkeeping_service.BookkeepingDatabaseError("check_existing_revaluation", _db_cause(err)) from err
  if not revaluation_rows:
    return {"posted": [], "stornoed": []}

  revaluation_ids = [row["id"] for row in revaluation_rows]
  lines_of: dict[str, list[dict[str, Any]]] = {rid: [] for rid in revaluation_ids}
  try:
    for line in (
      (
        await session.execute(
          text("""
            SELECT journal_entry_id::text AS journal_entry_id, account_number, debit_amount, credit_amount, line_description
            FROM journal_entry_lines WHERE journal_entry_id = ANY(CAST(:ids AS uuid[]))
            ORDER BY sort_order, id
          """),
          {"ids": revaluation_ids},
        )
      )
      .mappings()
      .all()
    ):
      lines_of[line["journal_entry_id"]].append(dict(line))
  except DBAPIError as err:
    raise bookkeeping_service.BookkeepingDatabaseError("check_existing_revaluation", _db_cause(err)) from err

  nxt = await next_period()

  try:
    reversal_rows = (
      (
        await session.execute(
          text("""
            SELECT id::text AS id, source_id::text AS source_id FROM journal_entries
            WHERE company_id = :c AND fiscal_period_id = :p AND source_type = 'currency_revaluation' AND status = 'posted'
              AND source_id = ANY(CAST(:ids AS uuid[]))
          """),
          {"c": company_id, "p": nxt["id"], "ids": revaluation_ids},
        )
      )
      .mappings()
      .all()
    )
  except DBAPIError as err:
    raise bookkeeping_service.BookkeepingDatabaseError("check_existing_revaluation", _db_cause(err)) from err
  reversals_of: dict[str, list[str]] = {}
  for row in reversal_rows:
    reversals_of.setdefault(row["source_id"], []).append(row["id"])

  result: CurrencyRevaluationReversals = {"posted": [], "stornoed": []}
  basis = link_basis if link_basis is not None else dict(posting_port.link_basis_columns("user_created"))

  def storno_event() -> dict[str, Any]:
    return posting_port.year_end_storno_business_event(fiscal_period_id=str(nxt["id"]), occurred_on=today_iso_stockholm(), link_basis=basis)

  for revaluation in revaluation_rows:
    reversals = reversals_of.get(revaluation["id"], [])

    if revaluation["status"] != "posted":
      for entry_id in reversals:
        await posting_port.reverse_journal_entry(session, company_id, user_id, entry_id=entry_id, event=storno_event)
        result["stornoed"].append(entry_id)
      continue

    if reversals:
      continue
    lines = revaluation_reversal_lines(lines_of[revaluation["id"]])
    if not lines:
      continue

    entry = await posting_port.post_journal_entry(
      session,
      company_id,
      user_id,
      event=partial(
        currency_revaluation_business_event,
        fiscal_period_id=str(nxt["id"]),
        closing_date=str(nxt["period_start"]),
        net_effect=_result_effect(lines),
        link_basis=basis,
      ),
      input_={
        "fiscal_period_id": str(nxt["id"]),
        "entry_date": str(nxt["period_start"]),
        "description": f"Återföring omvärdering utländsk valuta {revaluation['entry_date']}",
        "source_type": "currency_revaluation",
        "source_id": revaluation["id"],
        # No voucher_series: the engine takes the company's series for currency_revaluation from its map, as new
        # year-end vouchers do.
        "lines": lines,
      },
    )
    result["posted"].append(entry)  # type: ignore[arg-type]

  return result
