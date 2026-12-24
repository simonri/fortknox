"""Booking-time duplicate guard for bank transactions (ports of src/lib/transactions/booking-duplicate-detection.ts
and booking-duplicate-guard.ts, ported early by banking.api.01).

A bank movement can land in `transactions` twice (a CSV import on top of a PSD2 sync, a drifted external_id), or be
booked already through a flow that posts straight to the ledger (an invoice marked paid, a salary payout). Booking
the bank line on top creates two verifikationer for one affärshändelse (felaktig bokföring per BFL). Before a row
becomes a verifikat this looks for an already-booked sibling transaction sharing (date window, amount, account), then
for an unlinked posted voucher whose 19xx leg books the same movement. A hit is a warning: the user confirms with
force=true bound to the reviewed candidate.

Every amount comparison is in SEK (journal_entry_lines' debit/credit are SEK by construction). The arithmetic is the
TS's float arithmetic: amounts are read as PostgREST's JSON numbers.
"""

import math
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.audit.processing_history import AppendEventInput, append_processing_history_with_session
from api.bookkeeping.entry_lines import EntryLinesQuery, fetch_entry_lines
from api.bookkeeping.rows import pg_row
from api.common.invariants.account_number import is_account_number
from api.common.logger import Logger
from api.currency.currency_utils import resolve_sek_amount_or_null
from api.money import js_math_round, round_ore_double, to_double
from api.transactions.is_booked import get_primary_journal_entry_id

_IDS = bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=False)))
_DAY_MS = 24 * 3600 * 1000

# ± days a booked sibling transaction may sit from the target and still be the same movement.
SIBLING_DUPLICATE_DATE_WINDOW_DAYS = 3
# ± days a voucher may be dated from the bank line and still be the same movement.
VOUCHER_DUPLICATE_DATE_WINDOW_DAYS = 7
# ± days for naming a voucher when the target's amount cannot be verified (a rateless foreign line).
UNVERIFIED_VOUCHER_DATE_WINDOW_DAYS = 1
# BAS "kassa och bank": 1910-1919 kassa, 1920-1949 bank/giro.
BANK_ACCOUNT_LOW = 1910
BANK_ACCOUNT_HIGH = 1949


def is_bank_range_account(account: str) -> bool:
  """isBankRangeAccount: a BAS "kassa och bank" ledger, 1910-1949. Owner value copied by bookkeeping.api.16 for the
  voucher duplicate check (RULINGS 1); banking's delta of this file owns it (stubs/bookkeeping.csv)."""
  return is_account_number(account) and str(BANK_ACCOUNT_LOW) <= account <= str(BANK_ACCOUNT_HIGH)


class BookedDuplicateCandidate(TypedDict):
  transaction_id: str | None
  journal_entry_id: str
  voucher_label: str
  entry_date: str
  description: str | None
  amount: float | None
  account_number: str | None
  currency: str | None
  amount_in_currency: float | None
  amount_verified: bool
  unverified_reason: str | None


def _num(value: Any) -> float:
  """`Number(value)`: NaN for what JS would not parse."""
  if value is None:
    return 0.0
  try:
    return float(value)
  except (TypeError, ValueError):
    return math.nan


def _to_ore(amount: Any) -> float:
  """Integer öre (`Math.round(Number(amount) * 100)`): the representation-agnostic amount key."""
  n = _num(amount)
  return n if math.isnan(n) else js_math_round(n * 100)


def _date_ms(value: Any) -> float:
  """`new Date(value).getTime()` for a 'YYYY-MM-DD' (or ISO timestamp) value; NaN when unparseable."""
  if isinstance(value, datetime):
    return value.timestamp() * 1000
  if isinstance(value, date):
    return (value - date(1970, 1, 1)).days * _DAY_MS
  try:
    raw = str(value)
    if len(raw) == 10:
      return (date.fromisoformat(raw) - date(1970, 1, 1)).days * _DAY_MS
    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
      parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp() * 1000
  except (TypeError, ValueError):
    return math.nan


def _iso_day(ms: float) -> str:
  return (datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=ms)).date().isoformat()


def _day(ms: float) -> date:
  return (datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=ms)).date()


def _date_text(value: Any) -> str:
  return value.isoformat() if isinstance(value, date) else str(value)


