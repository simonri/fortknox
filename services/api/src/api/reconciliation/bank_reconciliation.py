"""Bank reconciliation: 4-pass automatic matching of bank transactions to verifikat, the status bridge, and the manual
link / 1:N split / unlink paths (port of src/lib/reconciliation/bank-reconciliation.ts, ported early by
reconciliation.api.01).

The TS's PostgREST reads become plain SQL (api.reconciliation.db). Its paginated reads (fetchAllRows over PostgREST's
1000-row cap) are single ordered SELECTs; the status reads its sets through bank_facts. Reads whose error the TS
swallowed run in a savepoint and answer the TS's fallback. The checks of a 1:1 link are api.transactions.bank_link's.

Amounts are Decimals: a transaction's `amount` and the line amounts as ledger_line_amount_in answers them. Rows are
dicts shaped like PostgREST's JSON (ids and dates as text).
"""

import json
import math
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import service as bookkeeping
from api.bookkeeping.ledger_line_amount import ledger_line_amount_in as ledger_line_amount_in
from api.bookkeeping.link_basis import link_basis_for_reconciliation_method
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import add_days_iso, today_iso_stockholm
from api.common.db_error import db_error
from api.common.invariants.reference_number import description_mentions_reference, normalize_ocr_reference
from api.common.invariants.uuid import is_uuid
from api.common.js_error import database_error_fields
from api.common.js_json import js_number
from api.common.logger import create_logger
from api.events.bus import event_bus
from api.events.types import TransactionReconciled, event
from api.invoices import service as invoicing
from api.money import from_double, js_round2, round_ore, round_ore_double, to_double
from api.reconciliation import bank_facts, candidates, db
from api.reconciliation.gl_balance import find_opening_balance_floor, sum_account_balance
from api.reconciliation.ledger_settlement_store import resolve_ledger_settlements
from api.reconciliation.limits import MAX_BANK_ROW_SPLIT
from api.transactions import inbox_underlag, link_learning
from api.transactions import service as transactions_service
from api.transactions.bank_link import ALREADY_LINKED, BankLinkRefusal, is_bank_movement_entry, prepare_bank_link, write_bank_link
from api.transactions.bank_link import BankLinkRefusalCode as BankLinkRefusalCode
from api.transactions.voucher_bank_leg import BankLegHolder, holders_on_account, read_bank_leg_holders

log = create_logger("reconciliation.bank")

type Row = dict[str, Any]

DEFAULT_UNATTENDED_CONFIDENCE_THRESHOLD = 0.9
"""Confidence floor for UNATTENDED auto-apply (nightly sync, cron): auto_fuzzy (0.75) and auto_date_range (0.85) are
never committed without review; auto_exact (0.95) and auto_reference (0.90) still apply."""

MATCH_DATE_RANGE_DAYS = 3
"""Days between a bank row and a verifikat that the date-range pass (auto_date_range) still pairs."""

VOUCHER_LINK_TOLERANCE_DOUBLE = 0.005
"""VOUCHER_LINK_AMOUNT_TOLERANCE (0.5 öre) as the double the TS compares against."""

VOUCHER_LINK_DATE_WINDOW_DAYS = 7

LINK_WINDOW_CHUNK = 150


@dataclass
class ReconciliationMatch:
  transaction: Row
  gl_line: Row
  method: str
  confidence: float


@dataclass
class ReconciliationRunResult:
  matches: list[ReconciliationMatch] = field(default_factory=list)
  applied: int = 0
  errors: int = 0
  skipped_below_threshold: int = 0
  suggested: int = 0
  candidates: int = 0


# ── Scoping ─────────────────────────────────────────────────────────────────────────────────────────────────────────

_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_CASH_ACCOUNT_ID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")


def assert_transaction_scope(cash_account_id: str | None, currency: str) -> None:
  """assertTransactionScope: the shapes scope_transactions_to_account and the facts read accept."""
  if not isinstance(currency, str) or not _CURRENCY_RE.match(currency):
    raise ValueError(f"scopeTransactionsToAccount: invalid currency {currency!r}")
  if cash_account_id and not _CASH_ACCOUNT_ID_RE.match(cash_account_id):
    raise ValueError("scopeTransactionsToAccount: invalid cashAccountId (expected UUID)")


def scope_transactions_to_account(
  cash_account_id: str | None, currency: str, include_unassigned: bool = True, *, alias: str = ""
) -> tuple[str, dict[str, Any]]:
  """scopeTransactionsToAccount as an SQL condition and its parameters:

    include_unassigned=True:   currency = cur AND (cash_account_id = X OR cash_account_id IS NULL)
    include_unassigned=False:  currency = cur AND cash_account_id = X
    no cash_account_id:        currency = cur                       (legacy currency-only path)

  Only the company's primary cash account claims the NULL (unassigned) rows; every other account scopes strictly to
  its own id. The shapes are asserted as the TS asserted them before interpolating into a PostgREST filter."""
  assert_transaction_scope(cash_account_id, currency)
  col = f"{alias}." if alias else ""
  params: dict[str, Any] = {"scope_currency": currency}
  if cash_account_id:
    params["scope_cash_account_id"] = cash_account_id
    if include_unassigned:
      return f"({col}currency = :scope_currency AND ({col}cash_account_id = CAST(:scope_cash_account_id AS uuid) OR {col}cash_account_id IS NULL))", params
    return f"({col}currency = :scope_currency AND {col}cash_account_id = CAST(:scope_cash_account_id AS uuid))", params
  return f"({col}currency = :scope_currency)", params


def _log_if_unscoped_across_cash_accounts(
  operation: str, distinct: int, *, cash_account_id: str | None, company_id: Any, account_number: str, currency: str
) -> None:
  """The #1290 diagnostic: a run without a cash account whose rows span several cash accounts."""
  if cash_account_id or distinct <= 1:
    return
  log.warn(
    f"{operation} ran unscoped across several cash accounts",
    {
      "companyId": str(company_id),
      "operation": operation,
      "entityType": "cash_account",
      "details": {"accountNumber": account_number, "currency": currency, "distinctCashAccounts": distinct},
    },
  )


# ── In-memory matching ──────────────────────────────────────────────────────────────────────────────────────────────


def epoch_ms(value: Any) -> float:
  """`new Date(value).getTime()` for the ISO date (or date-time) strings the rows carry; NaN when unparseable."""
  if isinstance(value, datetime):
    return value.timestamp() * 1000
  if isinstance(value, date):
    value = value.isoformat()
  if not isinstance(value, str):
    return math.nan
  try:
    if len(value) == 10:
      d = date.fromisoformat(value)
      return (d - date(1970, 1, 1)).days * 86_400_000.0
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
  except ValueError:
    return math.nan
  if parsed.tzinfo is None:
    # A date-time without an offset is local time in V8; the server runs on UTC.
    return (parsed - datetime(1970, 1, 1)).total_seconds() * 1000
  return parsed.timestamp() * 1000


def _is_date_within_range(date1: Any, date2: Any, day_range: int) -> bool:
  diff = abs(epoch_ms(date1) - epoch_ms(date2))
  return diff / 86_400_000 <= day_range


def _is_direction_compatible(tx_amount: float, line: Mapping[str, Any]) -> bool:
  """Income matches a debit on the bank account, an expense a credit (a NaN amount matches neither)."""
  if tx_amount > 0 and db.num(line.get("debit_amount")) > 0:
    return True
  return tx_amount < 0 and db.num(line.get("credit_amount")) > 0


def _js_length(value: str) -> int:
  """String.prototype.length: UTF-16 code units, so an astral character counts twice."""
  return len(value.encode("utf-16-le")) // 2


_BARE_NUMBER_RE = re.compile(r"^[0-9\s./-]+\Z")


def _has_ocr_reference_match(tx_reference: str, line: Mapping[str, Any]) -> bool:
  """hasOcrReferenceMatch: the row's reference named as a whole number in the line or entry description. A bare number
  needs four digits and matches as written or on its digits, however the bank grouped them. A reference with letters
  must stand as written, F-101 or INV-42, never by the digits inside it ("Hyra feb 2026" names a year, and on its digits
  February's row would take March's verifikat). Words alone name no document; never a match on the row's description."""
  digits = normalize_ocr_reference(tx_reference)
  bare_number = _BARE_NUMBER_RE.match(tx_reference) is not None
  if len(digits) < 4 if bare_number else not digits or _js_length(tx_reference.strip()) < 4:
    return False
  return any(
    description_mentions_reference(text, tx_reference) or (bare_number and description_mentions_reference(text, digits))
    for text in (line.get("line_description"), line.get("entry_description"))
  )


def try_reconcile_transaction(
  transaction: Mapping[str, Any], gl_lines: Sequence[Mapping[str, Any]], expected_currency: str = "SEK"
) -> ReconciliationMatch | None:
  """tryReconcileTransaction: the best of the four passes for one transaction against a pool of lines, or None.
  The currency gates both sides: a line with no amount in `expected_currency` never matches."""
  if transaction.get("currency") != expected_currency:
    return None
  if not gl_lines:
    return None
  # The TS compares doubles: |100.01| - |100| is 0.010000000000005116 there, outside the one-öre fuzzy band.
  tx_amount = to_double(db.num(transaction.get("amount")))
  tx_date = transaction.get("date")
  tx_reference = (transaction.get("reference") or "").lower()

  best: ReconciliationMatch | None = None
  for line in gl_lines:
    line_amount = ledger_line_amount_in(line, expected_currency)
    if line_amount is None:
      continue
    if not _is_direction_compatible(tx_amount, line):
      continue
    gap = abs(abs(tx_amount) - abs(to_double(line_amount)))
    amount_matches = gap < 0.005
    fuzzy_amount_matches = gap <= 0.01
    exact_date_match = tx_date == line.get("entry_date")
    date_within_range = _is_date_within_range(tx_date, line.get("entry_date"), MATCH_DATE_RANGE_DAYS)
    reference_match = _has_ocr_reference_match(tx_reference, line) and _is_date_within_range(tx_date, line.get("entry_date"), 90)

    method: str | None = None
    confidence = 0.0
    if amount_matches and exact_date_match:
      method, confidence = "auto_exact", 0.95
    elif amount_matches and reference_match:
      method, confidence = "auto_reference", 0.90
    elif amount_matches and date_within_range:
      method, confidence = "auto_date_range", 0.85
    elif fuzzy_amount_matches and exact_date_match:
      method, confidence = "auto_fuzzy", 0.75

    if method and confidence > (best.confidence if best else 0):
      best = ReconciliationMatch(transaction=dict(transaction), gl_line=dict(line), method=method, confidence=confidence)
  return best


