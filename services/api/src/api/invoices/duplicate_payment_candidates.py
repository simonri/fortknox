"""src/lib/invoices/duplicate-payment-candidates.ts (ported early by invoicing.api.01): the unlinked business bank
rows that could already be the payment of an invoice, for the mark-paid duplicate-payment advisories.

Customer side: inbound rows (amount > 0) found by the first distinctive word of the customer's name in merchant_name
OR description, banded per currency (duplicate_guard_currency), scored by OCR / name / amount; when that finds
nothing, the Bankgirot aggregate sweep (a larger kronor row whose excess is exactly one to three other open invoices).
Supplier side: outbound rows (amount < 0), the same sweep and scorer, no aggregate sweep.

The TS ran one PostgREST query per currency sweep with the currency predicate and the name probe in one `.or()`;
here each sweep is one SQL statement with the needle bound as an ILIKE parameter (letters and digits only, so it
cannot widen on a wildcard).
"""

import math
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal, NotRequired, TypedDict

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.duplicate_guard_currency import currency_sql, invoice_amount_sek, magnitudes_within_tolerance, normalize_currency_code, plan_amount_sweeps
from api.invoices.duplicate_payment_guard import (
  COUNTERPARTY_NEEDLE_SHAPE,
  DUPLICATE_AMOUNT_TOLERANCE_PCT,
  DUPLICATE_DATE_WINDOW_DAYS,
  counterparty_needle,
  counterparty_search_terms,
  normalize_ocr_reference,
)
from api.invoices.ocr_keys import MIN_REFERENCE_KEY_DIGITS, distinctive_reference_keys
from api.money import from_double, js_math_round, round_ore, to_double
from api.reconciliation.covering_set import find_exact_covering_set
from api.transactions.booking_duplicate import resolve_transaction_amount_sek

log = structlog.get_logger("invoices/duplicate-payment-candidates")

type DuplicatePaymentMatchReason = Literal["ocr_exact", "name_amount_fuzzy", "amount_only", "aggregate_exact", "already_booked"]


class DuplicatePaymentCandidate(TypedDict):
  id: str
  date: str
  amount: Any
  description: str | None
  merchant_name: str | None
  reference: str | None
  journal_entry_id: str | None
  match_reason: DuplicatePaymentMatchReason
  match_confidence: float
  aggregate_invoice_numbers: NotRequired[list[str]]


_MATCH_REASON_RANK: dict[str, int] = {"already_booked": 0, "ocr_exact": 1, "aggregate_exact": 2, "name_amount_fuzzy": 3, "amount_only": 4}
_MATCH_REASON_CONFIDENCE: dict[str, float] = {"already_booked": 0.85, "ocr_exact": 0.99, "aggregate_exact": 0.9, "name_amount_fuzzy": 0.7, "amount_only": 0.5}

_MIN_OCR_DIGITS = MIN_REFERENCE_KEY_DIGITS
_AGGREGATE_DATE_WINDOW_DAYS = 7
_AGGREGATE_MAX_OTHER_INVOICES = 3
_AGGREGATE_MAX_ROWS = 40
_AGGREGATE_MAX_OPEN_INVOICES = 200
_DAY_MS = 24 * 3600 * 1000

_ROW_COLUMNS = (
  "id::text AS id, date, amount, description, merchant_name, reference, journal_entry_id::text AS journal_entry_id, currency, amount_sek, exchange_rate"
)


def _date_ms(value: Any) -> float:
  """`new Date(value).getTime()` for a YYYY-MM-DD (UTC midnight) or ISO timestamp; NaN when unparseable."""
  if isinstance(value, datetime):
    return value.timestamp() * 1000
  if isinstance(value, date):
    return datetime(value.year, value.month, value.day, tzinfo=UTC).timestamp() * 1000
  s = str(value)
  try:
    if len(s) == 10:
      d = date.fromisoformat(s)
      return datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp() * 1000
    parsed = datetime.fromisoformat(s.replace("Z", "+00:00"))
  except ValueError:
    return math.nan
  if parsed.tzinfo is None:
    parsed = parsed.replace(tzinfo=UTC)
  return parsed.timestamp() * 1000


def _iso_day(ms: float) -> str:
  """`new Date(ms).toISOString().split('T')[0]`."""
  return (datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=ms)).date().isoformat()


