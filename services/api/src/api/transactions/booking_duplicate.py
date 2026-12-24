"""Booking-time duplicate detection for bank transactions (port of src/lib/transactions/booking-duplicate-detection.ts,
at the f55bc8614 pin since banking.delta.11; the guard over it is api.transactions.booking_duplicate_guard).

A bank movement can land in `transactions` twice (a CSV import on top of a PSD2 sync, a drifted external_id), or be
booked already through a flow that posts straight to the ledger (an invoice marked paid, a salary payout). Booking
the bank line on top creates two verifikationer for one affärshändelse (felaktig bokföring per BFL). Before a row
becomes a verifikat this looks for an already-booked sibling transaction sharing (date window, amount, account), then
for an unlinked posted voucher whose 19xx leg books the same movement, then for a samlingsverifikat entered outside the
feed that holds the row's day. A hit is a warning: the user confirms with force=true bound to the reviewed candidate.

Identity beats content: two rows of ONE feed that its ids prove to be two entries are never twins, however alike they
look (ids_prove_distinct_bookings). Cross-channel pairs, and same-feed copies the ids cannot tell apart, are judged on
content.

Every amount comparison is in SEK (journal_entry_lines' debit/credit are SEK by construction). The arithmetic is the
TS's float arithmetic: amounts are read as PostgREST's JSON numbers.
"""

import math
import re
from calendar import monthrange
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, NamedTuple, NotRequired, TypedDict
from uuid import UUID

import structlog
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.audit.processing_history import AppendEventInput, append_processing_history_with_session
from api.auth.read_in_slices import ID_READ_CHUNK
from api.bookkeeping.entry_lines import EntryLinesQuery, fetch_entry_lines
from api.bookkeeping.rows import pg_row
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.cash_accounts.ledger_slots import same_cash_account
from api.cash_accounts.twins import read_physical_keys
from api.common.invariants.account_number import is_account_number
from api.common.utils import chunk
from api.common.zod import js_trim
from api.currency.currency_utils import is_kronor_currency, resolve_sek_amount_or_null, sek_of_foreign
from api.money import from_double, js_math_round, round_ore, round_ore_double, to_double
from api.reconciliation.second_leg import read_second_legs
from api.transactions.external_id import ids_prove_distinct_bookings
from api.transactions.is_booked import get_primary_journal_entry_id
from api.transactions.voucher_bank_leg import BANK_LEG_ROOM_TOLERANCE, holders_on_account, read_bank_leg_holders

log = structlog.get_logger("transactions/booking-duplicate-detection")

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

_IDENTITY_COLUMNS = "external_id, import_source, bank_connection_id, provider_transaction_id, bank_file_import_id"
_LINKED_TX_COLUMNS = f"id, date, amount, currency, cash_account_id, journal_entry_id, {_IDENTITY_COLUMNS}"


def is_bank_range_account(account: str) -> bool:
  """isBankRangeAccount: an account inside the range the ledger guards scan when a bank row names no account.
  Compared as text: account numbers are identifiers, never quantities."""
  return is_account_number(account) and str(BANK_ACCOUNT_LOW) <= account <= str(BANK_ACCOUNT_HIGH)


class CoveringVoucherFacts(TypedDict):
  """What a covering samlingsverifikat holds on the row's account, in the row's direction (kr, positive): what it books,
  what transactions already linked to it hold of that, and the part no transaction is linked to."""

  booked: float
  held: float
  unlinked: float


class SkattekontoTaxDoubleFacts(TypedDict):
  """The skattekonto half's finding (api.transactions.skattekonto_tax_double): the tax account the booking would clear a
  second time, and the skattekonto account the verifikat found moves."""

  tax_account: str
  skattekonto_account: str


class BookedDuplicateCandidate(TypedDict):
  """An already-booked transaction or voucher that looks like the same movement. `covering` is set only by
  detect_covering_voucher (`amount` is then what the verifikat books on the account), `skattekonto` only by
  detect_skattekonto_tax_double."""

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
  covering: NotRequired[CoveringVoucherFacts]
  skattekonto: NotRequired[SkattekontoTaxDoubleFacts]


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


def date_ms(value: Any) -> float:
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
      return to_double(sek_of_foreign(abs(amount), rate))
  return None