def resolve_transaction_amount_sek(tx: Mapping[str, Any]) -> float | None:
  """A bank line's magnitude in SEK, or None when it cannot be established (a non-SEK row with neither amount_sek
  nor a positive exchange_rate). Callers treat None as "could not verify", never as "no match"."""
  amount = _num(tx.get("amount"))
  if not math.isfinite(amount):
    return None
  currency = (tx.get("currency") or "SEK").upper()
  if currency == "SEK":
    return round_ore_double(abs(amount))
  if tx.get("amount_sek") is not None:
    sek = _num(tx["amount_sek"])
    if math.isfinite(sek):
      return round_ore_double(abs(sek))
  if tx.get("exchange_rate") is not None:
    rate = _num(tx["exchange_rate"])
    if math.isfinite(rate) and rate > 0:
      return round_ore_double(abs(amount) * rate)
  return None


async def _rows(session: AsyncSession, sql: Any, params: dict[str, Any]) -> list[dict[str, Any]] | None:
  try:
    async with session.begin_nested():
      return [pg_row(r) for r in (await session.execute(sql if not isinstance(sql, str) else text(sql), params)).mappings().all()]
  except DBAPIError:
    return None


async def detect_booked_duplicate_transaction(
  session: AsyncSession, company_id: UUID | str, target: Mapping[str, Any], opts: Mapping[str, Any] | None = None
) -> BookedDuplicateCandidate | None:
  """An already-booked sibling transaction sharing (±3 day window, öre amount in the same currency, compatible cash
  account), with booked-ness from all three anchors. Fail-open (a read error answers None). Deterministic pick:
  closest date, then earliest date, then lowest id."""
  target_ore = _to_ore(target.get("amount"))
  if target_ore == 0 or math.isnan(target_ore):
    return None
  exclude_tx = set((opts or {}).get("excludeTransactionIds") or [])
  exclude_je = set((opts or {}).get("excludeJournalEntryIds") or [])
  target_currency = (target.get("currency") or "SEK").upper()

  target_ms = _date_ms(target["date"])
  if math.isnan(target_ms):
    return None
  window_ms = SIBLING_DUPLICATE_DATE_WINDOW_DAYS * _DAY_MS
  rows = await _rows(
    session,
    """
      SELECT id, date, amount, currency, amount_sek, exchange_rate, description, cash_account_id, journal_entry_id
        FROM transactions
       WHERE company_id = :c AND date >= CAST(:lo AS date) AND date <= CAST(:hi AS date) AND id <> CAST(:id AS uuid)
       ORDER BY id ASC LIMIT 500
    """,
    {"c": company_id, "lo": _day(target_ms - window_ms), "hi": _day(target_ms + window_ms), "id": str(target["id"])},
  )
  if not rows:
    return None

  target_account = None if target.get("cash_account_id") is None else str(target["cash_account_id"])

  def matches(r: dict[str, Any]) -> bool:
    if r["id"] in exclude_tx:
      return False
    if (r["currency"] or "SEK").upper() != target_currency:
      return False
    if _to_ore(r["amount"]) != target_ore:
      return False
    if target_account is not None and r["cash_account_id"] is not None and r["cash_account_id"] != target_account:
      return False
    row_ms = _date_ms(r["date"])
    return math.isfinite(row_ms) and abs(row_ms - target_ms) <= window_ms

  found = [r for r in rows if matches(r)]
  if not found:
    return None

  unanchored = [r["id"] for r in found if r["journal_entry_id"] is None]
  payments: list[dict[str, Any]] = []
  links: list[dict[str, Any]] = []
  if unanchored:
    params = {"c": company_id, "ids": unanchored}
    links = (
      await _rows(
        session,
        text("SELECT transaction_id, journal_entry_id FROM transaction_voucher_links WHERE company_id = :c AND transaction_id = ANY(:ids)").bindparams(_IDS),
        params,
      )
      or []
    )
    ip = (
      await _rows(
        session,
        text("SELECT transaction_id, journal_entry_id FROM invoice_payments WHERE company_id = :c AND transaction_id = ANY(:ids)").bindparams(_IDS),
        params,
      )
      or []
    )
    sp = (
      await _rows(
        session,
        text("SELECT transaction_id, journal_entry_id FROM supplier_invoice_payments WHERE company_id = :c AND transaction_id = ANY(:ids)").bindparams(_IDS),
        params,
      )
      or []
    )
    payments = [*ip, *sp]

  booked = [(r, je) for r in found if (je := get_primary_journal_entry_id(r, payments, links)) is not None and je not in exclude_je]
  if not booked:
    return None

  booked.sort(key=lambda x: (abs(_date_ms(x[0]["date"]) - target_ms), x[0]["date"], x[0]["id"]))
  best, best_je = booked[0]

  voucher_label = ""
  entry_date = best["date"]
  je_rows = await _rows(session, "SELECT voucher_series, voucher_number, entry_date FROM journal_entries WHERE id = CAST(:id AS uuid)", {"id": best_je})
  if je_rows and len(je_rows) == 1:
    j = je_rows[0]
    voucher_label = f"{j['voucher_series'] if j['voucher_series'] is not None else 'A'}{j['voucher_number'] if j['voucher_number'] is not None else ''}"
    entry_date = j["entry_date"] if j["entry_date"] is not None else best["date"]

  row_currency = (best["currency"] or "SEK").upper()
  best_amount_sek = _num(best["amount_sek"]) if best["amount_sek"] is not None and math.isfinite(_num(best["amount_sek"])) else None
  best_rate = _num(best["exchange_rate"]) if best["exchange_rate"] is not None and math.isfinite(_num(best["exchange_rate"])) else None
  best_sek = resolve_sek_amount_or_null(_num(best["amount"]), best_amount_sek, row_currency, best_rate)

  return {
    "transaction_id": best["id"],
    "journal_entry_id": best_je,
    "voucher_label": voucher_label,
    "entry_date": entry_date,
    "description": best["description"],
    "amount": round_ore_double(to_double(best_sek)) if best_sek is not None else None,
    "account_number": None,
    "currency": None if row_currency == "SEK" else row_currency,
    "amount_in_currency": None if row_currency == "SEK" else round_ore_double(_num(best["amount"])),
    "amount_verified": best_sek is not None,
    "unverified_reason": None if best_sek is not None else "transaction_missing_sek_value",
  }


