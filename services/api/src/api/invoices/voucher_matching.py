# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""Link an existing posted verifikat to a customer invoice as its payment row (ported early by invoicing.api.01):

- src/lib/invoices/voucher-matching-shared.ts: the row tolerances and helpers shared with the supplier side.
- src/lib/invoices/voucher-matching.ts: findMatchingVouchersForInvoice, validateVoucherForInvoiceLink and the
  linkInvoiceToVoucher wrapper.
- the `link_invoice_to_voucher(p_invoice_id, p_journal_entry_id, p_user_id, p_company_id, p_notes)` RPC (db_objects:
  invoicing, python_service; SECURITY DEFINER), statement by statement from its latest body.

The matching is accounting-method aware (company_settings.accounting_method): on faktureringsmetoden match verifikat
that CREDIT an AR account (151x); on kontantmetoden verifikat that DEBIT a liquid-funds account (19xx). No new journal
entry is created, except the RPC's FX residual verifikat (a foreign invoice settled by a plain-SEK voucher), which goes
through api.bookkeeping.engine (PLAN 4.3) as match_batch_allocate's does.

The TS helpers compute on the doubles PostgREST handed them (floats here, `Math.round(x * 100) / 100` as js_round2);
the RPC computes on Postgres numeric (Decimal, ROUND half away from zero).

RPC actor: Accounted's guard ran for a signed-in caller (JWT role anon/authenticated): a non-member got
LINK_VOUCHER_INVOICE_NOT_FOUND and the JWT sub, not p_user_id, became the payment row's user. Here a session with an
acting user (app.user_id) is that caller; a session without one is the trusted service path and takes `user_id`.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine
from api.bookkeeping.customer_invoice_underlag import anchor_customer_invoice_document
from api.bookkeeping.ledger_line_amount import document_currency, ledger_line_side_amount_in
from api.bookkeeping.rows import pg_error_message
from api.common.db.context import current_db_context
from api.common.format import format_amount
from api.common.js_error import js_str
from api.dimensions.service import coerce_dimensions_bag
from api.integrations.js_date import js_date_ms
from api.invoices.clear_settled import clear_settled_invoice_suggestions
from api.invoices.invoice_matching import CONFIDENCE, amounts_match_exact, amounts_match_fuzzy, customer_name_matches, description_mentions_reference
from api.invoices.paid_events import emit_invoice_paid_if_settled
from api.money import from_double, js_round2, round_ore, to_double
from api.reconciliation.bank_reconciliation import auto_reconcile_transaction_for_linked_voucher

log = structlog.get_logger("voucher-matching")

# ── voucher-matching-shared.ts ───────────────────────────────────────────────────────────────────────────────────

# ±90 days from the invoice's due_date as the default search window.
DEFAULT_DATE_WINDOW_DAYS = 90
# Tolerance for floating-point comparisons on monetary amounts (0.5 öre).
AMOUNT_TOLERANCE = 0.005
# Date-proximity bump applied when entry_date is within ±7 days of due_date.
DATE_PROXIMITY_BUMP = 0.05
# SQL-side filter for posted, non-storno, non-opening entries.
EXCLUDED_SOURCE_TYPES = ("opening_balance", "storno")


def round2(n: Any) -> float:
  """`Math.round(n * 100) / 100` as the double the TS kept."""
  return float(js_round2(n))


def candidate_amount_band(remaining_amount: float, invoice_total: float) -> tuple[float, float]:
  """The amount band a bank-side (19xx) candidate search is pre-filtered to: a superset of every single-line case the
  scorers accept (exact remaining, exact total, fuzzy ±1% capped at 500). Both inputs are in the invoice's currency."""
  hi = max(remaining_amount, invoice_total)
  lo = min(remaining_amount, invoice_total)
  pad = min(hi * 0.01, 500) + 0.02
  return max(0, lo - pad), hi + pad


def is_date_within_days(a: Any, b: Any, days: int) -> bool:
  ad = js_date_ms(str(a)) if a is not None else None
  bd = js_date_ms(str(b)) if b is not None else None
  if ad is None or bd is None:
    return False
  return abs(ad - bd) <= days * 24 * 3600 * 1000


# ── voucher-matching.ts ──────────────────────────────────────────────────────────────────────────────────────────

# AR account range (Kundfordringar, all 151x), used on faktureringsmetoden.
AR_ACCOUNT_PREFIX = "151"
# Liquid-funds range (Kassa och bank, BAS class 19), used on kontantmetoden.
CASH_ACCOUNT_PREFIX = "19"

type VoucherLinkErrorCode = Literal[
  "LINK_VOUCHER_INVOICE_NOT_FOUND",
  "LINK_VOUCHER_VOUCHER_NOT_FOUND",
  "LINK_VOUCHER_NOT_POSTED",
  "LINK_VOUCHER_NO_AR_CREDIT",
  "LINK_VOUCHER_ALREADY_LINKED",
  "LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING",
  "LINK_VOUCHER_CURRENCY_MISMATCH",
  "LINK_VOUCHER_INVOICE_FULLY_PAID",
  "LINK_VOUCHER_DB_ERROR",
]


def _num(value: Any) -> float:
  return to_double(value) if value is not None else 0.0


def _iso(value: Any) -> str:
  return value.isoformat() if isinstance(value, date) else str(value)