def _window(payment_date: str, days: int) -> tuple[str, str]:
  date_ms = _date_ms(payment_date)
  if math.isnan(date_ms):
    # new Date(NaN).toISOString() throws a RangeError in the TS.
    raise ValueError("Invalid time value")
  return _iso_day(date_ms - days * _DAY_MS), _iso_day(date_ms + days * _DAY_MS)


def _row_out(row: Mapping[str, Any]) -> dict[str, Any]:
  out = dict(row)
  if isinstance(out.get("date"), date):
    out["date"] = out["date"].isoformat()
  return out


async def find_duplicate_payment_candidates_for_invoice(
  session: AsyncSession, *, company_id: Any, invoice: Mapping[str, Any], payment_amount: Any, payment_date: str
) -> list[DuplicatePaymentCandidate]:
  """Unlinked inbound business bank rows that could be the payment of this customer invoice. `invoice` carries
  invoice_number, customer_name, currency, total, total_sek, exchange_rate; `payment_amount` is in its currency."""
  payment_currency = normalize_currency_code(invoice.get("currency"))

  async def aggregate() -> list[DuplicatePaymentCandidate]:
    if payment_currency != "SEK":
      return []
    return await _run_aggregate_sweep(
      session, company_id=company_id, invoice_number=invoice.get("invoice_number"), payment_amount=payment_amount, payment_date=payment_date
    )

  needle = counterparty_needle(invoice.get("customer_name"))
  if not needle:
    return await aggregate()

  rows = await _sweep_by_counterparty(
    session,
    company_id=company_id,
    direction="inbound",
    needle=needle,
    reference={
      "amount": payment_amount,
      "currency": payment_currency,
      "sek": invoice_amount_sek(payment_amount, payment_currency, invoice.get("total"), invoice.get("total_sek"), invoice.get("exchange_rate")),
    },
    payment_date=payment_date,
    log_context={"companyId": str(company_id), "invoiceNumber": invoice.get("invoice_number")},
  )
  if not rows:
    return await aggregate()

  return _rank_candidates(
    rows, invoice_ocrs=distinctive_reference_keys(invoice.get("invoice_number")), search_terms=counterparty_search_terms(invoice.get("customer_name"))
  )


async def find_duplicate_payment_candidates_for_supplier_invoice(
  session: AsyncSession, *, company_id: Any, invoice: Mapping[str, Any], payment_amount: Any, payment_date: str
) -> list[DuplicatePaymentCandidate]:
  """Supplier-side twin: unlinked outbound business bank rows that could be the payment of this supplier invoice.
  `invoice` carries supplier_invoice_number, payment_reference, supplier_name, currency, total, total_sek,
  exchange_rate."""
  needle = counterparty_needle(invoice.get("supplier_name"))
  if not needle:
    log.warning(
      "duplicate-payment guard skipped",
      reason="unusable_supplier_name" if invoice.get("supplier_name") else "missing_supplier_name",
      companyId=str(company_id),
      supplierInvoiceNumber=invoice.get("supplier_invoice_number"),
    )
    return []
  payment_currency = normalize_currency_code(invoice.get("currency"))
  rows = await _sweep_by_counterparty(
    session,
    company_id=company_id,
    direction="outbound",
    needle=needle,
    reference={
      "amount": payment_amount,
      "currency": payment_currency,
      "sek": invoice_amount_sek(payment_amount, payment_currency, invoice.get("total"), invoice.get("total_sek"), invoice.get("exchange_rate")),
    },
    payment_date=payment_date,
    log_context={"companyId": str(company_id), "supplierInvoiceNumber": invoice.get("supplier_invoice_number")},
  )
  if not rows:
    return []
  return _rank_candidates(
    rows,
    invoice_ocrs=_ocr_keys([invoice.get("payment_reference"), invoice.get("supplier_invoice_number")]),
    search_terms=counterparty_search_terms(invoice.get("supplier_name")),
  )