def _greedy_match(transactions: Sequence[Row], gl_lines: Sequence[Row], expected_currency: str = "SEK") -> list[ReconciliationMatch]:
  """Every candidate pair, highest confidence first then closest dates (a stable sort), assigned greedily."""
  candidates: list[ReconciliationMatch] = []
  for tx in transactions:
    if tx.get("currency") != expected_currency:
      continue
    for line in gl_lines:
      match = try_reconcile_transaction(tx, [line], expected_currency)
      if match:
        candidates.append(match)

  def distance(m: ReconciliationMatch) -> float:
    d = abs(epoch_ms(m.transaction.get("date")) - epoch_ms(m.gl_line.get("entry_date")))
    return 0.0 if math.isnan(d) else d

  candidates.sort(key=lambda m: (-m.confidence, distance(m)))
  used_tx: set[Any] = set()
  used_lines: set[Any] = set()
  out: list[ReconciliationMatch] = []
  for c in candidates:
    tx_id = c.transaction.get("id")
    line_id = c.gl_line.get("line_id")
    if tx_id in used_tx or line_id in used_lines:
      continue
    used_tx.add(tx_id)
    used_lines.add(line_id)
    out.append(c)
  return out


def _is_unrivalled_match(match: ReconciliationMatch, transactions: Sequence[Row], gl_lines: Sequence[Row], expected_currency: str) -> bool:
  """isUnrivalledMatch: no other open row fits the match's line as well, and no line of another verifikat fits its row
  as well."""

  def fits_as_well(tx: Row, line: Row) -> bool:
    found = try_reconcile_transaction(tx, [line], expected_currency)
    return (found.confidence if found else 0) >= match.confidence

  if any(tx["id"] != match.transaction["id"] and fits_as_well(tx, match.gl_line) for tx in transactions):
    return False
  return not any(line["journal_entry_id"] != match.gl_line["journal_entry_id"] and fits_as_well(match.transaction, line) for line in gl_lines)


def _match_with_second_legs(transactions: Sequence[Row], gl_lines: Sequence[Row], expected_currency: str) -> list[ReconciliationMatch]:
  """matchWithSecondLegs: the greedy run over the lines nobody holds, then the rows it left open against the second legs
  (linked_elsewhere: a verifikat a row on another bank account already holds), each only when nothing rivals it."""
  matches = _greedy_match(transactions, [line for line in gl_lines if not line.get("linked_elsewhere")], expected_currency)
  second_legs = [line for line in gl_lines if line.get("linked_elsewhere")]
  if not second_legs:
    return matches
  taken = {m.transaction["id"] for m in matches}
  left_open = [tx for tx in transactions if tx["id"] not in taken]
  legs = _greedy_match(left_open, second_legs, expected_currency)
  return matches + [m for m in legs if _is_unrivalled_match(m, transactions, gl_lines, expected_currency)]


# ── Candidate reads ─────────────────────────────────────────────────────────────────────────────────────────────────


async def fetch_unlinked_gl_lines(
  session: AsyncSession, company_id: Any, account_number: str = "1930", date_from: str | None = None, date_to: str | None = None
) -> list[Row]:
  """fetchUnlinkedGLLines: get_unlinked_gl_lines' rows in its order, every one of them. Unlinked on THIS account: a
  verifikat whose bank rows all sit on its other bank accounts (the second leg of a transfer) is listed, its lines
  marked linked_elsewhere. A failed read raises: an empty list would read as "nothing to match", and a sweep would
  record a clean run that never looked (accounted#115)."""
  from_, to = _as_date(date_from), _as_date(date_to)
  try:
    async with session.begin_nested():
      return await candidates.read_unlinked_lines(session, company_id, account_number, from_, to)
  except DBAPIError as error:
    raise db_error(error, None) from error


async def fetch_gl_lines_for_matching(
  session: AsyncSession,
  company_id: Any,
  account_number: str = "1930",
  date_from: str | None = None,
  date_to: str | None = None,
  include_matched: bool = False,
) -> list[Row]:
  """fetchGLLinesForMatching: get_account_gl_lines_for_matching's rows, linked_transaction_count as a number. Without
  `include_matched`, the verifikat not settled on the requested account; with it also the settled ones, so another row
  can be attached to the same verifikat (N:1). A failed read answers []."""
  try:
    from_, to = _as_date(date_from), _as_date(date_to)
    async with session.begin_nested():
      found = await candidates.read_candidate_lines(session, company_id, account_number, from_, to, include_matched=include_matched)
  except Exception:
    return []
  return [_with_link_count(line) for line in found]


def _as_date(value: str | None) -> date | None:
  return date.fromisoformat(value) if value else None


def _with_link_count(line: Mapping[str, Any]) -> Row:
  try:
    count = int(line.get("linked_transaction_count") or 0)
  except (TypeError, ValueError):
    count = 0
  return {**line, "linked_transaction_count": count}


def open_amount_by_entry(lines: Sequence[Mapping[str, Any]], currency: str) -> dict[str, Decimal | None]:
  """openAmountByEntry: what each verifikat of a candidate list leaves unexplained on the account, in `currency`.
  Several lines of one verifikat net. A verifikat that 1:N bank_line slices settle in part carries remaining_amount on
  its lines and counts only that remainder; the read computes it in SEK, so a foreign account keeps the per-line rule.
  None for a verifikat with a line that has no amount in `currency` (see ledger_line_amount_in). Netted in doubles per
  line, as the TS does (see resolve_voucher_allocations)."""
  out: dict[str, float | None] = {}
  remainders: dict[str, float] = {}
  for line in lines:
    entry_id = str(line["journal_entry_id"])
    if currency == "SEK" and line.get("remaining_amount") is not None:
      remainders[entry_id] = round_ore_double(to_double(db.num(line["remaining_amount"])))
    amount = ledger_line_amount_in(line, currency)
    prev = out.get(entry_id, 0.0)
    out[entry_id] = None if prev is None or amount is None else round_ore_double(prev + to_double(amount))
  out.update(remainders)
  return {entry_id: None if amount is None else from_double(amount) for entry_id, amount in out.items()}


async def fetch_junction_linked_tx_ids(session: AsyncSession, company_id: Any, transaction_ids: Sequence[str]) -> set[str]:
  """fetchJunctionLinkedTxIds: the ids among `transaction_ids` anchored through transaction_voucher_links. Read in
  chunks of 150; a failed chunk ends the read with what it had."""
  out: set[str] = set()
  for start in range(0, len(transaction_ids), 150):
    chunk = [i for i in transaction_ids[start : start + 150] if is_uuid(i)]
    if not chunk:
      continue

    async def run(chunk: list[str] = chunk) -> list[Row] | None:
      return await db.rows(
        session,
        "SELECT transaction_id FROM transaction_voucher_links WHERE company_id = CAST(:c AS uuid) AND transaction_id = ANY(CAST(:ids AS uuid[]))",
        {"c": str(company_id), "ids": chunk},
      )

    found = await db.guarded(session, run, None)
    if found is None:
      return out
    out.update(r["transaction_id"] for r in found)
  return out


async def fetch_junction_link_map(session: AsyncSession, company_id: Any, transaction_ids: Sequence[str]) -> dict[str, list[str]]:
  """fetchJunctionLinkMap: transaction id -> the verifikat it is anchored to through transaction_voucher_links,
  bank_line rows first. A failed read raises."""
  out: dict[str, list[str]] = {}
  for start in range(0, len(transaction_ids), 150):
    chunk = list(transaction_ids[start : start + 150])
    try:
      found = await db.rows(
        session,
        """
        SELECT transaction_id, journal_entry_id, role FROM transaction_voucher_links
         WHERE company_id = CAST(:c AS uuid) AND transaction_id = ANY(CAST(:ids AS uuid[]))
        """,
        {"c": str(company_id), "ids": chunk},
      )
    except Exception as err:
      raise RuntimeError(f"Kunde inte hämta verifikatkopplingar: {err}") from err
    ordered = sorted(found, key=lambda r: 0 if (r.get("role") or "bank_line") == "bank_line" else 1)
    for row in ordered:
      entries = out.setdefault(row["transaction_id"], [])
      if row["journal_entry_id"] not in entries:
        entries.append(row["journal_entry_id"])
  return out


# ── Window alignment ────────────────────────────────────────────────────────────────────────────────────────────────

ITEMS_COLUMNS = (
  "id, date, description, merchant_name, amount, currency, journal_entry_id, potential_journal_entry_id, "  # noqa: ISC002
  "potential_match_method, potential_match_confidence, is_ignored, reconciliation_method"
)


def _chunk_ids(ids: Sequence[str]) -> list[list[str]]:
  return [list(ids[i : i + LINK_WINDOW_CHUNK]) for i in range(0, len(ids), LINK_WINDOW_CHUNK)]


def _is_in_window(d: Any, from_: str | None, to: str | None) -> bool:
  if not isinstance(d, str):
    return True
  if from_ and d < from_:
    return False
  return not (to and d > to)