async def resolve_accounting_method(session: AsyncSession, company_id: Any) -> Literal["accrual", "cash"]:
  """The company's accounting method; 'accrual' when the settings row or column is absent (as mark-paid)."""
  try:
    async with session.begin_nested():
      method = (
        await session.execute(text("SELECT accounting_method FROM company_settings WHERE company_id = CAST(:c AS uuid)"), {"c": str(company_id)})
      ).scalar_one_or_none()
  except DBAPIError as e:
    # A transient failure would silently flip a cash company to the 151x search: make the fallback visible.
    log.warning("accounting_method lookup failed; falling back to accrual", companyId=str(company_id), message=pg_error_message(e))
    method = None
  return "cash" if method == "cash" else "accrual"


def compute_remaining(invoice: Mapping[str, Any]) -> float:
  remaining = invoice.get("remaining_amount")
  if remaining is not None and not isinstance(remaining, str) and to_double(remaining) > 0:
    return to_double(remaining)
  paid = _num(invoice.get("paid_amount"))
  return max(0, round2(_num(invoice.get("total")) - paid))


def stored_remaining(invoice: Mapping[str, Any]) -> Decimal:
  """storedRemaining (voucher-matching-shared.ts at f55bc8614, ported early by banking.delta.14): what the invoice still
  owes when a verifikat is linked to it, as the link RPCs read it: the stored remaining_amount whenever there is one, a
  legitimate 0 included."""
  remaining = invoice.get("remaining_amount")
  if remaining is not None and not isinstance(remaining, str):
    return from_double(max(0.0, to_double(remaining)))
  return max(Decimal(0), round_ore(_num(invoice.get("total")) - _num(invoice.get("paid_amount"))))


def voucher_capacity(amount: Any, rows: Sequence[Mapping[str, Any]], invoice_id: Any, invoice_currency: str, *, sek_booked: bool = False) -> Decimal | None:
  """voucherCapacity's `left` (voucher-matching-shared.ts at f55bc8614, ported early by banking.delta.14): what a voucher
  whose settlement side books `amount` can still settle for the invoice, less every payment row ({invoice_id, amount,
  currency}) that points at it for ANOTHER invoice. None when it is no candidate: already linked to this invoice, carrying
  a row in another currency, read through the SEK-booked fallback while another invoice has a row on it, or nothing left."""
  if any(str(row["invoice_id"]) == str(invoice_id) for row in rows):
    return None
  if sek_booked and rows:
    return None
  if any((row["currency"] if row["currency"] is not None else "SEK") != invoice_currency for row in rows):
    return None
  used = round_ore(sum(_num(row["amount"]) for row in rows))
  left = round_ore(to_double(amount) - to_double(used))
  return left if to_double(left) > AMOUNT_TOLERANCE else None


async def find_matching_vouchers_for_invoice(
  session: AsyncSession, company_id: Any, invoice: Mapping[str, Any], *, limit: int = 10, date_window_days: int = DEFAULT_DATE_WINDOW_DAYS
) -> list[dict[str, Any]]:
  """Posted journal entries that could plausibly be the payment for this invoice, up to `limit` ranked candidates.
  Ranking mirrors findMatchingInvoices: exact amount + customer wins, then exact, then fuzzy (±1% capped at 500),
  with a small bump for date proximity to the due date."""
  remaining_amount = compute_remaining(invoice)
  if remaining_amount <= AMOUNT_TOLERANCE:
    return []

  is_cash = await resolve_accounting_method(session, company_id) == "cash"
  account_prefix = CASH_ACCOUNT_PREFIX if is_cash else AR_ACCOUNT_PREFIX
  amount_column = "debit_amount" if is_cash else "credit_amount"

  due = date.fromisoformat(_iso(invoice["due_date"])[:10])
  date_from = due - timedelta(days=date_window_days)
  date_to = due + timedelta(days=date_window_days)

  # The band moves onto amount_in_currency on a foreign invoice: debit/credit are always SEK.
  invoice_currency = document_currency(invoice.get("currency"))
  is_foreign = invoice_currency != "SEK"
  amount_floor, amount_ceil = candidate_amount_band(remaining_amount, _num(invoice.get("total")))

  line_filter = f"l.account_number LIKE :prefix AND l.{amount_column} > 0"
  params: dict[str, Any] = {
    "c": str(company_id),
    "from": date_from,
    "to": date_to,
    "prefix": f"{account_prefix}%",
    "floor": Decimal(repr(amount_floor)),
    "ceil": Decimal(repr(amount_ceil)),
    "neg_ceil": Decimal(repr(-amount_ceil)),
    "neg_floor": Decimal(repr(-amount_floor)),
    "cur": invoice_currency,
    "lim": limit * 10,
  }
  if is_foreign:
    line_filter += " AND l.currency = :cur AND l.amount_in_currency >= :neg_ceil AND l.amount_in_currency <= :ceil"
    if amount_floor > 0:
      line_filter += " AND (l.amount_in_currency >= :floor OR l.amount_in_currency <= :neg_floor)"
  else:
    line_filter += f" AND l.{amount_column} >= :floor AND l.{amount_column} <= :ceil"

  try:
    async with session.begin_nested():
      entries = (
        (
          await session.execute(
            text(f"""
              SELECT je.id, je.voucher_series, je.voucher_number, je.entry_date, je.description, je.status, je.source_type,
                     je.fiscal_period_id
                FROM journal_entries je
               WHERE je.company_id = CAST(:c AS uuid) AND je.status = 'posted'
                 AND je.entry_date >= CAST(:from AS date) AND je.entry_date <= CAST(:to AS date)
                 AND EXISTS (SELECT 1 FROM journal_entry_lines l WHERE l.journal_entry_id = je.id AND {line_filter})
               LIMIT :lim
            """),
            params,
          )
        )
        .mappings()
        .all()
      )
      lines = (
        (
          await session.execute(
            text(f"""
              SELECT l.id, l.journal_entry_id, l.account_number, l.debit_amount, l.credit_amount, l.currency, l.amount_in_currency
                FROM journal_entry_lines l
               WHERE l.journal_entry_id = ANY(CAST(:ids AS uuid[])) AND {line_filter}
               ORDER BY l.sort_order, l.id
            """),
            {**params, "ids": [str(e["id"]) for e in entries]},
          )
        )
        .mappings()
        .all()
        if entries
        else []
      )
  except DBAPIError as e:
    # Surface transient failures instead of silently rendering "no candidates".
    log.warning("voucher candidate query failed", companyId=str(company_id), invoiceId=str(invoice.get("id")), message=pg_error_message(e))
    return []

  lines_by_entry: dict[str, list[Mapping[str, Any]]] = {}
  for line in lines:
    lines_by_entry.setdefault(str(line["journal_entry_id"]), []).append(line)
  by_entry = group_matched_entries(entries, lines_by_entry, invoice_currency, is_cash=is_cash)

  if not by_entry:
    return []

  candidate_ids = list(by_entry)
  period_ids = list(dict.fromkeys(str(v[0]["fiscal_period_id"]) for v in by_entry.values()))
  try:
    async with session.begin_nested():
      linked = (
        await session.execute(
          text("""
            SELECT journal_entry_id FROM invoice_payments
             WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) AND journal_entry_id = ANY(CAST(:ids AS uuid[]))
          """),
          {"c": str(company_id), "i": str(invoice["id"]), "ids": candidate_ids},
        )
      ).scalars()
      already_linked = {str(x) for x in linked if x}
  except DBAPIError:
    already_linked = set()
  for entry_id in already_linked:
    by_entry.pop(entry_id, None)
  if not by_entry:
    return []

  # Linking is allowed in locked periods; the flag is informational. A failed lookup fails CLOSED (all locked).
  try:
    async with session.begin_nested():
      periods = (
        (await session.execute(text("SELECT id, is_closed, locked_at FROM fiscal_periods WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": period_ids}))
        .mappings()
        .all()
      )
    locked_periods = locked_period_ids(periods)
  except DBAPIError as e:
    log.warning(
      "fiscal period lock lookup failed; flagging candidates as locked",
      companyId=str(company_id),
      invoiceId=str(invoice.get("id")),
      message=pg_error_message(e),
    )
    locked_periods = set(period_ids)

  return rank_voucher_candidates(by_entry, invoice, remaining_amount, locked_periods, limit)