async def detect_ledger_duplicate_voucher(
  session: AsyncSession, company_id: UUID | str, target: Mapping[str, Any], opts: Mapping[str, Any] | None = None
) -> BookedDuplicateCandidate | None:
  """An unlinked posted voucher (±7 days) whose 19xx leg on the bank line's own ledger books the same movement in
  the same direction and SEK amount; vouchers linked to another transaction or a bank-line invoice payment, and
  storno/correction entries, are excluded, except a voucher whose linking transaction is itself the target's twin.
  A target with no SEK value matches on date (±1 day), account and direction alone (amount_verified False)."""
  target_ore = _to_ore(target.get("amount"))
  if target_ore == 0 or math.isnan(target_ore):
    return None
  exclude_je = set((opts or {}).get("excludeJournalEntryIds") or [])
  target_sek = resolve_transaction_amount_sek(target)
  inbound = target_ore > 0
  target_currency = (target.get("currency") or "SEK").upper()
  target_account = None if target.get("cash_account_id") is None else str(target["cash_account_id"])

  date_ms = _date_ms(target["date"])
  if math.isnan(date_ms):
    return None
  window_ms = VOUCHER_DUPLICATE_DATE_WINDOW_DAYS * _DAY_MS
  low_date, high_date = _iso_day(date_ms - window_ms), _iso_day(date_ms + window_ms)

  # The invoice-match door resolves the account itself, fail-closed; an absent key looks it up here.
  settlement_account: str | None = (target.get("settlement_account") or "").strip() or None
  if "settlement_account" not in target and target_account:
    ca = await _rows(
      session, "SELECT ledger_account FROM cash_accounts WHERE company_id = :c AND id = CAST(:id AS uuid)", {"c": company_id, "id": target_account}
    )
    settlement_account = ca[0]["ledger_account"] if ca and len(ca) == 1 else None

  amount_column = "debit_amount" if inbound else "credit_amount"

  def filter_lines(q: EntryLinesQuery) -> EntryLinesQuery:
    scoped = q.gt(amount_column, 0)
    return (
      scoped.eq("account_number", settlement_account)
      if settlement_account
      else scoped.gte("account_number", str(BANK_ACCOUNT_LOW)).lte("account_number", str(BANK_ACCOUNT_HIGH))
    )

  try:
    lines = await fetch_entry_lines(
      session,
      entry_columns="id, entry_date, description, voucher_series, voucher_number, status, source_type, company_id",
      line_columns="account_number, debit_amount, credit_amount",
      filter_entries=lambda q: q.eq("company_id", str(company_id)).eq("status", "posted").gte("entry_date", low_date).lte("entry_date", high_date),
      filter_lines=filter_lines,
      attach_entries_as="journal_entry",
    )
  except Exception:
    return None
  if not lines:
    return None

  same_movement = [ln for ln in lines if ln["journal_entry"]["id"] not in exclude_je and ln["journal_entry"]["source_type"] not in ("storno", "correction")]
  if target_sek is None:
    unverified_ms = UNVERIFIED_VOUCHER_DATE_WINDOW_DAYS * _DAY_MS
    candidates = [ln for ln in same_movement if math.isfinite(leg_ms := _date_ms(ln["journal_entry"]["entry_date"])) and abs(leg_ms - date_ms) <= unverified_ms]
  else:
    candidates = [ln for ln in same_movement if abs(round_ore_double(_num(ln["debit_amount"] if inbound else ln["credit_amount"])) - target_sek) < 0.01]
  if not candidates:
    return None

  entry_ids = [ln["journal_entry"]["id"] for ln in candidates]
  params = {"c": company_id, "ids": entry_ids}
  tx_links = (
    await _rows(
      session,
      text(
        "SELECT id, date, amount, currency, cash_account_id, journal_entry_id FROM transactions WHERE company_id = :c AND journal_entry_id = ANY(:ids)"
      ).bindparams(_IDS),
      params,
    )
    or []
  )
  pay_links = (
    await _rows(
      session,
      text("SELECT journal_entry_id, transaction_id FROM invoice_payments WHERE company_id = :c AND journal_entry_id = ANY(:ids)").bindparams(_IDS),
      params,
    )
    or []
  )

  def linked_tx_matches_target(r: dict[str, Any]) -> bool:
    if r["id"] == str(target["id"]):
      return False
    if (r["currency"] or "SEK").upper() != target_currency:
      return False
    if _to_ore(r["amount"]) != target_ore:
      return False
    if target_account is not None and r["cash_account_id"] is not None and r["cash_account_id"] != target_account:
      return False
    linked_ms = _date_ms(r["date"])
    return math.isfinite(linked_ms) and abs(linked_ms - date_ms) <= window_ms

  linked_by_entry: dict[str, list[dict[str, Any]]] = {}
  for r in tx_links:
    if r["journal_entry_id"]:
      linked_by_entry.setdefault(r["journal_entry_id"], []).append(r)
  # Only a payment row carrying a bank transaction means "reconciled to a bank line".
  payment_linked = {r["journal_entry_id"] for r in pay_links if r["journal_entry_id"] and r["transaction_id"]}

  survivors: list[tuple[dict[str, Any], str | None]] = []
  for ln in candidates:
    entry_id = ln["journal_entry"]["id"]
    tx_rows = linked_by_entry.get(entry_id, [])
    twins = sorted(r["id"] for r in tx_rows if linked_tx_matches_target(r))
    if twins:
      survivors.append((ln, twins[0]))
      continue
    if tx_rows or entry_id in payment_linked:
      continue
    survivors.append((ln, None))
  if not survivors:
    return None

  survivors.sort(key=lambda s: (abs(_date_ms(s[0]["journal_entry"]["entry_date"]) - date_ms), s[0]["journal_entry"]["id"], s[0]["account_number"]))
  best, twin = survivors[0]
  je = best["journal_entry"]
  return {
    "transaction_id": twin,
    "journal_entry_id": je["id"],
    "voucher_label": f"{je['voucher_series'] if je['voucher_series'] is not None else 'A'}{je['voucher_number'] if je['voucher_number'] is not None else ''}",
    "entry_date": je["entry_date"],
    "description": je["description"],
    "amount": round_ore_double(_num(best["debit_amount"] if inbound else best["credit_amount"])),
    "account_number": best["account_number"],
    "currency": None,
    "amount_in_currency": None,
    "amount_verified": target_sek is not None,
    "unverified_reason": None if target_sek is not None else "transaction_missing_sek_value",
  }