async def _sweep_by_counterparty(
  session: AsyncSession,
  *,
  company_id: Any,
  direction: Literal["inbound", "outbound"],
  needle: str,
  reference: Mapping[str, Any],
  payment_date: str,
  log_context: Mapping[str, Any],
) -> list[dict[str, Any]]:
  if not COUNTERPARTY_NEEDLE_SHAPE.fullmatch(needle):
    log.warning("duplicate-payment guard skipped", reason="unsafe_needle", **log_context)
    return []
  plan = plan_amount_sweeps(reference, DUPLICATE_AMOUNT_TOLERANCE_PCT)
  sweeps = plan["sweeps"]
  if not sweeps:
    return []
  if plan["crossCurrencyUnverifiable"]:
    log.warning(
      "duplicate-payment guard: cross-currency candidates not evaluated", reason="invoice_missing_sek_value", currency=reference["currency"], **log_context
    )

  date_low, date_high = _window(payment_date, DUPLICATE_DATE_WINDOW_DAYS)
  band = (
    "amount > 0 AND amount >= :lo AND amount <= :hi"
    if direction == "inbound"
    else "amount < 0 AND amount >= -CAST(:hi AS numeric) AND amount <= -CAST(:lo AS numeric)"
  )
  merged: dict[str, dict[str, Any]] = {}
  for sweep in sweeps:
    result = await session.execute(
      text(f"""
        SELECT {_ROW_COLUMNS} FROM transactions
         WHERE company_id = CAST(:c AS uuid) AND is_business = true AND invoice_id IS NULL AND supplier_invoice_id IS NULL
           AND {band}
           AND date >= CAST(CAST(:dlo AS text) AS date) AND date <= CAST(CAST(:dhi AS text) AS date)
           AND {currency_sql(sweep["currency"])}
           AND (merchant_name ILIKE :needle OR description ILIKE :needle)
         ORDER BY date DESC LIMIT 5
      """),
      {"c": str(company_id), "lo": sweep["low"], "hi": sweep["high"], "dlo": date_low, "dhi": date_high, "needle": f"%{needle}%"},
    )
    for row in result.mappings().all():
      merged.setdefault(row["id"], _row_out(row))

  kept = [row for row in merged.values() if magnitudes_within_tolerance(reference, _row_amount(row), DUPLICATE_AMOUNT_TOLERANCE_PCT)]
  # Stable sort by date descending (ties keep the merge order, as the TS comparator returned 0).
  kept.sort(key=lambda row: row["date"], reverse=True)
  return kept[:5]


def _ocr_keys(values: list[str | None]) -> list[str]:
  """Normalised OCR keys worth comparing: digits only, at least four, deduplicated in first-seen order."""
  keys = [normalize_ocr_reference(v) for v in values]
  return list(dict.fromkeys(k for k in keys if len(k) >= _MIN_OCR_DIGITS))


def _rank_candidates(rows: list[dict[str, Any]], *, invoice_ocrs: list[str], search_terms: list[str]) -> list[DuplicatePaymentCandidate]:
  candidates: list[DuplicatePaymentCandidate] = []
  for row in rows:
    reason = _score_candidate(row, invoice_ocrs, search_terms)
    candidates.append(
      {
        "id": row["id"],
        "date": row["date"],
        "amount": row["amount"],
        "description": row.get("description"),
        "merchant_name": row.get("merchant_name"),
        "reference": row.get("reference"),
        "journal_entry_id": row.get("journal_entry_id"),
        "match_reason": reason,
        "match_confidence": _MATCH_REASON_CONFIDENCE[reason],
      }
    )
  candidates.sort(key=lambda c: _MATCH_REASON_RANK[c["match_reason"]])
  return candidates


async def _run_aggregate_sweep(
  session: AsyncSession, *, company_id: Any, invoice_number: str | None, payment_amount: Any, payment_date: str
) -> list[DuplicatePaymentCandidate]:
  try:
    async with session.begin_nested():
      return await _find_aggregate_candidates(
        session, company_id=company_id, invoice_number=invoice_number, payment_amount=payment_amount, payment_date=payment_date
      )
  except Exception as err:
    # Advisory guard: a failed sweep must never block "Markera som betald"; logged so the blind spot is visible.
    log.warning("duplicate-payment guard: aggregate sweep failed", companyId=str(company_id), invoiceNumber=invoice_number, error=str(err))
    return []