type MatchedEntries = dict[str, tuple[Mapping[str, Any], float, str | None]]


def group_matched_entries(
  entries: Sequence[Mapping[str, Any]], lines_by_entry: Mapping[str, Sequence[Mapping[str, Any]]], invoice_currency: str, *, is_cash: bool
) -> MatchedEntries:
  """The matched side summed per voucher in the invoice's currency (doubles, in line order), with the first matched
  line's currency label; opening-balance and storno entries and vouchers with nothing matched drop out."""
  matched_side: Literal["debit", "credit"] = "debit" if is_cash else "credit"
  by_entry: MatchedEntries = {}
  for entry in entries:
    if (entry["source_type"] or "") in EXCLUDED_SOURCE_TYPES:
      continue
    matched_total = 0.0
    line_currency: str | None = None
    for line in lines_by_entry.get(str(entry["id"]), []):
      matched = ledger_line_side_amount_in(line, invoice_currency, matched_side)
      if matched is None or matched <= 0:
        continue
      matched_total += float(matched)
      if not line_currency:
        line_currency = line["currency"]
    if matched_total <= 0:
      continue
    by_entry[str(entry["id"])] = (entry, matched_total, line_currency)
  return by_entry


def locked_period_ids(periods: Sequence[Mapping[str, Any]]) -> set[str]:
  return {str(p["id"]) for p in periods if p["is_closed"] is True or p["locked_at"] is not None}


def rank_voucher_candidates(
  by_entry: MatchedEntries, invoice: Mapping[str, Any], remaining_amount: float, locked_periods: set[str], limit: int
) -> list[dict[str, Any]]:
  """Score each grouped voucher and rank: confidence descending, then entry_date ascending (a stable sort)."""
  candidates: list[dict[str, Any]] = []
  for entry, ar_credit_total, line_currency in by_entry.values():
    scored = _score_candidate(entry, ar_credit_total, line_currency, invoice, remaining_amount)
    if scored is None:
      continue
    candidates.append(
      {
        "journal_entry_id": str(entry["id"]),
        "voucher_series": entry["voucher_series"],
        "voucher_number": entry["voucher_number"],
        "entry_date": _iso(entry["entry_date"]),
        "description": entry["description"],
        "ar_credit_amount": round2(ar_credit_total),
        "currency": invoice.get("currency"),
        "ar_line_currency": line_currency,
        "period_locked": str(entry["fiscal_period_id"]) in locked_periods,
        "confidence": scored[0],
        "match_reason": scored[1],
      }
    )
  candidates.sort(key=lambda c: (-c["confidence"], c["entry_date"]))
  return candidates[:limit]