async def _fetch_bank_entry_dates(
  session: AsyncSession, company_id: Any, bank_account: str, *, ids: Sequence[str] | None = None, from_: str | None = None, to: str | None = None
) -> dict[str, str]:
  """Live (posted or reversed) entries with a line on `bank_account`, id -> entry_date: among `ids`, or dated
  [from_, to]."""
  where = ["je.company_id = CAST(:c AS uuid)", "je.status IN ('posted', 'reversed')", "l.account_number = :acct"]
  params: dict[str, Any] = {"c": str(company_id), "acct": bank_account}
  if ids is not None:
    where.append("je.id = ANY(CAST(:ids AS uuid[]))")
    params["ids"] = [i for i in ids if is_uuid(i)]
  else:
    if from_:
      where.append("je.entry_date >= CAST(:f AS date)")
      params["f"] = date.fromisoformat(from_)
    if to:
      where.append("je.entry_date <= CAST(:t AS date)")
      params["t"] = date.fromisoformat(to)
  found = await db.rows(
    session,
    f"SELECT DISTINCT je.id, je.entry_date FROM journal_entries je JOIN journal_entry_lines l ON l.journal_entry_id = je.id WHERE {' AND '.join(where)}",
    params,
  )
  return {r["id"]: r["entry_date"] for r in found if r.get("id") and isinstance(r.get("entry_date"), str)}


async def align_linked_transactions_to_window(
  session: AsyncSession,
  *,
  company_id: Any,
  bank_account: str,
  rows: list[Row],
  junction_links: Mapping[str, list[str]],
  from_: str | None,
  to: str | None,
  read_from: str | None,
  read_to: str | None,
  currency: str,
  include_unassigned: bool,
  cash_account_id: str | None = None,
  known_entry_dates: Mapping[str, str] | None = None,
) -> tuple[list[Row], dict[str, list[str]]]:
  """alignLinkedTransactionsToWindow: an unlinked row is windowed on its own date, a linked row on the (latest) date
  of the live verifikat with a line on this account it is linked to (pointer or junction). Rows read out by their own
  date but linked into the window are pulled in. Returns the rows in [from_, to] and the extended junction map."""
  links = {k: list(v) for k, v in junction_links.items()}
  if not from_ and not to and not read_from and not read_to:
    return rows, links

  entry_dates = (
    dict(known_entry_dates) if known_entry_dates is not None else await _fetch_bank_entry_dates(session, company_id, bank_account, from_=from_, to=to)
  )

  pulled: list[Row] = []
  window_entry_ids = [eid for eid, d in entry_dates.items() if _is_in_window(d, from_, to)]
  if (read_from or read_to) and window_entry_ids:
    seen = {r["id"] for r in rows if isinstance(r.get("id"), str)}

    def add_rows(found: list[Row]) -> None:
      for row in found:
        rid = row.get("id")
        if not isinstance(rid, str) or rid in seen:
          continue
        seen.add(rid)
        pulled.append(row)

    scope_sql, scope_params = scope_transactions_to_account(cash_account_id, currency, include_unassigned)

    async def read_tx(*, entry_ids: list[str] | None = None, before: str | None = None, after: str | None = None, ids: list[str] | None = None) -> list[Row]:
      where = ["company_id = CAST(:c AS uuid)", scope_sql]
      params: dict[str, Any] = {"c": str(company_id), **scope_params}
      if ids is not None:
        where.append("id = ANY(CAST(:ids AS uuid[]))")
        params["ids"] = ids
      else:
        where.append("journal_entry_id = ANY(CAST(:eids AS uuid[]))")
        params["eids"] = entry_ids or []
        if before:
          where.append("date < CAST(:before AS date)")
          params["before"] = date.fromisoformat(before)
        if after:
          where.append("date > CAST(:after AS date)")
          params["after"] = date.fromisoformat(after)
      return await db.rows(session, f"SELECT {ITEMS_COLUMNS} FROM transactions WHERE {' AND '.join(where)} ORDER BY id", params)

    junction_tx_ids: list[str] = []
    for part in _chunk_ids(window_entry_ids):
      if read_from:
        add_rows(await read_tx(entry_ids=part, before=read_from))
      if read_to:
        add_rows(await read_tx(entry_ids=part, after=read_to))
      found_links = await db.rows(
        session,
        """
        SELECT transaction_id FROM transaction_voucher_links
         WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = ANY(CAST(:ids AS uuid[])) ORDER BY transaction_id
        """,
        {"c": str(company_id), "ids": part},
      )
      for link in found_links:
        tid = link.get("transaction_id")
        if tid and tid not in seen and tid not in junction_tx_ids:
          junction_tx_ids.append(tid)
    for part in _chunk_ids(junction_tx_ids):
      add_rows(await read_tx(ids=part))
    pulled_ids = [r["id"] for r in pulled if isinstance(r.get("id"), str)]
    if pulled_ids:
      links.update(await fetch_junction_link_map(session, company_id, pulled_ids))

  all_rows = [*rows, *pulled]

  def linked_entry_ids(row: Row) -> list[str]:
    ids = list(links.get(row["id"], [])) if isinstance(row.get("id"), str) else []
    if row.get("journal_entry_id"):
      ids.append(row["journal_entry_id"])
    return [i for i in ids if isinstance(i, str) and i]

  unknown: list[str] = []
  for row in all_rows:
    for eid in linked_entry_ids(row):
      if eid not in entry_dates and eid not in unknown:
        unknown.append(eid)
  if unknown:
    entry_dates.update(await _fetch_bank_entry_dates(session, company_id, bank_account, ids=unknown))

  def anchor_date(row: Row) -> str | None:
    latest: str | None = None
    for eid in linked_entry_ids(row):
      d = entry_dates.get(eid)
      if d and (not latest or d > latest):
        latest = d
    return latest

  return [row for row in all_rows if _is_in_window(anchor_date(row) or row.get("date"), from_, to)], links


# ── Batch reconciliation ────────────────────────────────────────────────────────────────────────────────────────────


async def _emit_reconciled(session: AsyncSession, transaction: Mapping[str, Any], journal_entry_id: str, method: str, user_id: Any, company_id: Any) -> None:
  try:
    await event_bus.emit(
      event(
        TransactionReconciled(
          transaction=dict(transaction), journal_entry_id=str(journal_entry_id), method=method, user_id=str(user_id), company_id=str(company_id)
        )
      ),
      session=session,
    )
  except Exception:
    pass


def _json_or_none(value: Any) -> str | None:
  return None if value is None else json.dumps(value)


async def run_reconciliation(
  session: AsyncSession,
  company_id: Any,
  user_id: Any,
  *,
  date_from: str | None = None,
  date_to: str | None = None,
  dry_run: bool = False,
  account_number: str = "1930",
  currency: str = "SEK",
  cash_account_id: str | None = None,
  include_unassigned: bool = True,
  apply_only: Sequence[Mapping[str, str]] | None = None,
  only_journal_entry_ids: Collection[str] | None = None,
  confidence_threshold: float | None = None,
  persist_suggestions: bool = False,
) -> ReconciliationRunResult:
  """runReconciliation: match the unmatched, non-ignored transactions on the account against its unlinked lines and,
  unless dry_run, apply the matches (only the `apply_only` pairs `{transactionId, journalEntryId}` the fresh run still
  proposes, and only those at or above `confidence_threshold`, clamped to 0..1). With `persist_suggestions` the
  below-floor band is written onto the rows as suggestions. `only_journal_entry_ids`: a run for named verifikat keeps
  their matches only, after the full run has assigned every row, and none that a row or a verifikat rivals."""
  # A partially allocated verifikat (remaining_amount set) is listed for the user, never auto-linked: its lines carry
  # the full amount, not the open part. No link may name an opening balance or a storno.
  gl_lines = [
    line
    for line in await fetch_unlinked_gl_lines(session, company_id, account_number, date_from, date_to)
    if line.get("remaining_amount") is None and is_bank_movement_entry(line)
  ]

  scope_sql, scope_params = scope_transactions_to_account(cash_account_id, currency, include_unassigned)
  where = ["company_id = CAST(:c AS uuid)", "journal_entry_id IS NULL", scope_sql]
  params: dict[str, Any] = {"c": str(company_id), **scope_params}
  if date_from:
    where.append("date >= CAST(:df AS date)")
    params["df"] = date.fromisoformat(date_from)
  if date_to:
    where.append("date <= CAST(:dt AS date)")
    params["dt"] = date.fromisoformat(date_to)
  # Open work only: a pointer written on a row booked through a link would anchor it to a second verifikat. A stale
  # pointer waits for a person, since the write below takes a free row.
  txs = await db.rows(session, f"SELECT * FROM open_bank_rows WHERE {' AND '.join(where)} ORDER BY id", params)

  _log_if_unscoped_across_cash_accounts(
    "runReconciliation",
    len({t["cash_account_id"] for t in txs if t["cash_account_id"]}),
    cash_account_id=cash_account_id,
    company_id=company_id,
    account_number=account_number,
    currency=currency,
  )

  if not txs or not gl_lines:
    return ReconciliationRunResult(candidates=len(txs))

  async def span_open(from_: str, to: str) -> dict[str, Decimal | None]:
    return open_amount_by_entry(await fetch_unlinked_gl_lines(session, company_id, account_number, from_, to), currency)

  # A verifikat settled against another one (a wrong booking and its hand-made rättelse, crm#1074) is explained already.
  settlements = await resolve_ledger_settlements(session, company_id, account_number, open_amount_by_entry(gl_lines, currency), span_open)
  candidate_lines = [line for line in gl_lines if line["journal_entry_id"] not in settlements.settled]

  matches = _match_with_second_legs(txs, candidate_lines, currency)
  if only_journal_entry_ids is not None:
    wanted = {str(i) for i in only_journal_entry_ids}
    matches = [m for m in matches if m.gl_line["journal_entry_id"] in wanted and _is_unrivalled_match(m, txs, candidate_lines, currency)]
  if dry_run:
    return ReconciliationRunResult(matches=matches, candidates=len(txs))

  if apply_only is not None:
    selected = {f"{p['transactionId']}:{p['journalEntryId']}" for p in apply_only}
    matches = [m for m in matches if f"{m.transaction['id']}:{m.gl_line['journal_entry_id']}" in selected]

  to_apply = matches
  below: list[ReconciliationMatch] = []
  if confidence_threshold is not None:
    floor = max(0.0, min(1.0, float(confidence_threshold)))
    to_apply = [m for m in matches if m.confidence >= floor]
    below = [m for m in matches if m.confidence < floor]

  applied_links: list[link_learning.BankLinkToLearn] = []
  errors = 0
  for match in to_apply:
    # The matcher chose the pair, unless the caller reviewed a dry run and ticked it (apply_only): then a person
    # confirmed it and the matcher is the evidence.
    evidence: dict[str, Any] = {"rule_id": match.method, "score": match.confidence}
    if match.method == "auto_reference" and match.transaction.get("reference"):
      evidence["reference"] = str(match.transaction["reference"])[:200]
    basis = bookkeeping.link_basis_columns("user_confirmed" if apply_only is not None else link_basis_for_reconciliation_method(match.method), evidence)
    # .is('journal_entry_id', null): the optimistic-lock guard against a concurrent link.
    updated, error = await db.attempt(
      session,
      lambda match=match, basis=basis: db.rows(
        session,
        """
        UPDATE transactions SET journal_entry_id = CAST(:je AS uuid), reconciliation_method = :method, is_business = true,
               link_basis = :basis, link_evidence = CAST(:evidence AS jsonb)
         WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND journal_entry_id IS NULL
        RETURNING id
        """,
        {
          "je": match.gl_line["journal_entry_id"],
          "method": match.method,
          "basis": basis["link_basis"],
          "evidence": _json_or_none(basis["link_evidence"]),
          "id": match.transaction["id"],
          "c": str(company_id),
        },
      ),
    )
    if error or not updated:
      errors += 1
      continue
    applied_links.append({"transactionId": match.transaction["id"], "journalEntryId": match.gl_line["journal_entry_id"]})
    await invoicing.log_match_event(
      session,
      user_id,
      match.transaction["id"],
      "matched",
      {
        "matchConfidence": match.confidence,
        "matchMethod": match.method,
        "newState": {"journal_entry_id": match.gl_line["journal_entry_id"], "reconciliation_method": match.method},
      },
    )
    await _emit_reconciled(session, match.transaction, match.gl_line["journal_entry_id"], match.method, user_id, company_id)

  suggested = 0
  if persist_suggestions:
    for match in below:
      rows_, error = await db.attempt(
        session,
        lambda match=match: db.rows(
          session,
          """
          UPDATE transactions SET potential_journal_entry_id = CAST(:je AS uuid), potential_match_method = :method,
                 potential_match_confidence = :conf
           WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND journal_entry_id IS NULL
          RETURNING id
          """,
          {"je": match.gl_line["journal_entry_id"], "method": match.method, "conf": match.confidence, "id": match.transaction["id"], "c": str(company_id)},
        ),
      )
      if not error and rows_:
        suggested += 1
        await invoicing.log_match_event(
          session,
          user_id,
          match.transaction["id"],
          "auto_suggested",
          {"matchConfidence": match.confidence, "matchMethod": match.method, "newState": {"potential_journal_entry_id": match.gl_line["journal_entry_id"]}},
        )

  # The matcher chose every pair, a reviewed and ticked dry run included, so a bank text is learned only once it repeats
  # (crm#1746). Never fails the run.
  await link_learning.learn_from_bank_links(session, company_id, applied_links, "automatic")

  return ReconciliationRunResult(
    matches=matches, applied=len(applied_links), errors=errors, skipped_below_threshold=len(below), suggested=suggested, candidates=len(txs)
  )