async def detect_booking_duplicate(
  session: AsyncSession, company_id: UUID | str, target: Mapping[str, Any], opts: Mapping[str, Any] | None = None
) -> BookedDuplicateCandidate | None:
  """The unified guard: a booked sibling transaction first, then a ledger-only voucher; None when neither fires.
  `target` is `{id, date, amount, currency, amount_sek, exchange_rate, cash_account_id}`; `opts` the same-batch
  `{excludeTransactionIds, excludeJournalEntryIds}`."""
  sibling = await detect_booked_duplicate_transaction(session, company_id, target, opts)
  if sibling:
    return sibling
  return await detect_ledger_duplicate_voucher(session, company_id, target, opts)


def booking_target(tx: Mapping[str, Any]) -> dict[str, Any]:
  """The BookingTarget of a transactions row (the FX trio rides along: `amount` is in `currency`)."""
  return {
    "id": str(tx["id"]),
    "date": _date_text(tx["date"]),
    "amount": tx["amount"],
    "currency": tx.get("currency"),
    "amount_sek": tx.get("amount_sek"),
    "exchange_rate": tx.get("exchange_rate"),
    "cash_account_id": None if tx.get("cash_account_id") is None else str(tx["cash_account_id"]),
  }


def dismissal_payload(transaction_id: str, candidate: BookedDuplicateCandidate, via: str | None = None) -> dict[str, Any]:
  """The BankTransactionDuplicateDismissed payload (behandlingshistorik, BFNAR 2013:2)."""
  payload: dict[str, Any] = {
    "transaction_id": transaction_id,
    "dismissed_transaction_id": candidate["transaction_id"],
    "dismissed_journal_entry_id": candidate["journal_entry_id"],
    "amount_ore": int(js_math_round(candidate["amount"] * 100)) if candidate["amount"] is not None else None,
    "dismissed_currency": candidate["currency"],
    "dismissed_amount_in_currency": candidate["amount_in_currency"],
    "entry_date": candidate["entry_date"],
    "amount_verified": candidate["amount_verified"],
    "unverified_reason": candidate["unverified_reason"],
  }
  if via:
    payload["via"] = via
  return payload