def _score_candidate(
  entry: Mapping[str, Any], ar_credit_total: float, line_currency: str | None, invoice: Mapping[str, Any], remaining_amount: float
) -> tuple[float, str] | None:
  currency = invoice.get("currency")
  # The reasons are template strings: a NULL currency prints as "null".
  currency_text = js_str(currency)
  invoice_number = invoice.get("invoice_number")
  number_text = js_str(invoice_number)
  total = _num(invoice.get("total"))
  # The invoice number in the voucher text earns 0.99 only with an amount that settles the invoice.
  if description_mentions_reference(entry["description"], invoice_number):
    settles = amounts_match_exact(ar_credit_total, remaining_amount) or amounts_match_exact(ar_credit_total, total)
    if settles:
      return CONFIDENCE.OCR_REFERENCE_MATCH, f"Fakturanummer {number_text} omnämnt i verifikatets beskrivning och beloppet stämmer"
    return (
      CONFIDENCE.REFERENCE_AMOUNT_MISMATCH,
      f"Fakturanummer {number_text} omnämnt i verifikatets beskrivning, men beloppet ({format_amount(ar_credit_total)} {currency_text}) avviker från fakturans",
    )

  # Label guard: a matched line stamped with another document's currency belongs to some other invoice.
  if (line_currency if line_currency is not None else currency) != currency:
    return None

  exact_remaining = amounts_match_exact(ar_credit_total, remaining_amount)
  exact_total = not exact_remaining and amounts_match_exact(ar_credit_total, total)
  fuzzy_remaining = not exact_remaining and not exact_total and amounts_match_fuzzy(ar_credit_total, remaining_amount)
  customer = invoice.get("customer")
  customer_match = customer_name_matches(customer.get("name") if isinstance(customer, Mapping) else None, entry["description"], None)

  if exact_remaining and customer_match:
    confidence, reason = CONFIDENCE.EXACT_AMOUNT_CUSTOMER, f"Exakt belopp ({format_amount(ar_credit_total)} {currency_text}) och kundnamn matchar"
  elif exact_remaining:
    confidence, reason = CONFIDENCE.EXACT_AMOUNT_ONLY, f"Exakt belopp ({format_amount(ar_credit_total)} {currency_text})"
  elif exact_total and customer_match:
    confidence, reason = CONFIDENCE.FUZZY_AMOUNT_CUSTOMER, "Fakturans totalbelopp och kundnamn matchar"
  elif exact_total:
    confidence, reason = CONFIDENCE.FUZZY_AMOUNT_ONLY + 0.05, "Fakturans totalbelopp matchar"
  elif fuzzy_remaining and customer_match:
    confidence, reason = CONFIDENCE.FUZZY_AMOUNT_CUSTOMER, "Belopp nära (±1%) och kundnamn matchar"
  elif fuzzy_remaining:
    confidence, reason = CONFIDENCE.FUZZY_AMOUNT_ONLY, "Belopp nära (±1%)"
  else:
    return None

  if is_date_within_days(_iso(entry["entry_date"]), invoice.get("due_date") and _iso(invoice["due_date"]), 7):
    confidence = min(CONFIDENCE.OCR_REFERENCE_MATCH - 0.001, confidence + DATE_PROXIMITY_BUMP)
  return confidence, reason


@dataclass(slots=True)
class ValidateResult:
  ok: bool
  code: str | None = None
  details: dict[str, Any] | None = None
  ar_credit_amount: float = 0.0
  ar_line_currency: str | None = None
  voucher: Mapping[str, Any] | None = None
  remaining_after: float = 0.0
  is_fully_paid: bool = False
  payment_amount: float = 0.0