# ── Status ──────────────────────────────────────────────────────────────────────────────────────────────────────────


async def get_reconciliation_status(
  session: AsyncSession,
  company_id: Any,
  date_from: str | None = None,
  date_to: str | None = None,
  bank_account: str = "1930",
  currency: str = "SEK",
  cash_account_id: str | None = None,
  include_unassigned: bool = True,
) -> dict[str, Any]:
  """getReconciliationStatus: bank transaction totals vs the ledger on the bank account, every figure in the
  account's own currency (see ReconciliationStatus in the TS for each field).

  One read answers every set the status is built from (api.reconciliation.bank_facts): the bank rows of the window
  aligned to their verifikat, the ledger sums, the opening-balance floor (issue #751), the bank's history and the
  ledger-only verifikat. The figures are computed in doubles from the read's exact sums, as the TS does. A failed read
  raises."""
  assert_transaction_scope(cash_account_id, currency)
  facts, error = await db.attempt(
    session,
    lambda: bank_facts.get_bank_reconciliation_facts(session, company_id, bank_account, currency, cash_account_id, include_unassigned, date_from, date_to),
  )
  if error is not None or facts is None:
    raise db_error(error, None) from error

  _log_if_unscoped_across_cash_accounts(
    "getReconciliationStatus",
    facts["read_window_cash_accounts"] or 0,
    cash_account_id=cash_account_id,
    company_id=company_id,
    account_number=bank_account,
    currency=currency,
  )

  effective_from = facts["effective_from"]
  # Candidates over the floored window, not the caller's: this list has to describe the window the totals do.
  unlinked_lines = [_with_link_count(line) for line in facts["candidates"]]

  async def span_open(from_: str, to: str) -> dict[str, Decimal | None]:
    return open_amount_by_entry(await fetch_gl_lines_for_matching(session, company_id, bank_account, from_, to), currency)

  # Verifikat settled against each other (crm#1074) are explained, not open work: they move from one explained term of
  # the bridge to another, never out of it.
  open_by_entry = open_amount_by_entry(unlinked_lines, currency)
  settlements = await resolve_ledger_settlements(session, company_id, bank_account, open_by_entry, span_open)

  def entry_amount(entry_id: str) -> Decimal | None:
    """A foreign account's candidate lines carry no amount in its currency: the read answers each verifikat's own. On
    SEK the candidate lines are all of the verifikat's lines on the account."""
    amounts = facts["entry_amounts"]
    if amounts is not None:
      stated = amounts.get(entry_id, Decimal(0))
      return None if stated is None else round_ore(stated)
    total = 0.0
    for line in unlinked_lines:
      if line["journal_entry_id"] != entry_id:
        continue
      amount = ledger_line_amount_in(line, currency)
      if amount is None:
        return None
      total += to_double(amount)
    return round_ore(total)

  # The verifikat from before the bank's first day have no bank row to answer them: they leave the comparison, which
  # then starts at history_start (crm#1221).
  history_start = facts["bank"]["history_start"]
  before_history = split_before_bank_history(
    history_start=history_start,
    window_from=effective_from,
    window_to=date_to or None,
    lines=unlinked_lines,
    open_by_entry=open_by_entry,
    settled_entry_ids=set(settlements.settled),
    entry_amount=entry_amount,
  )
  before_history_total = to_double(before_history.total)
  open_lines = [
    line for line in unlinked_lines if line["journal_entry_id"] not in settlements.settled and line["journal_entry_id"] not in before_history.entry_ids
  ]

  # Every NON-IGNORED row of the window; ignored ones (feed duplicates, non-business noise) are surfaced apart.
  bank, gl = facts["bank"], facts["gl"]
  bank_total = to_double(bank["total"])
  unmatched_total = to_double(bank["unmatched_total"])

  # gl_1930_balance is the balansräkning's figure, IB included (posted and reversed lines together). A foreign account's
  # IB booked in kronor may not be known in its currency: the movement still is, the balance is not.
  gl_balance = to_double(gl["balance"])
  opening_known = gl["opening_balance"] is not None
  gl_opening = to_double(gl["opening_balance"] or Decimal(0))
  gl_period = gl_balance - gl_opening - before_history_total
  difference = to_double(js_round2(bank_total - gl_period))

  # All or nothing: a partial sum silently understates the side it is meant to explain. Over EVERY ledger-only
  # verifikat, settled or not, so settling verifikat cannot move the unexplained difference.
  ledger_only_total: float | None = 0.0
  for amount in open_by_entry.values():
    if amount is None:
      ledger_only_total = None
      break
    ledger_only_total += to_double(amount)
  # Settled against a verifikat outside the window: still in the period's difference, on a line of their own.
  settled_outside = [entry for entry in settlements.settled.values() if entry.outside_window]
  settled_sum = 0.0
  for entry in settled_outside:
    settled_sum += to_double(entry.amount)
  settled_total = round_ore_double(settled_sum)
  ledger_only_in_history = None if ledger_only_total is None else round_ore_double(round_ore_double(ledger_only_total) - before_history_total)
  unmatched_gl_total = None if ledger_only_in_history is None else round_ore(ledger_only_in_history - settled_total)
  # Zero means every krona of the difference is identified and sits in a list the user can open.
  unexplained = None if ledger_only_in_history is None else round_ore(difference - round_ore_double(unmatched_total) + ledger_only_in_history)

  opening: dict[str, Decimal | None] = {"ledger_balance_before_start": None, "saldo_at_start": None, "opening_difference": None}
  if before_history.split_at:
    opening = await _bank_opening_comparison(
      session,
      company_id,
      bank_account,
      currency,
      cash_account_id=cash_account_id,
      history_start=before_history.split_at,
      window_from=effective_from,
      ib_floor=facts["ib_floor"],
      opening_balance_in_window=round_ore(gl_opening) if opening_known else None,
      before_history_total=before_history.total,
      saldo=facts["saldo"],
    )

  not_reconcilable_reason = "gl_lines_missing_currency_amount" if gl["unconvertible_line_count"] > 0 else None

  return {
    "currency": currency,
    "bank_transaction_total": js_round2(bank_total),
    "bank_transaction_inflow": round_ore(bank["inflow"]),
    "bank_transaction_outflow": round_ore(bank["outflow"]),
    "bank_transaction_count": bank["count"],
    "ignored_transaction_total": round_ore(bank["ignored_total"]),
    "ignored_transaction_count": bank["ignored_count"],
    "gl_1930_balance": js_round2(gl_balance) if opening_known else None,
    "gl_1930_period_movement": js_round2(gl_period),
    "gl_1930_opening_balance": js_round2(gl_opening) if opening_known else None,
    "gl_1930_correction_adjustment": js_round2(gl["correction_adjustment"]),
    "difference": from_double(difference),
    # Both sides must hold: two unmatched rows that offset each other are still unbooked affärshändelser (BFL 5 kap
    # 1-2 §). Unmatched GL lines are deliberately not in the condition.
    "is_reconciled": not_reconcilable_reason is None and abs(difference) < 0.01 and bank["unmatched_count"] == 0,
    "matched_count": bank["matched_count"],
    "unmatched_transaction_count": bank["unmatched_count"],
    "unmatched_transaction_total": round_ore(unmatched_total),
    "unmatched_gl_line_count": len(open_lines),
    "unmatched_gl_line_total": unmatched_gl_total,
    "settled_gl_entry_count": len(settled_outside),
    "settled_gl_line_total": from_double(settled_total),
    "unexplained_difference": unexplained,
    "unconvertible_gl_line_count": gl["unconvertible_line_count"],
    "not_reconcilable_reason": not_reconcilable_reason,
    "history_start": history_start,
    "before_history_count": len(before_history.entry_ids),
    "before_history_total": before_history.total,
    **opening,
  }