async def _find_aggregate_candidates(
  session: AsyncSession, *, company_id: Any, invoice_number: str | None, payment_amount: Any, payment_date: str
) -> list[DuplicatePaymentCandidate]:
  payment = round_ore(payment_amount)
  if not payment > 0:
    return []
  date_ms = _date_ms(payment_date)
  if math.isnan(date_ms):
    return []
  date_low = _iso_day(date_ms - _AGGREGATE_DATE_WINDOW_DAYS * _DAY_MS)
  date_high = _iso_day(date_ms + _AGGREGATE_DATE_WINDOW_DAYS * _DAY_MS)

  rows = [
    _row_out(r)
    for r in (
      await session.execute(
        text("""
          SELECT id::text AS id, date, amount, description, merchant_name, reference FROM transactions
           WHERE company_id = CAST(:c AS uuid) AND is_business = true AND invoice_id IS NULL AND supplier_invoice_id IS NULL AND journal_entry_id IS NULL
             AND (currency IS NULL OR currency = 'SEK') AND amount > :payment
             AND date >= CAST(CAST(:dlo AS text) AS date) AND date <= CAST(CAST(:dhi AS text) AS date)
           ORDER BY date DESC LIMIT :lim
        """),
        {"c": str(company_id), "payment": payment, "dlo": date_low, "dhi": date_high, "lim": _AGGREGATE_MAX_ROWS},
      )
    )
    .mappings()
    .all()
  ]
  if not rows:
    return []

  others_sql = """
    SELECT id::text AS id, invoice_number, remaining_amount, total, due_date FROM invoices
     WHERE company_id = CAST(:c AS uuid) AND document_type = 'invoice' AND credited_invoice_id IS NULL
       AND status IN ('sent', 'overdue', 'partially_paid') AND remaining_amount > 0 AND (currency IS NULL OR currency = 'SEK')
  """
  params: dict[str, Any] = {"c": str(company_id), "lim": _AGGREGATE_MAX_OPEN_INVOICES}
  if invoice_number:
    # PostgREST .neq: invoice_number <> x (a NULL invoice_number is excluded too, as in SQL).
    others_sql += " AND invoice_number <> :n"
    params["n"] = invoice_number
  others_sql += " ORDER BY due_date ASC NULLS LAST LIMIT :lim"
  others = [
    dict(r)
    for r in (await session.execute(text(others_sql), params)).mappings().all()
    if r["invoice_number"] and to_double(r["remaining_amount"] if r["remaining_amount"] is not None else (r["total"] or 0)) > 0
  ]
  if not others:
    return []

  candidates: list[DuplicatePaymentCandidate] = []
  for row in rows:
    residual = round_ore(to_double(row["amount"]) - to_double(payment))
    if not residual > 0:
      continue
    row_ms = _date_ms(row["date"])
    pool = [
      {
        "id": inv["id"],
        "amount": to_double(inv["remaining_amount"] if inv["remaining_amount"] is not None else (inv["total"] or 0)),
        "date_distance_days": (
          js_math_round(abs(_date_ms(inv["due_date"]) - row_ms) / _DAY_MS) if inv["due_date"] and not math.isnan(row_ms) else _AGGREGATE_DATE_WINDOW_DAYS
        ),
        "invoiceNumber": inv["invoice_number"],
      }
      for inv in others
    ]
    covering = find_exact_covering_set(residual, pool, max_size=_AGGREGATE_MAX_OTHER_INVOICES)
    if not covering:
      continue
    candidates.append(
      {
        "id": row["id"],
        "date": row["date"],
        "amount": from_double(to_double(row["amount"])),
        "description": row.get("description"),
        "merchant_name": row.get("merchant_name"),
        "reference": row.get("reference"),
        "journal_entry_id": None,
        "match_reason": "aggregate_exact",
        "match_confidence": _MATCH_REASON_CONFIDENCE["aggregate_exact"],
        "aggregate_invoice_numbers": [s["invoiceNumber"] for s in covering],
      }
    )
    if len(candidates) >= 5:
      break
  return candidates


def _row_amount(row: Mapping[str, Any]) -> dict[str, Any]:
  return {
    "amount": to_double(row["amount"]),
    "currency": normalize_currency_code(row.get("currency")),
    "sek": resolve_transaction_amount_sek(
      {"amount": row["amount"], "currency": row.get("currency"), "amount_sek": row.get("amount_sek"), "exchange_rate": row.get("exchange_rate")}
    ),
  }


def _score_candidate(row: Mapping[str, Any], invoice_ocrs: list[str], search_terms: list[str]) -> DuplicatePaymentMatchReason:
  # Booked-ness decides the REMEDY, so it outranks every match-strength signal.
  if row.get("journal_entry_id"):
    return "already_booked"
  if invoice_ocrs and row.get("reference"):
    row_ocr = normalize_ocr_reference(row["reference"])
    if row_ocr and row_ocr in invoice_ocrs:
      return "ocr_exact"
  if search_terms:
    haystack = f"{row.get('description') or ''} {row.get('merchant_name') or ''}".lower()
    if any(term in haystack for term in search_terms):
      return "name_amount_fuzzy"
  return "amount_only"