async def validate_voucher_for_invoice_link(session: AsyncSession, company_id: Any, invoice: Mapping[str, Any], journal_entry_id: str) -> ValidateResult:
  """Whether a journal entry can be linked as payment for an invoice; the staging (MCP) and commit paths share it."""
  remaining_amount = compute_remaining(invoice)
  if remaining_amount <= AMOUNT_TOLERANCE:
    return ValidateResult(ok=False, code="LINK_VOUCHER_INVOICE_FULLY_PAID")

  is_cash = await resolve_accounting_method(session, company_id) == "cash"
  account_prefix = CASH_ACCOUNT_PREFIX if is_cash else AR_ACCOUNT_PREFIX

  try:
    async with session.begin_nested():
      voucher = (
        (
          await session.execute(
            text("""
              SELECT id, voucher_series, voucher_number, entry_date, description, status, source_type, fiscal_period_id, company_id
                FROM journal_entries WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
            """),
            {"id": journal_entry_id, "c": str(company_id)},
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError:
    voucher = None
  if voucher is None:
    return ValidateResult(ok=False, code="LINK_VOUCHER_VOUCHER_NOT_FOUND")
  if voucher["status"] != "posted":
    return ValidateResult(ok=False, code="LINK_VOUCHER_NOT_POSTED", details={"status": voucher["status"]})
  if (voucher["source_type"] or "") in EXCLUDED_SOURCE_TYPES:
    return ValidateResult(ok=False, code="LINK_VOUCHER_NO_AR_CREDIT", details={"source_type": voucher["source_type"]})

  try:
    async with session.begin_nested():
      lines = (
        (
          await session.execute(
            text(
              "SELECT account_number, debit_amount, credit_amount, currency, amount_in_currency FROM journal_entry_lines"
              + " WHERE journal_entry_id = CAST(:id AS uuid)"
            ),
            {"id": journal_entry_id},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError:
    lines = []
  if not lines:
    return ValidateResult(ok=False, code="LINK_VOUCHER_NO_AR_CREDIT")

  invoice_currency = document_currency(invoice.get("currency"))
  matched_side: Literal["debit", "credit"] = "debit" if is_cash else "credit"
  ar_credit_total = 0.0
  line_currency: str | None = None
  unconvertible: tuple[str | None] | None = None
  readable_count = 0
  sek_side_total = 0.0
  foreign_label_count = 0
  for line in lines:
    if not (line["account_number"] or "").startswith(account_prefix):
      continue
    raw_side = _num(line["debit_amount"] if is_cash else line["credit_amount"])
    if invoice_currency != "SEK" and raw_side > 0:
      if line["currency"] == invoice_currency and line["amount_in_currency"] is not None:
        readable_count += 1
      elif (line["currency"] or "SEK") == "SEK":
        sek_side_total += raw_side
      else:
        foreign_label_count += 1
    matched = ledger_line_side_amount_in(line, invoice_currency, matched_side)
    if matched is None:
      if raw_side > 0 and unconvertible is None:
        unconvertible = (line["currency"],)
      continue
    if matched <= 0:
      continue
    ar_credit_total += float(matched)
    if not line_currency:
      line_currency = line["currency"]
  ar_credit_total = round2(ar_credit_total)

  if unconvertible is not None:
    # SEK-booked settlement fallback, mirroring the RPC gate.
    exchange_rate = to_double(invoice["exchange_rate"]) if invoice.get("exchange_rate") is not None else 0.0
    fallback_eligible = (
      (not is_cash or not invoice.get("journal_entry_id"))
      and readable_count == 0
      and foreign_label_count == 0
      and sek_side_total > 0
      and exchange_rate > 0
      and exchange_rate < 100000
    )
    if not fallback_eligible:
      return ValidateResult(
        ok=False, code="LINK_VOUCHER_CURRENCY_MISMATCH", details={"invoice_currency": invoice.get("currency"), "line_currency": unconvertible[0]}
      )
    sek_total = round2(sek_side_total)
    booked_sek = round2(remaining_amount * exchange_rate)
    if abs(sek_total - booked_sek) > booked_sek * 0.1:
      return ValidateResult(
        ok=False,
        code="LINK_VOUCHER_CURRENCY_MISMATCH",
        details={
          "invoice_currency": invoice.get("currency"),
          "line_currency": unconvertible[0],
          "reason": "fx_deviation_too_large",
          "expected_sek": booked_sek,
          "voucher_sek": sek_total,
        },
      )
    ar_credit_total = round2(remaining_amount)

  if ar_credit_total <= 0:
    return ValidateResult(ok=False, code="LINK_VOUCHER_NO_AR_CREDIT")

  effective = line_currency if line_currency is not None else invoice.get("currency")
  if effective != invoice.get("currency"):
    return ValidateResult(ok=False, code="LINK_VOUCHER_CURRENCY_MISMATCH", details={"invoice_currency": invoice.get("currency"), "line_currency": effective})

  if ar_credit_total > remaining_amount + AMOUNT_TOLERANCE:
    return ValidateResult(ok=False, code="LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING", details={"ar_credit": ar_credit_total, "remaining": round2(remaining_amount)})

  try:
    async with session.begin_nested():
      existing = (
        await session.execute(
          text("""
            SELECT id FROM invoice_payments
             WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) AND journal_entry_id = CAST(:je AS uuid) LIMIT 1
          """),
          {"c": str(company_id), "i": str(invoice["id"]), "je": journal_entry_id},
        )
      ).first()
  except DBAPIError:
    existing = None
  if existing is not None:
    return ValidateResult(ok=False, code="LINK_VOUCHER_ALREADY_LINKED")

  payment_amount = min(ar_credit_total, round2(remaining_amount))
  remaining_after = max(0, round2(remaining_amount - payment_amount))
  return ValidateResult(
    ok=True,
    ar_credit_amount=ar_credit_total,
    ar_line_currency=line_currency,
    voucher=voucher,
    remaining_after=remaining_after,
    is_fully_paid=remaining_after <= AMOUNT_TOLERANCE,
    payment_amount=payment_amount,
  )


# ── the link_invoice_to_voucher RPC ──────────────────────────────────────────────────────────────────────────────

_ZERO = Decimal(0)
_ONE = Decimal(1)
_HUNDRED = Decimal(100)
_MILLION = Decimal(1_000_000)
_HALF_ORE = Decimal("0.005")


def _r2(value: Decimal) -> Decimal:
  """`ROUND(x * 100) / 100` on numeric."""
  return (value * _HUNDRED).quantize(_ONE, rounding=ROUND_HALF_UP) / _HUNDRED


def _r6(value: Decimal) -> Decimal:
  return (value * _MILLION).quantize(_ONE, rounding=ROUND_HALF_UP) / _MILLION


def _fail(code: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
  out: dict[str, Any] = {"ok": False, "code": code}
  if details is not None:
    out["details"] = details
  return out


async def _one(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
  row = (await session.execute(text(sql), params)).mappings().first()
  return dict(row) if row is not None else None


async def link_invoice_to_voucher_rpc(
  session: AsyncSession,
  invoice_id: UUID | str,
  journal_entry_id: UUID | str,
  user_id: UUID | str | None,
  company_id: UUID | str,
  notes: str | None = None,
) -> dict[str, Any]:
  """The RPC: settle the customer invoice against a posted voucher's 151x credit (accrual) or 19xx debit (kontantmetoden)
  and write the invoice_payments row, in one savepoint (a failure rolls back everything it wrote)."""
  async with session.begin_nested():
    return await _link_invoice_to_voucher(session, str(invoice_id), str(journal_entry_id), user_id, str(company_id), notes)


async def _link_invoice_to_voucher(
  session: AsyncSession, invoice_id: str, journal_entry_id: str, user_id: Any, company: str, notes: str | None
) -> dict[str, Any]:
  acting_user = str(user_id) if user_id is not None else None
  ctx = current_db_context(session)
  # 0. Tenant guard: a signed-in caller may only act on its own companies, and is the payment row's user.
  if ctx is not None and ctx.user_id is not None:
    member = await _one(
      session, "SELECT 1 AS one FROM company_members WHERE user_id = CAST(:u AS uuid) AND company_id = CAST(:c AS uuid)", {"u": str(ctx.user_id), "c": company}
    )
    if member is None:
      return _fail("LINK_VOUCHER_INVOICE_NOT_FOUND")
    acting_user = str(ctx.user_id)

  if notes is not None and len(notes) > 2000:
    return _fail("LINK_VOUCHER_NOTES_TOO_LONG", {"max_length": 2000, "length": len(notes)})

  # 1. Lock the invoice for the transaction.
  await session.execute(text("SELECT public.lock_cash_account_company(CAST(:c AS uuid))"), {"c": company})
  invoice = await _one(
    session, "SELECT * FROM invoices WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE", {"i": invoice_id, "c": company}
  )
  if invoice is None:
    return _fail("LINK_VOUCHER_INVOICE_NOT_FOUND")
  if invoice["status"] not in ("sent", "overdue", "partially_paid"):
    return _fail("LINK_VOUCHER_INVOICE_FULLY_PAID", {"status": invoice["status"]})

  remaining: Decimal = invoice["remaining_amount"] if invoice["remaining_amount"] is not None else invoice["total"] - (invoice["paid_amount"] or _ZERO)
  if remaining <= _HALF_ORE:
    return _fail("LINK_VOUCHER_INVOICE_FULLY_PAID")

  # 2. Resolve the voucher.
  voucher = await _one(
    session, "SELECT * FROM journal_entries WHERE id = CAST(:je AS uuid) AND company_id = CAST(:c AS uuid)", {"je": journal_entry_id, "c": company}
  )
  if voucher is None:
    return _fail("LINK_VOUCHER_VOUCHER_NOT_FOUND")
  if voucher["status"] != "posted":
    return _fail("LINK_VOUCHER_NOT_POSTED", {"status": voucher["status"]})
  if voucher["source_type"] in ("opening_balance", "storno"):
    return _fail("LINK_VOUCHER_NO_AR_CREDIT", {"source_type": voucher["source_type"]})

  # 3. The matched amount, expressed in the invoice's currency.
  method_row = await _one(session, "SELECT accounting_method FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": company})
  accounting_method = (method_row or {}).get("accounting_method") or "accrual"
  invoice_currency = invoice["currency"] or "SEK"
  account_prefix = "19" if accounting_method == "cash" else "151"

  fx_settled = False
  fx_diff = _ZERO
  sek_side_total = _ZERO
  payment_rate: Decimal | None = None
  if invoice_currency == "SEK":
    side = "debit_amount" if accounting_method == "cash" else "credit_amount"
    agg = await _one(
      session,
      f"""
        SELECT COALESCE(SUM({side}), 0) AS total, MAX(currency) AS currency FROM journal_entry_lines
         WHERE journal_entry_id = CAST(:je AS uuid) AND account_number LIKE :prefix AND {side} > 0
      """,
      {"je": journal_entry_id, "prefix": f"{account_prefix}%"},
    )
    assert agg is not None
    ar_credit_total: Decimal = agg["total"]
    line_currency = agg["currency"]
  else:
    agg = await _one(
      session,
      """
        SELECT
          COALESCE(SUM(ABS(l.amount_in_currency)) FILTER (WHERE l.currency = :cur AND l.amount_in_currency IS NOT NULL), 0) AS ar_total,
          MAX(l.currency) FILTER (WHERE l.currency = :cur AND l.amount_in_currency IS NOT NULL) AS line_currency,
          COUNT(*) FILTER (WHERE l.currency IS DISTINCT FROM :cur OR l.amount_in_currency IS NULL) AS unreadable_count,
          MIN(l.currency) FILTER (WHERE l.currency IS DISTINCT FROM :cur OR l.amount_in_currency IS NULL) AS unreadable_currency,
          COUNT(*) FILTER (WHERE l.currency = :cur AND l.amount_in_currency IS NOT NULL) AS readable_count,
          COALESCE(SUM(CASE WHEN :method = 'cash' THEN l.debit_amount ELSE l.credit_amount END) FILTER (WHERE COALESCE(l.currency, 'SEK') = 'SEK'), 0)
            AS sek_side_total,
          COUNT(*) FILTER (WHERE (l.currency IS DISTINCT FROM :cur OR l.amount_in_currency IS NULL) AND COALESCE(l.currency, 'SEK') <> 'SEK')
            AS foreign_label_count
        FROM journal_entry_lines l
        WHERE l.journal_entry_id = CAST(:je AS uuid) AND l.account_number LIKE :prefix
          AND (CASE WHEN :method = 'cash' THEN l.debit_amount ELSE l.credit_amount END) > 0
      """,
      {"je": journal_entry_id, "cur": invoice_currency, "method": accounting_method, "prefix": f"{account_prefix}%"},
    )
    assert agg is not None
    ar_credit_total = agg["ar_total"]
    line_currency = agg["line_currency"]
    sek_side_total = agg["sek_side_total"]
    if (agg["unreadable_count"] or 0) > 0:
      rate = invoice["exchange_rate"]
      if (
        (accounting_method == "accrual" or (accounting_method == "cash" and invoice["journal_entry_id"] is None))
        and (agg["readable_count"] or 0) == 0
        and (agg["foreign_label_count"] or 0) == 0
        and sek_side_total > 0
        and rate is not None
        and rate > 0
        and rate < 100000
      ):
        sek_side_total = _r2(sek_side_total)
        booked_sek = _r2(remaining * rate)
        # The 10 % band: outside it the voucher is the wrong voucher, not an FX difference.
        if abs(sek_side_total - booked_sek) > booked_sek * Decimal("0.10"):
          return _fail(
            "LINK_VOUCHER_CURRENCY_MISMATCH",
            {
              "invoice_currency": invoice["currency"],
              "line_currency": agg["unreadable_currency"],
              "reason": "fx_deviation_too_large",
              "expected_sek": booked_sek,
              "voucher_sek": sek_side_total,
            },
          )
        fx_settled = accounting_method == "accrual"
        fx_diff = _r2(booked_sek - sek_side_total)
        ar_credit_total = _r2(remaining)
        payment_rate = _r6(sek_side_total / remaining)
      else:
        return _fail("LINK_VOUCHER_CURRENCY_MISMATCH", {"invoice_currency": invoice["currency"], "line_currency": agg["unreadable_currency"]})

  ar_credit_total = _r2(ar_credit_total)
  if ar_credit_total <= 0:
    return _fail("LINK_VOUCHER_NO_AR_CREDIT")

  # Label guard (a counterparty discriminator), on the resolved currency.
  if (line_currency if line_currency is not None else invoice_currency) != invoice_currency:
    return _fail("LINK_VOUCHER_CURRENCY_MISMATCH", {"invoice_currency": invoice["currency"], "line_currency": line_currency})

  if ar_credit_total > remaining + _HALF_ORE:
    return _fail("LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING", {"ar_credit": ar_credit_total, "remaining": _r2(remaining)})

  # 4. Re-link of the same voucher to the same invoice.
  dup = await _one(
    session,
    "SELECT 1 AS one FROM invoice_payments WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) AND journal_entry_id = CAST(:je AS uuid)",
    {"c": company, "i": invoice_id, "je": journal_entry_id},
  )
  if dup is not None:
    return _fail("LINK_VOUCHER_ALREADY_LINKED")

  # 4b. The FX residual as its own verifikat, after every guard.
  fx_entry_id: str | None = None
  fx_voucher_number: int | None = None
  if fx_settled and abs(fx_diff) > _HALF_ORE:
    fx_account_row = await _one(
      session,
      """
        SELECT l.account_number FROM journal_entry_lines l
         WHERE l.journal_entry_id = CAST(:je AS uuid) AND l.account_number LIKE :prefix AND l.credit_amount > 0
         ORDER BY l.credit_amount DESC, l.account_number ASC LIMIT 1
      """,
      {"je": journal_entry_id, "prefix": f"{account_prefix}%"},
    )
    fx_account = fx_account_row["account_number"] if fx_account_row else None
    period = await _one(
      session,
      """
        SELECT fp.id, fp.is_closed, fp.locked_at FROM fiscal_periods fp
         WHERE fp.company_id = CAST(:c AS uuid) AND CAST(:d AS date) BETWEEN fp.period_start AND fp.period_end
         ORDER BY fp.period_start DESC LIMIT 1
      """,
      {"c": company, "d": voucher["entry_date"]},
    )
    if period is None:
      return _fail(
        "LINK_VOUCHER_CURRENCY_MISMATCH",
        {"invoice_currency": invoice["currency"], "reason": "fx_residual_no_fiscal_period", "entry_date": voucher["entry_date"]},
      )
    if period["is_closed"] or period["locked_at"] is not None:
      return _fail(
        "LINK_VOUCHER_CURRENCY_MISMATCH", {"invoice_currency": invoice["currency"], "reason": "fx_residual_period_locked", "fiscal_period_id": period["id"]}
      )

    number_short = (invoice["invoice_number"] or "")[:32]
    doc_dims = coerce_dimensions_bag(invoice["default_dimensions"]) or {}
    ar_text = f"Faktura {number_short} ({invoice_currency})"

    def line(account: str | None, debit: Decimal, credit: Decimal, description: str) -> dict[str, Any]:
      return {
        "account_number": account,
        "debit_amount": debit,
        "credit_amount": credit,
        "currency": "SEK",
        "line_description": description,
        "dimensions": doc_dims,
      }

    if fx_diff > 0:
      # Settled below booked value: loss. Dr 7960 / Cr AR.
      lines = [line("7960", fx_diff, _ZERO, f"Valutakursförlust {number_short}"), line(fx_account, _ZERO, fx_diff, ar_text)]
    else:
      # Settled above booked value: gain. Dr AR / Cr 3960.
      lines = [line(fx_account, abs(fx_diff), _ZERO, ar_text), line("3960", _ZERO, abs(fx_diff), f"Valutakursvinst {number_short}")]
    entry_actor = acting_user or str(invoice["user_id"])
    draft = await engine.create_draft_entry(
      session,
      company,
      entry_actor,
      {
        "fiscal_period_id": str(period["id"]),
        "entry_date": _iso(voucher["entry_date"]),
        "description": f"Valutakursdifferens faktura {number_short}",
        "source_type": "invoice_paid",
        "voucher_series": "A",
        "lines": lines,
      },
      # The SQL inserted the invoice's stored bag (coerced) without registry validation.
      replay_dimensions=True,
    )
    fx_entry_id = str(draft["id"])
    committed = await engine.commit_entry(session, company, entry_actor, fx_entry_id, function_commit=True)
    fx_voucher_number = committed["voucher_number"]

  # 5. The advance.
  payment_amount = min(ar_credit_total, _r2(remaining))
  new_remaining = max(_ZERO, _r2(remaining - payment_amount))
  new_paid = _r2((invoice["paid_amount"] or _ZERO) + payment_amount)
  is_fully_paid = new_remaining <= _HALF_ORE
  new_status = "paid" if is_fully_paid else "partially_paid"

  # 6. Both writes.
  entry_date: date = voucher["entry_date"]
  paid_at = datetime.combine(entry_date, time(12), tzinfo=UTC) if is_fully_paid else invoice["paid_at"]
  await session.execute(
    text("""
      UPDATE invoices SET status = :s, paid_at = :pa, paid_amount = :paid, remaining_amount = :rem, updated_at = now()
       WHERE id = CAST(:i AS uuid)
    """),
    {"s": new_status, "pa": paid_at, "paid": new_paid, "rem": new_remaining, "i": invoice_id},
  )
  payment_id = (
    await session.execute(
      text("""
        INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, exchange_rate, payment_exchange_rate,
                                      journal_entry_id, transaction_id, notes)
        VALUES (CAST(:u AS uuid), CAST(:c AS uuid), CAST(:i AS uuid), :d, :amount, :cur, :rate, :prate, CAST(:je AS uuid), NULL, :notes)
        RETURNING id
      """),
      {
        "u": acting_user,
        "c": company,
        "i": invoice_id,
        "d": entry_date,
        "amount": payment_amount,
        "cur": invoice_currency,
        "rate": invoice["exchange_rate"],
        "prate": payment_rate,
        "je": journal_entry_id,
        "notes": notes,
      },
    )
  ).scalar_one()

  return {
    "ok": True,
    "payment_id": str(payment_id),
    "invoice_status": new_status,
    "paid_amount": new_paid,
    "remaining_amount": new_remaining,
    "payment_amount": payment_amount,
    "journal_entry_id": journal_entry_id,
    "currency": invoice_currency,
    "payment_date": entry_date.isoformat(),
    "fx_settled_sek": sek_side_total if fx_settled else None,
    "fx_residual_sek": fx_diff if fx_settled else None,
    "fx_journal_entry_id": fx_entry_id,
    "fx_voucher_number": fx_voucher_number,
  }


# ── linkInvoiceToVoucher (the TS wrapper) ────────────────────────────────────────────────────────────────────────


@dataclass(slots=True)
class LinkOutcome:
  ok: bool
  code: str | None = None
  details: dict[str, Any] | None = None
  result: dict[str, Any] | None = None


async def link_invoice_to_voucher(
  session: AsyncSession, user_id: Any, company_id: Any, *, invoice_id: str, journal_entry_id: str, notes: str | None = None
) -> LinkOutcome:
  """Atomically link an existing posted verifikat to an invoice (the RPC), emit invoice.paid when the link settles it in
  full, anchor the invoice PDF as underlag, auto-reconcile the bank row and retire stale suggestions."""
  try:
    rpc = await link_invoice_to_voucher_rpc(session, invoice_id, journal_entry_id, user_id, company_id, notes)
  except DBAPIError as e:
    message = pg_error_message(e)
    log.error(
      "link_invoice_to_voucher RPC error",
      companyId=str(company_id),
      userId=str(user_id),
      invoiceId=invoice_id,
      journalEntryId=journal_entry_id,
      message=message,
    )
    return LinkOutcome(ok=False, code="LINK_VOUCHER_DB_ERROR", details={"reason": message})
  if not rpc.get("ok"):
    return LinkOutcome(ok=False, code=rpc["code"], details=rpc.get("details"))

  try:
    async with session.begin_nested():
      invoice = await _one(
        session,
        """
          SELECT i.*, to_jsonb(c.*) AS customer FROM invoices i LEFT JOIN customers c ON c.id = i.customer_id
           WHERE i.id = CAST(:i AS uuid) AND i.company_id = CAST(:c AS uuid)
        """,
        {"i": invoice_id, "c": str(company_id)},
      )
  except DBAPIError:
    invoice = None
  if invoice is not None:
    await emit_invoice_paid_if_settled(
      session,
      {
        "newStatus": rpc["invoice_status"],
        "invoice": invoice,
        "paymentAmount": rpc["payment_amount"],
        "paymentDate": rpc["payment_date"],
        "userId": str(user_id),
        "companyId": str(company_id),
      },
    )

  await anchor_customer_invoice_document(session, company_id, invoice_id, str(user_id))

  reconciled_transaction_id: str | None = None
  try:
    recon = await auto_reconcile_transaction_for_linked_voucher(session, company_id, user_id, journal_entry_id, invoice_id=invoice_id)
    reconciled_transaction_id = (recon or {}).get("linkedTransactionId")
  except Exception as err:
    log.warning(
      "auto-reconcile of bank transaction after voucher link failed (non-blocking)",
      companyId=str(company_id),
      invoiceId=invoice_id,
      journalEntryId=journal_entry_id,
      reason=str(err),
    )

  if rpc["invoice_status"] == "paid":
    await clear_settled_invoice_suggestions(session, company_id, "invoice", invoice_id)

  return LinkOutcome(
    ok=True,
    result={
      "paymentId": rpc["payment_id"],
      "invoiceStatus": rpc["invoice_status"],
      "paidAmount": rpc["paid_amount"],
      "remainingAmount": rpc["remaining_amount"],
      "paymentAmount": rpc["payment_amount"],
      "journalEntryId": journal_entry_id,
      "reconciledTransactionId": reconciled_transaction_id,
    },
  )