# ── The bank's history (crm#1221) ───────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class BankHistorySplit:
  """BankHistorySplit. `split_at`: history_start when it lies inside the window, None otherwise. `entry_ids`: the
  verifikat dated before it that no bank row is linked to and no settlement explains. `total`: their open amounts on
  the account, signed like a bank movement."""

  split_at: str | None = None
  entry_ids: frozenset[str] = frozenset()
  total: Decimal = Decimal(0)


def split_before_bank_history(
  *,
  history_start: str | None,
  window_from: str | None,
  window_to: str | None,
  lines: Sequence[Mapping[str, Any]],
  open_by_entry: Mapping[str, Decimal | None],
  settled_entry_ids: Collection[str],
  entry_amount: Callable[[str], Decimal | None],
) -> BankHistorySplit:
  """splitBeforeBankHistory: which ledger-only verifikat (`lines`: journal_entry_id, entry_date) lie before the bank's
  history. Only when history_start falls inside the window, after its lower bound and on or before its end: a window
  that ends before the history has no bank side, so its verifikat stay listed as missing on the bank. `entry_amount`
  answers a verifikat whose open amount is None; an amount the account's currency cannot express leaves the whole
  window in the comparison."""
  none = BankHistorySplit()
  if not history_start:
    return none
  if window_from and history_start <= window_from:
    return none
  if window_to and history_start > window_to:
    return none
  entry_ids = dict.fromkeys(
    line["journal_entry_id"] for line in lines if line["entry_date"] < history_start and line["journal_entry_id"] not in settled_entry_ids
  )
  total = 0.0
  for entry_id in entry_ids:
    amount = open_by_entry.get(entry_id)
    if amount is None:
      amount = entry_amount(entry_id)
    if amount is None:
      return none
    total += to_double(amount)
  return BankHistorySplit(history_start, frozenset(entry_ids), round_ore(total))


async def _ledger_balance_before_window(
  session: AsyncSession, company_id: Any, bank_account: str, currency: str, window_from: str | None, ib_floor: str | None
) -> Decimal | None:
  """ledgerBalanceBeforeWindow: the ledger balance before the window starts. 0 when the window has no lower bound or
  starts at the account's opening balance; otherwise from the latest IB before it, SEK only. A failed read raises."""
  if not window_from or window_from == ib_floor:
    return Decimal(0)
  if currency != "SEK":
    return None
  floor = await find_opening_balance_floor(session, company_id, bank_account, add_days_iso(window_from, -1))
  return await sum_account_balance(session, company_id, bank_account, from_date=floor.date if floor else None, before_date=window_from)


def _bank_saldo_at_start(cash_account_id: str | None, history_start: str, saldo: bank_facts.BankSaldoFacts | None) -> Decimal | None:
  """bankSaldoAtStart: the balance the bank last reported less every non-ignored row through that day: what stood before
  the first one. None when the account reports none, or one older than the history itself."""
  if not cash_account_id or not saldo or saldo["balance"] is None or not saldo["balance_updated_at"]:
    return None
  balance_date = today_iso_stockholm(datetime.fromisoformat(saldo["balance_updated_at"]))
  if balance_date < history_start:
    return None
  # The rows were summed through the database's own Stockholm date of the timestamp: a mismatch is a broken read.
  if saldo["balance_date"] != balance_date or saldo["rows_total"] is None:
    return None
  return round_ore(to_double(saldo["balance"]) - to_double(saldo["rows_total"]))


async def _bank_opening_comparison(
  session: AsyncSession,
  company_id: Any,
  bank_account: str,
  currency: str,
  *,
  cash_account_id: str | None,
  history_start: str,
  window_from: str | None,
  ib_floor: str | None,
  opening_balance_in_window: Decimal | None,
  before_history_total: Decimal,
  saldo: bank_facts.BankSaldoFacts | None,
) -> dict[str, Decimal | None]:
  """bankOpeningComparison: where the books before the bank's history end against where the bank starts. The ledger side
  is what stood before the window, the opening balance in it, and the verifikat that moved out of the comparison. Never
  raises: a read that fails leaves its side unknown."""
  before: Decimal | None
  try:
    async with session.begin_nested():
      before = await _ledger_balance_before_window(session, company_id, bank_account, currency, window_from, ib_floor)
  except Exception as err:
    log.warn("bank opening comparison: ledger balance read failed", {"companyId": str(company_id), "error": str(err)})
    before = None
  ledger = (
    None
    if before is None or opening_balance_in_window is None
    else round_ore(to_double(before) + to_double(opening_balance_in_window) + to_double(before_history_total))
  )
  at_start = _bank_saldo_at_start(cash_account_id, history_start, saldo)
  return {
    "ledger_balance_before_start": ledger,
    "saldo_at_start": at_start,
    "opening_difference": None if at_start is None or ledger is None else round_ore(to_double(at_start) - to_double(ledger)),
  }


# ── Manual link / unlink ────────────────────────────────────────────────────────────────────────────────────────────


def _refused(code: BankLinkRefusalCode, error: str) -> dict[str, Any]:
  return {"success": False, "error": error, "code": code}


# Why the bank-anchor guards refused a link, per raised name, in words that say what to change.
_BANK_ANCHOR_REASON = {
  "BANK_ANCHOR_SETTLEMENT_CHANGED": "Kopplingen nekades: verifikationen bokför inte beloppet på bankkontot åt samma håll som transaktionen, "
  + "eller vid en delning som sin del av den. Ett uttag ska stå i kredit på bankkontot och en insättning i debet.",
  "BANK_ANCHOR_SPLIT_UNBALANCED": "Kopplingen nekades: transaktionen fördelas på verifikationer i båda riktningar, och delarna blir inte "
  + "tillsammans transaktionens belopp. Fördela hela beloppet, så att delarna summerar till transaktionen.",
  "BANK_ANCHOR_CASH_ACCOUNT_CHANGED": "Kopplingen nekades: transaktionens bankkonto finns inte längre, eller har en annan valuta än "
  + "transaktionen. Flytta transaktionen till rätt bankkonto innan du kopplar den.",
  "BANK_ANCHOR_BINDING_IN_USE": "Kopplingen nekades: transaktionen skulle flyttas till ett annat bankkonto, men den är redan kopplad på det "
  + "konto där den ligger. Ta bort den befintliga kopplingen först.",
}


def _bank_anchor_refusal(error: DBAPIError) -> dict[str, Any] | None:
  """bankAnchorRefusal: a link write the bank-anchor guards refused, as its own refusal instead of WRITE_FAILED's
  "Försök igen": a retry fails the same way every time. None for any other database error."""
  fields = database_error_fields(error) or {}
  message = fields.get("message")
  if fields.get("code") != "PT409" or not isinstance(message, str) or not message.startswith("BANK_ANCHOR_"):
    return None
  return _refused(
    "BANK_ANCHOR_REFUSED",
    _BANK_ANCHOR_REASON.get(message)
    or "Kopplingen nekades: transaktionen och verifikationen stämmer inte längre med varandra på bankkontot. Kontrollera dem innan du kopplar.",
  )


async def _transaction_with_junction(session: AsyncSession, company_id: Any, transaction_id: str) -> tuple[Row | None, list[Row]]:
  """`select('*, transaction_voucher_links(journal_entry_id, role)')...single()`: the row and its junction rows."""
  if not is_uuid(transaction_id):
    return None, []
  tx = await db.one(
    session, "SELECT * FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)", {"id": transaction_id, "c": str(company_id)}
  )
  if tx is None:
    return None, []
  junction = await db.rows(
    session, "SELECT journal_entry_id, role FROM transaction_voucher_links WHERE transaction_id = CAST(:id AS uuid)", {"id": transaction_id}
  )
  return tx, junction


async def _ledger_of(session: AsyncSession, company_id: Any, cash_account_id: str) -> str | None:
  row = await db.one(
    session,
    "SELECT ledger_account FROM cash_accounts WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
    {"id": cash_account_id, "c": str(company_id)},
  )
  return row.get("ledger_account") if row else None