async def _rows(session: AsyncSession, sql: Any, params: dict[str, Any]) -> list[dict[str, Any]] | None:
  try:
    async with session.begin_nested():
      return [pg_row(r) for r in (await session.execute(sql if not isinstance(sql, str) else text(sql), params)).mappings().all()]
  except DBAPIError:
    return None


async def _rows_by_ids(session: AsyncSession, company_id: UUID | str, columns: str, table: str, id_column: str, ids: list[str]) -> list[dict[str, Any]] | None:
  return await _rows(
    session,
    text(f"SELECT {columns} FROM {table} WHERE company_id = :c AND {id_column} = ANY(:ids) ORDER BY id").bindparams(_IDS),
    {"c": company_id, "ids": ids},
  )


async def detect_booked_duplicate_transaction(
  session: AsyncSession, company_id: UUID | str, target: Mapping[str, Any], opts: Mapping[str, Any] | None = None
) -> BookedDuplicateCandidate | None:
  """An already-booked sibling transaction sharing (±3 day window, öre amount in the same currency, one bank account),
  with booked-ness from all three anchors, that the ids do not prove to be another booking. Fail-open (a read error
  answers None). Deterministic pick: closest date, then earliest date, then lowest id."""
  target_ore = _to_ore(target.get("amount"))
  if target_ore == 0 or math.isnan(target_ore):
    return None
  exclude_tx = set((opts or {}).get("excludeTransactionIds") or [])
  exclude_je = set((opts or {}).get("excludeJournalEntryIds") or [])
  target_currency = (target.get("currency") or "SEK").upper()

  target_ms = date_ms(target["date"])
  if math.isnan(target_ms):
    return None
  window_ms = SIBLING_DUPLICATE_DATE_WINDOW_DAYS * _DAY_MS
  rows = await _rows(
    session,
    f"""
      SELECT id, date, amount, currency, amount_sek, exchange_rate, description, cash_account_id, journal_entry_id,
             public.is_transaction_booked(id) AS is_booked, {_IDENTITY_COLUMNS}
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
    # Not booked by a live verifikat: open work, not a booked twin.
    if r["id"] in exclude_tx or r["is_booked"] is False or ids_prove_distinct_bookings(target, r):
      return False
    if (r["currency"] or "SEK").upper() != target_currency:
      return False
    if _to_ore(r["amount"]) != target_ore:
      return False
    row_ms = date_ms(r["date"])
    return math.isfinite(row_ms) and abs(row_ms - target_ms) <= window_ms

  same_movement = [r for r in rows if matches(r)]
  if not same_movement:
    return None
  # Last, because it is the one test that may need a read: a reconnect's twin row is not another account.
  physical_keys = await read_physical_keys(session, company_id, [target_account, *(r["cash_account_id"] for r in same_movement)])
  found = [r for r in same_movement if same_cash_account(target_account, r["cash_account_id"], physical_keys)]
  if not found:
    return None

  unanchored = [r["id"] for r in found if r["journal_entry_id"] is None]
  payments: list[dict[str, Any]] = []
  links: list[dict[str, Any]] = []
  # Each read fails on its own: a missing anchor can only hide a sibling, never make one.
  for ids in chunk(unanchored, ID_READ_CHUNK):
    for table, into in (("transaction_voucher_links", links), ("invoice_payments", payments), ("supplier_invoice_payments", payments)):
      anchors = await _rows_by_ids(session, company_id, "transaction_id, journal_entry_id", table, "transaction_id", ids)
      if anchors is None:
        log.warning("sibling anchors partly unreadable: deciding on the anchors read", table=table)
      into.extend(anchors or [])

  booked = [(r, je) for r in found if (je := get_primary_journal_entry_id(r, payments, links)) is not None and je not in exclude_je]
  if not booked:
    return None

  booked.sort(key=lambda x: (abs(date_ms(x[0]["date"]) - target_ms), x[0]["date"], x[0]["id"]))
  best, best_je = booked[0]

  voucher_label = ""
  entry_date = best["date"]
  je_rows = await _rows(session, "SELECT voucher_series, voucher_number, entry_date FROM journal_entries WHERE id = CAST(:id AS uuid)", {"id": best_je})
  if je_rows and len(je_rows) == 1:
    j = je_rows[0]
    voucher_label = format_voucher(j)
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
  the same direction and SEK amount; vouchers linked to another transaction (its pointer, a bulk link, or the bank row a
  bank_transaction verifikat was booked from) or a bank-line invoice payment, and storno/correction entries, are
  excluded, except a voucher whose linking transaction is itself the target's twin and one that is a second leg on this
  account (read_second_legs). `target["settlement_account"]`, when given, skips the cash-account lookup.
  A target with no SEK value matches on date (±1 day), account and direction alone (amount_verified False)."""
  target_ore = _to_ore(target.get("amount"))
  if target_ore == 0 or math.isnan(target_ore):
    return None
  exclude_je = set((opts or {}).get("excludeJournalEntryIds") or [])
  target_sek = resolve_transaction_amount_sek(target)
  inbound = target_ore > 0
  target_currency = (target.get("currency") or "SEK").upper()
  target_account = None if target.get("cash_account_id") is None else str(target["cash_account_id"])

  target_ms = date_ms(target["date"])
  if math.isnan(target_ms):
    return None
  window_ms = VOUCHER_DUPLICATE_DATE_WINDOW_DAYS * _DAY_MS
  low_date, high_date = _iso_day(target_ms - window_ms), _iso_day(target_ms + window_ms)

  settlement_account = _trimmed((await _with_settlement_account(session, company_id, target))["settlement_account"])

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
      entry_columns="id, entry_date, description, voucher_series, voucher_number, status, source_type, source_id, company_id",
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
    candidates = [
      ln for ln in same_movement if math.isfinite(leg_ms := date_ms(ln["journal_entry"]["entry_date"])) and abs(leg_ms - target_ms) <= unverified_ms
    ]
  else:
    candidates = [ln for ln in same_movement if abs(round_ore_double(_num(ln["debit_amount"] if inbound else ln["credit_amount"])) - target_sek) < 0.01]
  if not candidates:
    return None

  entry_ids = list(dict.fromkeys(ln["journal_entry"]["id"] for ln in candidates))
  tx_links: list[dict[str, Any]] = []
  pay_links: list[dict[str, Any]] = []
  bulk_links: list[dict[str, Any]] = []
  for ids in chunk(entry_ids, ID_READ_CHUNK):
    tx = await _rows_by_ids(session, company_id, _LINKED_TX_COLUMNS, "transactions", "journal_entry_id", ids)
    pay = await _rows_by_ids(session, company_id, "journal_entry_id, transaction_id", "invoice_payments", "journal_entry_id", ids)
    bulk = await _rows_by_ids(session, company_id, "transaction_id, journal_entry_id", "transaction_voucher_links", "journal_entry_id", ids)
    if tx is None or pay is None or bulk is None:
      # An unread link would read as an orphan, and every candidate would be called this row's duplicate.
      log.warning("ledger duplicate links unreadable: no duplicate warning shown")
      return None
    tx_links += tx
    pay_links += pay
    bulk_links += bulk

  # Which linked vouchers are a second leg on the row's own account. Without a settlement account, and when the read
  # fails, every link counts.
  held_ids = list(dict.fromkeys(r["journal_entry_id"] for r in [*tx_links, *bulk_links]))
  second_legs: set[str] = set()
  if settlement_account:
    try:
      async with session.begin_nested():
        second_legs = await read_second_legs(session, company_id, settlement_account, held_ids)
    except Exception as err:
      log.warning("second legs unreadable: links on other accounts count as this one", error=str(err))

  async def linked_rows(ids: list[str]) -> dict[str, dict[str, Any]]:
    rows = await _rows_by_ids(session, company_id, _LINKED_TX_COLUMNS, "transactions", "id", ids) if ids else None
    return {r["id"]: r for r in rows or []}

  bulk_rows = await linked_rows(list(dict.fromkeys(ln["transaction_id"] for ln in bulk_links)))

  # The bank row a bank_transaction verifikat was booked FROM is that verifikat's identity even while the row's pointer
  # does not name it (a parallel booking between its commit and its link, or a lost link).
  def source_row_id(je: Mapping[str, Any]) -> str | None:
    return je["source_id"] if je["source_type"] == "bank_transaction" and je["source_id"] != str(target["id"]) else None

  source_rows = await linked_rows(list(dict.fromkeys(i for ln in candidates if (i := source_row_id(ln["journal_entry"])))))
  physical_keys = await read_physical_keys(
    session, company_id, [target_account, *(r["cash_account_id"] for r in [*tx_links, *bulk_rows.values(), *source_rows.values()])]
  )

  def linked_tx_matches_target(r: dict[str, Any]) -> bool:
    if r["id"] == str(target["id"]) or ids_prove_distinct_bookings(target, r):
      return False
    if (r["currency"] or "SEK").upper() != target_currency:
      return False
    if _to_ore(r["amount"]) != target_ore:
      return False
    if not same_cash_account(target_account, r["cash_account_id"], physical_keys):
      return False
    linked_ms = date_ms(r["date"])
    return math.isfinite(linked_ms) and abs(linked_ms - target_ms) <= window_ms

  linked_by_entry: dict[str, dict[str, dict[str, Any] | None]] = {}
  for r in tx_links:
    linked_by_entry.setdefault(r["journal_entry_id"], {})[r["id"]] = r
  for ln in bulk_links:
    # A bulk link counts as a link even when its row could not be read: the voucher is reconciled to something.
    linked_by_entry.setdefault(ln["journal_entry_id"], {}).setdefault(ln["transaction_id"], bulk_rows.get(ln["transaction_id"]))
  for ln in candidates:
    source = source_rows.get(source_row_id(ln["journal_entry"]) or "")
    if source:
      linked_by_entry.setdefault(ln["journal_entry"]["id"], {}).setdefault(source["id"], source)
  # Only a payment row carrying a bank transaction means "reconciled to a bank line".
  payment_linked = {r["journal_entry_id"] for r in pay_links if r["journal_entry_id"] and r["transaction_id"]}

  survivors: list[tuple[dict[str, Any], str | None]] = []
  for ln in candidates:
    entry_id = ln["journal_entry"]["id"]
    tx_rows = linked_by_entry.get(entry_id, {})
    twins = sorted(r["id"] for r in tx_rows.values() if r and linked_tx_matches_target(r))
    if twins:
      survivors.append((ln, twins[0]))
      continue
    if (tx_rows and entry_id not in second_legs) or entry_id in payment_linked:
      continue
    survivors.append((ln, None))
  if not survivors:
    return None

  survivors.sort(key=lambda s: (abs(date_ms(s[0]["journal_entry"]["entry_date"]) - target_ms), s[0]["journal_entry"]["id"], s[0]["account_number"]))
  best, twin = survivors[0]
  je = best["journal_entry"]
  return {
    "transaction_id": twin,
    "journal_entry_id": je["id"],
    "voucher_label": format_voucher(je),
    "entry_date": je["entry_date"],
    "description": je["description"],
    "amount": round_ore_double(_num(best["debit_amount"] if inbound else best["credit_amount"])),
    "account_number": best["account_number"],
    "currency": None,
    "amount_in_currency": None,
    "amount_verified": target_sek is not None,
    "unverified_reason": None if target_sek is not None else "transaction_missing_sek_value",
  }


def _trimmed(value: Any) -> str | None:
  return (js_trim(value) or None) if isinstance(value, str) else None


async def _with_settlement_account(session: AsyncSession, company_id: UUID | str, target: Mapping[str, Any]) -> Mapping[str, Any]:
  """The target with its settlement ledger account, looked up from its cash account when the caller did not resolve it.
  None when the row has no cash account or the lookup finds none: the ledger scan then covers the bank range, and the
  covering check stays silent."""
  if "settlement_account" in target:
    return target
  if not target.get("cash_account_id"):
    return {**target, "settlement_account": None}
  rows = await _rows(
    session,
    "SELECT ledger_account FROM cash_accounts WHERE company_id = :c AND id = CAST(:id AS uuid)",
    {"c": company_id, "id": str(target["cash_account_id"])},
  )
  return {**target, "settlement_account": rows[0]["ledger_account"] if rows else None}


_ISO_DAY = re.compile(r"(\d{4})-(\d{2})-(\d{2})", re.ASCII)


def covering_voucher_window_end(row_date: str, settlement_account: str) -> str | None:
  """The last day a samlingsverifikat may be dated and still hold a row of `row_date`, or None for a malformed date. On a
  bank account (1910-1949) only the row's own day: a gemensam verifikation covers affärshändelser of one kind on one day
  (BFL 5 kap. 6 §). A payment provider's account (1686) is booked per week or month and dated at the period's end or
  early in the next month, so the window reaches the end of the next month (löpande bokföring of a non-cash event is due
  in the month after it, BFL 5 kap. 2 §)."""
  match = _ISO_DAY.fullmatch(row_date)
  if not match:
    return None
  if is_bank_range_account(settlement_account):
    return row_date
  years, month0 = divmod(int(match[2]), 12)
  year = int(match[1]) + years
  return f"{year:04d}-{month0 + 1:02d}-{monthrange(year, month0 + 1)[1]:02d}"


def covering_voucher_source_types(settlement_account: str) -> list[str]:
  """Which verifikat count as a samlingsverifikat entered outside the feed: only a hand-entered one on a bank account
  (an imported verifikat there books one movement), an imported period summary too on a payment provider's account."""
  return ["manual"] if is_bank_range_account(settlement_account) else ["manual", "import"]


class CoveringVoucher(NamedTuple):
  entry: Mapping[str, Any]
  facts: CoveringVoucherFacts


def pick_covering_voucher(amount_sek: float, lines: Sequence[Mapping[str, Any]], held_by_entry: Mapping[str, Decimal]) -> CoveringVoucher | None:
  """The verifikat among `lines` (all on the row's account, inside the window) whose part in the row's direction that no
  transaction holds is at least the row's amount. The earliest wins, then the lowest id, so a force re-detect returns
  the candidate the user reviewed. Compared in Decimal, as the holders are; the facts are the wire's numbers."""
  magnitude = round_ore(abs(amount_sek))
  if magnitude == 0:
    return None
  entries: dict[str, Mapping[str, Any]] = {}
  booked_by_entry: dict[str, Decimal] = {}
  for line in lines:
    amount = _num(line["debit_amount"] if amount_sek > 0 else line["credit_amount"])
    if not math.isfinite(amount) or amount <= 0:
      continue
    entry = line["journal_entry"]
    entries.setdefault(entry["id"], entry)
    booked_by_entry[entry["id"]] = booked_by_entry.get(entry["id"], Decimal(0)) + from_double(amount)
  fitting: list[CoveringVoucher] = []
  for entry_id, booked in booked_by_entry.items():
    held = round_ore(held_by_entry.get(entry_id, Decimal(0)))
    unlinked = round_ore(booked - held)
    if magnitude <= unlinked + BANK_LEG_ROOM_TOLERANCE:
      fitting.append(CoveringVoucher(entries[entry_id], {"booked": to_double(round_ore(booked)), "held": to_double(held), "unlinked": to_double(unlinked)}))
  return min(fitting, key=lambda f: (f.entry["entry_date"], f.entry["id"]), default=None)


async def detect_covering_voucher(
  session: AsyncSession, company_id: UUID | str, target: Mapping[str, Any], opts: Mapping[str, Any] | None = None
) -> BookedDuplicateCandidate | None:
  """A posted samlingsverifikat entered outside the feed (covering_voucher_source_types), on the row's settlement
  account and dated inside the covering window, that books the account in the row's direction and still has at least the
  row's amount that no transaction is linked to. Booking the row would book the sale a second time (BFL 5 kap. 1-2 §),
  and neither other half sees it: no sibling is booked, and the verifikat books the period's sum.

  Silent (None) for a row without a settlement account, a non-SEK row, a zero row, and on any read error."""
  try:
    if not is_kronor_currency(target.get("currency")):
      return None
    amount_sek = round_ore_double(_num(target.get("amount")))
    if not math.isfinite(amount_sek) or amount_sek == 0:
      return None
    account = _trimmed((await _with_settlement_account(session, company_id, target))["settlement_account"])
    if not account or not is_account_number(account):
      return None
    row_date = _date_text(target["date"])
    window_end = covering_voucher_window_end(row_date, account)
    if not window_end:
      return None
    excluded = set((opts or {}).get("excludeJournalEntryIds") or [])

    def in_window(q: EntryLinesQuery) -> EntryLinesQuery:
      return (
        q.eq("company_id", str(company_id))
        .eq("status", "posted")
        .in_("source_type", covering_voucher_source_types(account))
        .gte("entry_date", row_date)
        .lte("entry_date", window_end)
      )

    lines = [
      ln
      for ln in await fetch_entry_lines(
        session,
        entry_columns="id, entry_date, description, voucher_series, voucher_number",
        line_columns="debit_amount, credit_amount",
        filter_entries=in_window,
        filter_lines=lambda q: q.eq("account_number", account).gt("debit_amount" if amount_sek > 0 else "credit_amount", 0),
        attach_entries_as="journal_entry",
      )
      if ln["journal_entry"] and ln["journal_entry"]["id"] not in excluded
    ]
    if not lines:
      return None

    holders = await read_bank_leg_holders(session, company_id, [ln["journal_entry"]["id"] for ln in lines], [str(target["id"])])
    if holders is None:
      return None
    cash_account_id = None if target.get("cash_account_id") is None else str(target["cash_account_id"])
    held_by_entry = {
      entry_id: sum(
        (
          abs(h.amount)
          for h in holders_on_account(on_entry, cash_account_id=cash_account_id, currency="SEK")
          if (h.amount > 0 if amount_sek > 0 else h.amount < 0)
        ),
        Decimal(0),
      )
      for entry_id, on_entry in holders.items()
    }
    pick = pick_covering_voucher(amount_sek, lines, held_by_entry)
    if pick is None:
      return None
    return {
      "transaction_id": None,
      "journal_entry_id": pick.entry["id"],
      "voucher_label": format_voucher(pick.entry),
      "entry_date": pick.entry["entry_date"],
      "description": pick.entry["description"],
      "amount": pick.facts["booked"],
      "account_number": account,
      "currency": None,
      "amount_in_currency": None,
      "amount_verified": True,
      "unverified_reason": None,
      "covering": pick.facts,
    }
  except Exception as err:
    log.warning("covering voucher probe failed: no covering warning shown", error=str(err))
    return None


async def detect_booking_duplicate(
  session: AsyncSession, company_id: UUID | str, target: Mapping[str, Any], opts: Mapping[str, Any] | None = None
) -> BookedDuplicateCandidate | None:
  """The unified guard: a booked sibling transaction first, then a ledger-only voucher that books the same movement,
  then a samlingsverifikat that holds the row's day; None when none fires. `target` is `{id, date, amount, currency,
  amount_sek, exchange_rate, cash_account_id}`, optionally with `settlement_account` and the identity columns
  (ids_prove_distinct_bookings; a door that omits them gets the content-only comparison, which can over-warn but never
  lets a real double through); `opts` the same-batch `{excludeTransactionIds, excludeJournalEntryIds}`."""
  sibling = await detect_booked_duplicate_transaction(session, company_id, target, opts)
  if sibling:
    return sibling
  # Both ledger halves judge the row on its settlement account: read it once.
  resolved = await _with_settlement_account(session, company_id, target)
  return await detect_ledger_duplicate_voucher(session, company_id, resolved, opts) or await detect_covering_voucher(session, company_id, resolved, opts)


def booking_target(tx: Mapping[str, Any]) -> dict[str, Any]:
  """The BookingTarget of a transactions row (the FX trio rides along: `amount` is in `currency`; the identity
  columns tell two provider bookings apart)."""
  return {
    "id": str(tx["id"]),
    "date": _date_text(tx["date"]),
    "amount": tx["amount"],
    "currency": tx.get("currency"),
    "amount_sek": tx.get("amount_sek"),
    "exchange_rate": tx.get("exchange_rate"),
    "cash_account_id": None if tx.get("cash_account_id") is None else str(tx["cash_account_id"]),
    "external_id": tx.get("external_id"),
    "import_source": tx.get("import_source"),
    "bank_connection_id": None if tx.get("bank_connection_id") is None else str(tx["bank_connection_id"]),
    "provider_transaction_id": tx.get("provider_transaction_id"),
    "bank_file_import_id": None if tx.get("bank_file_import_id") is None else str(tx["bank_file_import_id"]),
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


__all__: Sequence[str] = [
  "BookedDuplicateCandidate",
  "booking_target",
  "covering_voucher_source_types",
  "covering_voucher_window_end",
  "detect_booked_duplicate_transaction",
  "detect_booking_duplicate",
  "detect_covering_voucher",
  "detect_ledger_duplicate_voucher",
  "dismissal_payload",
  "pick_covering_voucher",
  "record_duplicate_dismissal",
  "resolve_transaction_amount_sek",
]