async def record_duplicate_dismissal(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, transaction_id: str, payload: dict[str, Any]) -> None:
  """Append the dismissal event (raises on failure; callers log and continue)."""
  await append_processing_history_with_session(
    session,
    AppendEventInput(
      company_id=company_id,
      correlation_id=transaction_id,
      aggregate_type="BankTransaction",
      aggregate_id=transaction_id,
      event_type="BankTransactionDuplicateDismissed",
      payload=payload,
      actor={"type": "user", "id": str(user_id)},
      occurred_at=datetime.now(UTC),
    ),
  )


async def run_booking_duplicate_guard(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  target: Mapping[str, Any],
  override: Mapping[str, Any],
  log: Logger,
  *,
  exclude: Mapping[str, Any] | None = None,
  record_dismissal: bool = True,
  via: str | None = None,
) -> dict[str, Any]:
  """runBookingDuplicateGuard: `{ok: True}`, or `{ok: False, code: TRANSACTION_BOOK_POSSIBLE_DUPLICATE, details:
  {candidate}}`, or `{ok: False, code: TRANSACTION_BOOK_FORCE_CANDIDATE_MISMATCH, details}`. A force must name the
  re-detected candidate (its journal_entry_id or transaction_id); an honoured force records the dismissal (unless
  `record_dismissal` is False, the dry runs). Detection failures are fail-open without force, a mismatch with it."""
  force = bool(override.get("force"))
  try:
    candidate = await detect_booking_duplicate(session, company_id, target, exclude)
    if not force:
      if candidate:
        return {"ok": False, "code": "TRANSACTION_BOOK_POSSIBLE_DUPLICATE", "details": {"candidate": candidate}}
      return {"ok": True}
    expected_tx = override.get("expected_duplicate_transaction_id")
    expected_je = override.get("expected_duplicate_journal_entry_id")
    if not candidate or not (
      (candidate["journal_entry_id"] and candidate["journal_entry_id"] == expected_je)
      or (candidate["transaction_id"] and candidate["transaction_id"] == expected_tx)
    ):
      return {
        "ok": False,
        "code": "TRANSACTION_BOOK_FORCE_CANDIDATE_MISMATCH",
        "details": {
          "expected_duplicate_transaction_id": expected_tx,
          "expected_duplicate_journal_entry_id": expected_je,
          "detected_transaction_id": candidate["transaction_id"] if candidate else None,
          "detected_journal_entry_id": candidate["journal_entry_id"] if candidate else None,
        },
      }
    log.warning(
      "booking-time duplicate guard bypassed",
      reason="force=true",
      transactionId=target["id"],
      dismissedTransactionId=candidate["transaction_id"],
      dismissedJournalEntryId=candidate["journal_entry_id"],
    )
    if record_dismissal:
      try:
        await record_duplicate_dismissal(session, company_id, user_id, str(target["id"]), dismissal_payload(str(target["id"]), candidate, via))
      except Exception as log_err:
        log.error("failed to append duplicate-dismissal behandlingshistorik", error=str(log_err))  # noqa: TRY400 - logged as the TS log.error did
  except Exception as err:
    if force:
      return {"ok": False, "code": "TRANSACTION_BOOK_FORCE_CANDIDATE_MISMATCH", "details": {"detection_failed": True}}
    log.warning("booking-time duplicate detection failed (continuing)", error=str(err))
  return {"ok": True}


__all__: Sequence[str] = [
  "BookedDuplicateCandidate",
  "booking_target",
  "detect_booked_duplicate_transaction",
  "detect_booking_duplicate",
  "detect_ledger_duplicate_voucher",
  "dismissal_payload",
  "record_duplicate_dismissal",
  "resolve_transaction_amount_sek",
  "run_booking_duplicate_guard",
]