async def manual_link(
  session: AsyncSession,
  company_id: Any,
  transaction_id: str,
  journal_entry_id: str,
  user_id: Any,
  account_number: str = "1930",
  *,
  anchor_underlag: bool = False,
  link_basis: str | Mapping[str, Any],
  bank_leg_overrun: Decimal | None = None,
) -> dict[str, Any]:
  """manualLink: link a transaction to an existing posted verifikat with a line on the account (or on a sibling ledger
  of the same physical account, re-pointing the row there, #1643). `{success, error?, code?}`.

  `anchor_underlag`: someone chose the link, so the row's pinned document and the inkorg items matched to it go onto
  the verifikat (crm#1101), best-effort. `link_basis`: why the row is linked
  (transactions.link_basis), a door or `{basis, evidence?}`. `bank_leg_overrun`: the signed amount the row may take
  beyond the verifikat's bank leg because the same act books it (the residual of book_residual_and_link).

  Every check is the bank link core's (api.transactions.bank_link)."""
  prepared = await prepare_bank_link(
    session,
    company_id,
    transaction_id=transaction_id,
    journal_entry_id=journal_entry_id,
    account_number=account_number,
    bank_leg_overrun=bank_leg_overrun or None,
  )
  if isinstance(prepared, BankLinkRefusal):
    return _refused(prepared.code, prepared.error)

  failed = await write_bank_link(
    session, company_id, transaction_id=transaction_id, journal_entry_id=journal_entry_id, prepared=prepared, link_basis=link_basis
  )
  if failed == "race":
    return _refused("LINK_RACE", ALREADY_LINKED)
  if failed is not None:
    return _bank_anchor_refusal(failed) or _refused("WRITE_FAILED", "Kunde inte koppla transaktionen. Försök igen.")

  if anchor_underlag:
    await inbox_underlag.propagate_underlag_for_booked_transaction(session, company_id, transaction_id, journal_entry_id)
  await _emit_reconciled(session, prepared.tx, journal_entry_id, "manual", user_id, company_id)
  # The row teaches its bank text from this verifikat (crm#1746): at once when someone chose the pair, only once it
  # repeats when the system guessed it. Never fails the link.
  await link_learning.learn_from_bank_link(
    session, company_id, {"transactionId": transaction_id, "journalEntryId": journal_entry_id}, "explicit" if anchor_underlag else "automatic"
  )
  return {"success": True}


async def link_transaction_to_vouchers(
  session: AsyncSession,
  company_id: Any,
  transaction_id: str,
  allocations: Sequence[Mapping[str, Any]],
  user_id: Any,
  account_number: str = "1930",
  *,
  dry_run: bool = False,
) -> dict[str, Any]:
  """linkTransactionToVouchers: split ONE bank transaction over several posted verifikat (1:N, #1553), one
  'bank_line' transaction_voucher_links row per verifikat with its signed slice (an omitted amount is what the
  voucher has left on the account). All or nothing. `{success, error?, code?, allocations?}`."""
  journal_entry_ids = [str(a["journal_entry_id"]) for a in allocations]
  if len(set(journal_entry_ids)) != len(journal_entry_ids):
    return _refused("INVALID_SPLIT", "Samma verifikat förekommer flera gånger i fördelningen.")
  if len(journal_entry_ids) < 2:
    return _refused("INVALID_SPLIT", "En delning kräver minst två verifikat.")
  if len(journal_entry_ids) > MAX_BANK_ROW_SPLIT:
    return _refused("INVALID_SPLIT", f"En delning kan omfatta högst {MAX_BANK_ROW_SPLIT} verifikat.")

  tx, junction_rows = await _transaction_with_junction(session, company_id, transaction_id)
  if tx is None:
    return _refused("TRANSACTION_NOT_FOUND", "Transaktionen kunde inte hittas.")
  if tx.get("is_ignored") is True:
    return _refused("TRANSACTION_IGNORED", "Transaktionen är ignorerad. Återställ den innan du kopplar.")
  if junction_rows:
    return _refused("TRANSACTION_ALREADY_LINKED", ALREADY_LINKED)
  if isinstance(tx.get("journal_entry_id"), str) and await transactions_service.has_live_journal_entry_link(session, company_id, tx["journal_entry_id"]):
    return _refused("TRANSACTION_ALREADY_LINKED", ALREADY_LINKED)
  # A payment row settles the row with the pointer left NULL. bank_row_anchors counts one only while a live verifikat
  # stands behind it: one without leaves the row open everywhere else (crm#1827).
  anchors, anchor_error = await db.attempt(
    session,
    lambda: db.rows(
      session,
      """
      SELECT journal_entry_id FROM bank_row_anchors
       WHERE company_id = CAST(:c AS uuid) AND transaction_id = CAST(:id AS uuid) AND via = 'payment' LIMIT 1
      """,
      {"c": str(company_id), "id": transaction_id},
    ),
  )
  if anchor_error is not None or anchors is None:
    # An unread anchor must never read as a free row.
    return _refused("WRITE_FAILED", "Kunde inte läsa transaktionens befintliga kopplingar. Försök igen.")
  if anchors:
    holder = await db.one(
      session,
      "SELECT voucher_series, voucher_number FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND id = CAST(:je AS uuid)",
      {"c": str(company_id), "je": anchors[0]["journal_entry_id"]},
    )
    voucher = f" {format_voucher(holder)}" if holder and holder["voucher_number"] is not None else ""
    return _refused(
      "TRANSACTION_ALREADY_LINKED",
      f"Transaktionen är redan bokförd som en fakturabetalning på verifikat{voucher}, så den kan inte kopplas en gång till. "
      + "Är den bokningen fel: makulera det verifikatet först, sedan går raden att koppla.",
    )

  if isinstance(tx.get("cash_account_id"), str):
    ledger = await _ledger_of(session, company_id, tx["cash_account_id"])
    if ledger and ledger != account_number:
      return _refused("TRANSACTION_OTHER_ACCOUNT", f"Transaktionen hör till {ledger}, inte {account_number}")

  valid_ids = [i for i in journal_entry_ids if is_uuid(i)]
  entries = await db.rows(
    session,
    """
    SELECT id, status, voucher_series, voucher_number, source_type FROM journal_entries
     WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))
    """,
    {"c": str(company_id), "ids": valid_ids},
  )
  entry_by_id = {e["id"]: e for e in entries}

  currency = tx["currency"] if isinstance(tx.get("currency"), str) and tx["currency"] else "SEK"
  lines = await db.rows(
    session,
    """
    SELECT journal_entry_id, debit_amount, credit_amount, currency, amount_in_currency FROM journal_entry_lines
     WHERE journal_entry_id = ANY(CAST(:ids AS uuid[])) AND account_number = :acct ORDER BY id
    """,
    {"ids": valid_ids, "acct": account_number},
  )
  refusal = refuse_split_entries(allocations, entry_by_id)
  if refusal:
    return refusal
  # What other rows on this cash account already hold of each verifikat, by pointer or by slice (GitHub #3507): two
  # full-size slices on one verifikat would count its line twice.
  held = await read_bank_leg_holders(session, company_id, journal_entry_ids, [transaction_id])
  if held is None:
    return _refused("WRITE_FAILED", "Kunde inte läsa verifikatens befintliga kopplingar. Försök igen.")
  held_by_entry = held_on_account(held, tx["cash_account_id"], currency)
  outcome = resolve_voucher_allocations(allocations, entry_by_id, lines, tx.get("amount"), currency, account_number, held_by_entry)
  if not outcome["success"] or dry_run:
    return outcome
  resolved: list[dict[str, Any]] = outcome["allocations"]

  previous = tx["journal_entry_id"] if isinstance(tx.get("journal_entry_id"), str) else None
  lock = "journal_entry_id IS NULL" if previous is None else "journal_entry_id = CAST(:prev AS uuid)"
  params: dict[str, Any] = {"id": transaction_id, "c": str(company_id)}
  if previous is not None:
    params["prev"] = previous
  locked, lock_error = await db.attempt(
    session,
    lambda: db.rows(
      session,
      f"""
      UPDATE transactions SET journal_entry_id = NULL, reconciliation_method = 'manual', is_business = true,
             potential_journal_entry_id = NULL, potential_match_method = NULL, potential_match_confidence = NULL
       WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND {lock}
      RETURNING id
      """,
      params,
    ),
  )
  if lock_error:
    return _refused("WRITE_FAILED", "Kunde inte koppla transaktionen. Försök igen.")
  if not locked:
    return _refused("LINK_RACE", ALREADY_LINKED)

  basis = bookkeeping.link_basis_columns("user_confirmed")
  _, insert_error = await db.attempt(
    session,
    lambda: db.execute(
      session,
      """
      INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role, link_basis, link_evidence)
      SELECT CAST(:u AS uuid), CAST(:c AS uuid), CAST(:id AS uuid), x.je, x.amount, 'bank_line', :basis, CAST(:evidence AS jsonb)
        FROM unnest(CAST(:jes AS uuid[]), CAST(:amounts AS numeric[])) AS x(je, amount)
      """,
      {
        "u": str(user_id),
        "c": str(company_id),
        "id": transaction_id,
        "jes": [a["journal_entry_id"] for a in resolved],
        "amounts": [a["amount"] for a in resolved],
        "basis": basis["link_basis"],
        "evidence": _json_or_none(basis["link_evidence"]),
      },
    ),
  )
  if insert_error:
    # Roll the lock back so the row is exactly where it was.
    await db.execute(
      session,
      "DELETE FROM transaction_voucher_links WHERE company_id = CAST(:c AS uuid) AND transaction_id = CAST(:id AS uuid)",
      {"c": str(company_id), "id": transaction_id},
    )
    await db.execute(
      session,
      """
      UPDATE transactions SET journal_entry_id = CAST(:prev AS uuid), reconciliation_method = :method, is_business = :biz
       WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
      """,
      {
        "prev": previous,
        "method": tx["reconciliation_method"] if isinstance(tx.get("reconciliation_method"), str) else None,
        "biz": tx["is_business"] if isinstance(tx.get("is_business"), bool) else None,
        "id": transaction_id,
        "c": str(company_id),
      },
    )
    log.error(
      "linkTransactionToVouchers: junction insert failed, lock rolled back", insert_error, {"companyId": str(company_id), "transactionId": transaction_id}
    )
    return _bank_anchor_refusal(insert_error) or _refused("WRITE_FAILED", "Kunde inte koppla transaktionen. Försök igen.")

  await invoicing.log_match_event(
    session,
    user_id,
    transaction_id,
    "matched",
    {
      "matchMethod": "manual",
      "newState": {"journal_entry_ids": [a["journal_entry_id"] for a in resolved], "allocations": resolved, "reconciliation_method": "manual"},
    },
  )
  for a in resolved:
    await _emit_reconciled(session, tx, a["journal_entry_id"], "manual", user_id, company_id)
  return {"success": True, "allocations": resolved}


def _split_label(entry_by_id: Mapping[str, Mapping[str, Any]], entry_id: str) -> str:
  entry = entry_by_id.get(entry_id)
  return format_voucher(entry) if entry and entry.get("voucher_number") is not None else entry_id[:8]


def refuse_split_entries(allocations: Sequence[Mapping[str, Any]], entry_by_id: Mapping[str, Mapping[str, Any]]) -> dict[str, Any] | None:
  """linkTransactionToVouchers' entry checks: each verifikat posted and a bank movement."""
  for item in allocations:
    eid = str(item["journal_entry_id"])
    found = entry_by_id.get(eid)
    if not found:
      return _refused("ENTRY_NOT_FOUND", f"Verifikationen {eid} kunde inte hittas.")
    if found.get("status") == "reversed":
      return _refused("ENTRY_REVERSED", f"Verifikat {_split_label(entry_by_id, eid)} är makulerat och kan inte kopplas.")
    if found.get("status") != "posted":
      return _refused("ENTRY_NOT_POSTED", f"Verifikat {_split_label(entry_by_id, eid)} är inte bokförd ännu.")
    if not is_bank_movement_entry(found):
      return _refused("ENTRY_NOT_BANK_MOVEMENT", f"Verifikat {_split_label(entry_by_id, eid)} är en ingående balans eller en storno och kan inte kopplas.")
  return None


def held_on_account(held: Mapping[str, Sequence[BankLegHolder]], cash_account_id: str | None, currency: str) -> dict[str, float]:
  """What rows on the same cash account and in the same currency hold of each verifikat, summed as the TS's doubles."""
  out: dict[str, float] = {}
  for entry_id, holders in held.items():
    amount = 0.0
    for holder in holders_on_account(holders, cash_account_id=cash_account_id, currency=currency):
      amount += to_double(holder.amount)
    out[entry_id] = round_ore_double(amount)
  return out


def resolve_voucher_allocations(
  allocations: Sequence[Mapping[str, Any]],
  entry_by_id: Mapping[str, Mapping[str, Any]],
  lines: Sequence[Mapping[str, Any]],
  tx_amount_raw: Any,
  currency: str,
  account_number: str,
  held_by_entry: Mapping[str, float],
) -> dict[str, Any]:
  """linkTransactionToVouchers from the nets to the slice-sum check, over what it read: each verifikat's net movement on
  the account in the transaction's currency, less what other rows hold of it (`held_by_entry`), each slice (the given
  amount, else that remainder) on the same side and within it, and the slices summing to the row.
  `{success: True, allocations}` or the refusal.

  In doubles, as the TS computes: the net is `roundOre((prev ?? 0) + amount)` per line on the double the line answers
  (ledger_line_amount_in), so a voucher with several sub-öre lines nets as Node does (637.88 and -612.845 net 25.03
  there; the exact 25.035 would round to 25.04). The checks and the slice sum compare doubles; the slices persisted
  as allocated_amount are from_double of the TS's numbers. `lines` in line id order (the TS read has no .order();
  see DECISIONS)."""

  net_by_entry: dict[str, float | None] = {}
  for line in lines:
    amount = ledger_line_amount_in(line, currency)
    eid = str(line["journal_entry_id"])
    prev = net_by_entry[eid] if eid in net_by_entry else 0.0
    net_by_entry[eid] = None if prev is None or amount is None else round_ore_double(prev + to_double(amount))

  tx_amount = round_ore_double(to_double(db.num(tx_amount_raw)))
  resolved: list[dict[str, Any]] = []
  slices: list[float] = []
  for item in allocations:
    eid = str(item["journal_entry_id"])
    label = _split_label(entry_by_id, eid)
    if eid not in net_by_entry:
      return _refused("NOT_SETTLED", f"Verifikat {label} saknar rad på {account_number}")
    net = net_by_entry[eid]
    if net is None:
      return _refused("NOT_SETTLED", f"Verifikat {label} saknar belopp i {currency} på {account_number}")
    held = held_by_entry.get(eid, 0.0)
    remainder = round_ore_double(net - held)
    if abs(held) >= VOUCHER_LINK_TOLERANCE_DOUBLE and (abs(remainder) < VOUCHER_LINK_TOLERANCE_DOUBLE or _js_sign(remainder) != _js_sign(net)):
      return _refused("OVER_ALLOCATED", f"Verifikat {label} är redan helt kopplat på {account_number} till andra transaktioner.")
    raw = item.get("amount")
    slice_ = round_ore_double(to_double(db.num(raw)) if raw is not None else remainder)
    if abs(slice_) < VOUCHER_LINK_TOLERANCE_DOUBLE:
      return _refused("NOT_SETTLED", f"Beloppet för verifikat {label} får inte vara 0.")
    if _js_sign(slice_) != _js_sign(net):
      return _refused("NOT_SETTLED", f"Beloppet för verifikat {label} har fel riktning: verifikatet bokför {js_number(net)} på {account_number}.")
    if abs(slice_) > abs(net) + VOUCHER_LINK_TOLERANCE_DOUBLE:
      return _refused(
        "NOT_SETTLED",
        f"Beloppet för verifikat {label} ({js_number(slice_)}) är större än verifikatets rad på {account_number} ({js_number(net)}).",
      )
    if abs(slice_) > abs(remainder) + VOUCHER_LINK_TOLERANCE_DOUBLE:
      return _refused(
        "OVER_ALLOCATED",
        f"Beloppet för verifikat {label} ({js_number(slice_)}) är större än det som återstår av verifikatets rad på {account_number} "
        + f"({js_number(remainder)}): resten är redan kopplad till andra transaktioner.",
      )
    slices.append(slice_)
    resolved.append({"journal_entry_id": eid, "amount": from_double(slice_)})
  total = 0.0
  for s in slices:
    total += s
  slice_sum = round_ore_double(total)
  if abs(slice_sum - tx_amount) > VOUCHER_LINK_TOLERANCE_DOUBLE:
    return _refused("NOT_SETTLED", f"Fördelningen ({js_number(slice_sum)}) stämmer inte med transaktionens belopp ({js_number(tx_amount)}).")
  return {"success": True, "allocations": resolved}


def is_unlinkable_bank_link(row: Mapping[str, Any]) -> bool:
  """isUnlinkableBankLink: whether koppla-bort may undo a bank row's link. A link records how the row was paired with a
  verifikat that already existed (reconciliation_method: the matcher's auto_* or 'manual'); a row without one was booked
  from itself, so its verifikat is its booking, undone by storno and never by unlinking."""
  return bool(row.get("reconciliation_method"))


async def unlink_reconciliation(session: AsyncSession, company_id: Any, transaction_id: str, user_id: Any) -> dict[str, Any]:
  """unlinkReconciliation: clear the pointer and every junction anchor of a reconciliation-linked row (a 1:N split
  row has no pointer). Refused for a categorization-created entry. `{success, previousJournalEntryIds}` or
  `{success, code, error, cause?}`: code TRANSACTION_NOT_FOUND, NOT_LINKED, LINK_IS_BOOKING or DB_ERROR, whose cause is
  the database error."""
  tx: Row | None = None
  if is_uuid(transaction_id):
    tx, read_error = await db.attempt(
      session,
      lambda: db.one(
        session,
        "SELECT id, journal_entry_id, reconciliation_method FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
        {"id": transaction_id, "c": str(company_id)},
      ),
    )
    if read_error is not None:
      return {"success": False, "code": "DB_ERROR", "error": "Failed to read transaction", "cause": read_error}
  if tx is None:
    return {"success": False, "code": "TRANSACTION_NOT_FOUND", "error": "Transaction not found"}

  previous: list[str] = [tx["journal_entry_id"]] if tx.get("journal_entry_id") else []
  if not tx.get("journal_entry_id"):
    junction = await db.rows(
      session,
      "SELECT journal_entry_id FROM transaction_voucher_links WHERE company_id = CAST(:c AS uuid) AND transaction_id = CAST(:id AS uuid)",
      {"c": str(company_id), "id": transaction_id},
    )
    previous.extend(row["journal_entry_id"] for row in junction)
    if not previous:
      return {"success": False, "code": "NOT_LINKED", "error": "Transaction is not linked to any journal entry"}

  if not is_unlinkable_bank_link(tx):
    return {
      "success": False,
      "code": "LINK_IS_BOOKING",
      "error": "Cannot unlink a categorization-created entry. Use storno to reverse it instead.",
    }

  _, error = await db.attempt(
    session,
    lambda: db.execute(
      session,
      """
      UPDATE transactions SET journal_entry_id = NULL, reconciliation_method = NULL, is_business = NULL
       WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
      """,
      {"id": transaction_id, "c": str(company_id)},
    ),
  )
  if error is not None:
    return {"success": False, "code": "DB_ERROR", "error": "Failed to unlink transaction", "cause": error}

  await db.guarded(
    session,
    lambda: db.execute(
      session,
      "DELETE FROM transaction_voucher_links WHERE company_id = CAST(:c AS uuid) AND transaction_id = CAST(:id AS uuid)",
      {"c": str(company_id), "id": transaction_id},
    ),
    None,
  )
  await invoicing.log_match_event(
    session,
    user_id,
    transaction_id,
    "unmatched",
    {
      "previousState": {
        "journal_entry_id": previous[0] if previous else None,
        "journal_entry_ids": previous,
        "reconciliation_method": tx["reconciliation_method"],
      }
    },
  )
  return {"success": True, "previousJournalEntryIds": previous}


def _shift_iso_date(d: str, days: int) -> str:
  try:
    return (date.fromisoformat(d[:10]) + timedelta(days=days)).isoformat()
  except ValueError:
    return d


def _js_sign(x: float) -> float:
  return 1.0 if x > 0 else -1.0 if x < 0 else x


def pick_voucher_link_transaction(movement: Decimal, candidates: list[dict[str, Any]]) -> Any:
  """autoReconcileTransactionForLinkedVoucher's candidate filter: the one unbooked row whose |amount| is within
  VOUCHER_LINK_AMOUNT_TOLERANCE of the voucher's bank movement and on the same side, else None (none, or two that
  would need a guess). Computed on doubles as the TS does: |100.01| - |100.005| is 0.00500000000000966 there, outside
  the band, where the exact Decimal difference 0.005 would sit on it (pinned by tests/parity/reconciliation)."""
  move = to_double(movement)
  if abs(move) <= VOUCHER_LINK_TOLERANCE_DOUBLE:
    return None
  matches = []
  for t in candidates:
    amt = to_double(db.num(t["amount"]))
    if abs(abs(amt) - abs(move)) > VOUCHER_LINK_TOLERANCE_DOUBLE:
      continue
    if _js_sign(amt) == _js_sign(move):
      matches.append(t)
  return matches[0]["id"] if len(matches) == 1 else None


async def auto_reconcile_transaction_for_linked_voucher(
  session: AsyncSession,
  company_id: Any,
  user_id: Any,
  journal_entry_id: str,
  *,
  invoice_id: str | None = None,
  supplier_invoice_id: str | None = None,
  date_window_days: int | None = None,
) -> dict[str, str] | None:
  """autoReconcileTransactionForLinkedVoucher: after an invoice is linked to a verifikat, link the ONE unbooked bank
  transaction that matches the voucher's single cash-account line (same amount and direction, within the date
  window), through manual_link. `{linkedTransactionId}` or None; conservative by contract. A verifikat a row already
  holds gets no other row: that row takes the invoice tag instead (#204)."""
  window = date_window_days if date_window_days is not None else VOUCHER_LINK_DATE_WINDOW_DAYS
  # By pointer or by a bank_line slice (GitHub #3507). A failed read links nothing: this path is best-effort.
  held = await read_bank_leg_holders(session, company_id, [journal_entry_id])
  if held is None:
    return None
  holders = held.get(str(journal_entry_id), [])

  entry = await db.one(
    session,
    "SELECT id, entry_date, status FROM journal_entries WHERE id = CAST(:je AS uuid) AND company_id = CAST(:c AS uuid)",
    {"je": journal_entry_id, "c": str(company_id)},
  )
  if not entry or entry.get("status") != "posted" or not entry.get("entry_date"):
    return None
  lines = await db.rows(
    session,
    """
    SELECT account_number, debit_amount, credit_amount, currency, amount_in_currency FROM journal_entry_lines
     WHERE journal_entry_id = CAST(:je AS uuid) ORDER BY id
    """,
    {"je": journal_entry_id},
  )
  if not lines:
    return None
  cash_rows = await db.rows(
    session, "SELECT id, ledger_account, currency, is_primary FROM cash_accounts WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)}
  )
  cash_by_account: dict[str, dict[str, Any]] = {}
  for raw in cash_rows:
    if raw.get("ledger_account"):
      cash_by_account[raw["ledger_account"]] = {"id": raw["id"], "currency": raw.get("currency") or "SEK", "is_primary": raw.get("is_primary") or False}
  if not cash_by_account:
    cash_by_account["1930"] = {"id": None, "currency": "SEK", "is_primary": True}

  cash_lines = [line for line in lines if line["account_number"] in cash_by_account]
  if len(cash_lines) != 1:
    return None
  cash_line = cash_lines[0]
  account_number = cash_line["account_number"]
  cash_account = cash_by_account[account_number]
  movement = ledger_line_amount_in(cash_line, cash_account["currency"])
  if movement is None or to_double(abs(movement)) <= VOUCHER_LINK_TOLERANCE_DOUBLE:
    return None

  if holders:
    await _tag_held_bank_row(
      session,
      company_id,
      user_id,
      str(journal_entry_id),
      holders,
      cash_account,
      movement,
      invoice_id=invoice_id,
      supplier_invoice_id=supplier_invoice_id,
    )
    return None

  scope_sql, scope_params = scope_transactions_to_account(cash_account["id"], cash_account["currency"], cash_account["is_primary"])
  candidates = await db.rows(
    session,
    f"""
    SELECT id, amount FROM open_bank_rows
     WHERE company_id = CAST(:c AS uuid) AND journal_entry_id IS NULL
       AND date >= CAST(:f AS date) AND date <= CAST(:t AS date) AND {scope_sql}
    """,
    {
      "c": str(company_id),
      "f": date.fromisoformat(_shift_iso_date(entry["entry_date"], -window)),
      "t": date.fromisoformat(_shift_iso_date(entry["entry_date"], window)),
      **scope_params,
    },
  )
  transaction_id = pick_voucher_link_transaction(movement, candidates)
  if transaction_id is None:
    return None
  result = await manual_link(
    session,
    company_id,
    transaction_id,
    journal_entry_id,
    user_id,
    account_number,
    # Nobody chose this row: it is the only unbooked one with the voucher's amount, direction and date.
    link_basis={"basis": "rule_amount_date", "evidence": {"rule_id": "linked_voucher_single_amount_match"}},
  )
  if not result["success"]:
    return None

  tag = _invoice_tag_for(invoice_id, supplier_invoice_id)
  if tag:
    sets = ", ".join(f"{k} = CAST(:{k} AS uuid)" for k in tag)
    await db.execute(
      session,
      f"UPDATE transactions SET {sets} WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {**tag, "id": transaction_id, "c": str(company_id)},
    )

  await invoicing.log_match_event(
    session,
    user_id,
    transaction_id,
    "linked_to_existing_voucher",
    {
      "invoiceId": invoice_id,
      "supplierInvoiceId": supplier_invoice_id,
      "matchMethod": "invoice_voucher_link",
      "newState": {"journal_entry_id": journal_entry_id, "reconciliation_method": "manual"},
    },
  )
  return {"linkedTransactionId": transaction_id}


def _invoice_tag_for(invoice_id: str | None, supplier_invoice_id: str | None) -> dict[str, Any] | None:
  """invoiceTagFor: the tag a bank row gets when the verifikat it holds is linked to a (supplier) invoice, with the match
  hints that link makes dead. None without an invoice."""
  if not invoice_id and not supplier_invoice_id:
    return None
  tag: dict[str, Any] = {"potential_invoice_id": None, "potential_rot_rut_payout_request_id": None}
  if invoice_id:
    tag["invoice_id"] = invoice_id
  if supplier_invoice_id:
    tag["supplier_invoice_id"] = supplier_invoice_id
    tag["potential_supplier_invoice_id"] = None
  return tag


async def _tag_held_bank_row(
  session: AsyncSession,
  company_id: Any,
  user_id: Any,
  journal_entry_id: str,
  holders: Sequence[BankLegHolder],
  cash_account: Mapping[str, Any],
  movement: Decimal,
  *,
  invoice_id: str | None,
  supplier_invoice_id: str | None,
) -> bool:
  """tagHeldBankRow: the invoice tag on the bank row that already holds the verifikat, and nothing else. Only for its one
  holder, on its bank account and in its direction, by pointer, holding no other verifikat and carrying no invoice tag;
  the update repeats the pointer and no-tag conditions. Best-effort: a refused write is logged and tags nothing."""
  tag = _invoice_tag_for(invoice_id, supplier_invoice_id)
  if not tag or len(holders) != 1:
    return False
  holder = holders[0]
  if len(holders_on_account(holders, cash_account_id=cash_account["id"], currency=cash_account["currency"])) != 1:
    return False
  if _js_sign(to_double(holder.amount)) != _js_sign(to_double(movement)):
    return False

  params = {"id": holder.transaction_id, "c": str(company_id), "held": journal_entry_id}
  row, read_error = await db.attempt(
    session,
    lambda: db.one(
      session,
      """
      SELECT t.journal_entry_id, t.invoice_id, t.supplier_invoice_id,
             EXISTS (
               SELECT 1 FROM transaction_voucher_links l
                WHERE l.transaction_id = t.id AND l.role = 'bank_line' AND l.journal_entry_id <> CAST(:held AS uuid)
             ) AS holds_another
        FROM transactions t WHERE t.id = CAST(:id AS uuid) AND t.company_id = CAST(:c AS uuid)
      """,
      params,
    ),
  )
  if read_error is not None or row is None:
    return False
  if row["journal_entry_id"] != journal_entry_id or row["invoice_id"] or row["supplier_invoice_id"] or row["holds_another"]:
    return False

  sets = ", ".join(f"{k} = CAST(:{k} AS uuid)" for k in tag)
  tagged, error = await db.attempt(
    session,
    lambda: db.rows(
      session,
      f"""
      UPDATE transactions SET {sets}
       WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND journal_entry_id = CAST(:held AS uuid)
         AND invoice_id IS NULL AND supplier_invoice_id IS NULL
      RETURNING id
      """,
      {**params, **tag},
    ),
  )
  if error is not None:
    fields = database_error_fields(error) or {}
    log.warn(
      "invoice tag on the bank row holding the verifikat not written",
      {
        "companyId": str(company_id),
        "transactionId": holder.transaction_id,
        "journalEntryId": journal_entry_id,
        "code": fields.get("code"),
        "reason": fields.get("message"),
      },
    )
    return False
  if not tagged:
    return False

  await invoicing.log_match_event(
    session,
    user_id,
    holder.transaction_id,
    "linked_to_existing_voucher",
    {
      "invoiceId": invoice_id,
      "supplierInvoiceId": supplier_invoice_id,
      "matchMethod": "invoice_voucher_link",
      "previousState": {"journal_entry_id": journal_entry_id, "invoice_id": None, "supplier_invoice_id": None},
      "newState": {"journal_entry_id": journal_entry_id, "invoice_id": invoice_id, "supplier_invoice_id": supplier_invoice_id},
    },
  )
  return True
