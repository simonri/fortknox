"""Bank reconciliation: 4-pass automatic matching of bank transactions to verifikat, the status bridge, and the manual
link / 1:N split / unlink paths (port of src/lib/reconciliation/bank-reconciliation.ts, ported early by
reconciliation.api.01).

The TS's PostgREST reads become plain SQL (api.reconciliation.db). Its paginated reads (fetchAllRows over PostgREST's
1000-row cap) are single ordered SELECTs; the two-step entry-lines fetch of the status read is one join with the same
filters. Reads whose error the TS swallowed run in a savepoint and answer the TS's fallback.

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
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import service as bookkeeping
from api.bookkeeping.ledger_line_amount import ledger_line_amount_in as ledger_line_amount_in
from api.cash_accounts import service as cash_accounts
from api.common.gl_lines import get_unlinked_gl_lines
from api.common.invariants.uuid import is_uuid
from api.common.js_json import js_number
from api.common.logger import create_logger
from api.events.bus import event_bus
from api.events.types import TransactionReconciled, event
from api.invoices import service as invoicing
from api.money import from_double, js_round2, round_ore, round_ore_double, to_double
from api.reconciliation import db
from api.reconciliation.gl_lines import get_account_gl_lines_for_matching
from api.transactions import inbox_underlag
from api.transactions import service as transactions_service

log = create_logger("reconciliation.bank")

type Row = dict[str, Any]

DEFAULT_UNATTENDED_CONFIDENCE_THRESHOLD = 0.9
"""Confidence floor for UNATTENDED auto-apply (nightly sync, cron): auto_fuzzy (0.75) and auto_date_range (0.85) are
never committed without review; auto_exact (0.95) and auto_reference (0.90) still apply."""

VOUCHER_LINK_AMOUNT_TOLERANCE = Decimal("0.005")
"""Float tolerance for matching a bank line to a verifikat (0.5 öre)."""
VOUCHER_LINK_TOLERANCE_DOUBLE = 0.005
"""The same bound as the double the TS compares against (autoReconcileTransactionForLinkedVoucher's filter)."""

VOUCHER_LINK_DATE_WINDOW_DAYS = 7

LINK_WINDOW_CHUNK = 150

type BankLinkRefusalCode = Literal[
  "TRANSACTION_NOT_FOUND",
  "TRANSACTION_OTHER_ACCOUNT",
  "TRANSACTION_IGNORED",
  "TRANSACTION_ALREADY_LINKED",
  "ENTRY_NOT_FOUND",
  "ENTRY_NOT_POSTED",
  "ENTRY_REVERSED",
  "NOT_SETTLED",
  "INVALID_SPLIT",
  "LINK_RACE",
  "WRITE_FAILED",
]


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


def scope_transactions_to_account(
  cash_account_id: str | None, currency: str, include_unassigned: bool = True, *, alias: str = ""
) -> tuple[str, dict[str, Any]]:
  """scopeTransactionsToAccount as an SQL condition and its parameters:

    include_unassigned=True:   currency = cur AND (cash_account_id = X OR cash_account_id IS NULL)
    include_unassigned=False:  currency = cur AND cash_account_id = X
    no cash_account_id:        currency = cur                       (legacy currency-only path)

  Only the company's primary cash account claims the NULL (unassigned) rows; every other account scopes strictly to
  its own id. The shapes are asserted as the TS asserted them before interpolating into a PostgREST filter."""
  if not isinstance(currency, str) or not _CURRENCY_RE.match(currency):
    raise ValueError(f"scopeTransactionsToAccount: invalid currency {currency!r}")
  col = f"{alias}." if alias else ""
  params: dict[str, Any] = {"scope_currency": currency}
  if cash_account_id:
    if not _CASH_ACCOUNT_ID_RE.match(cash_account_id):
      raise ValueError("scopeTransactionsToAccount: invalid cashAccountId (expected UUID)")
    params["scope_cash_account_id"] = cash_account_id
    if include_unassigned:
      return f"({col}currency = :scope_currency AND ({col}cash_account_id = CAST(:scope_cash_account_id AS uuid) OR {col}cash_account_id IS NULL))", params
    return f"({col}currency = :scope_currency AND {col}cash_account_id = CAST(:scope_cash_account_id AS uuid))", params
  return f"({col}currency = :scope_currency)", params


def _warn_if_unscoped_across_cash_accounts(
  operation: str, tx_rows: Sequence[Mapping[str, Any]], *, cash_account_id: str | None, company_id: Any, account_number: str, currency: str
) -> None:
  """The #1290 diagnostic: a run without a cash account whose rows span several cash accounts."""
  if cash_account_id:
    return
  distinct = {r.get("cash_account_id") for r in tx_rows if r.get("cash_account_id")}
  if len(distinct) <= 1:
    return
  log.warn(
    f"{operation} ran unscoped across several cash accounts",
    {
      "companyId": str(company_id),
      "operation": operation,
      "entityType": "cash_account",
      "details": {"accountNumber": account_number, "currency": currency, "distinctCashAccounts": len(distinct)},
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


def _has_ocr_reference_match(tx_reference: str, line: Mapping[str, Any]) -> bool:
  """A reference token (>= 4 characters) that appears in the line or entry description. Never description-only."""
  if not tx_reference or _js_length(tx_reference) < 4:
    return False
  line_desc = (line.get("line_description") or "").lower()
  entry_desc = (line.get("entry_description") or "").lower()
  return tx_reference in line_desc or tx_reference in entry_desc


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
    date_within_range = _is_date_within_range(tx_date, line.get("entry_date"), 3)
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


# ── Candidate reads ─────────────────────────────────────────────────────────────────────────────────────────────────


def _line_sort_key(line: Mapping[str, Any]) -> tuple[str, int, str]:
  return (str(line.get("entry_date") or ""), int(line.get("voucher_number") or 0), str(line.get("line_id") or ""))


async def fetch_unlinked_gl_lines(
  session: AsyncSession, company_id: Any, account_number: str = "1930", date_from: str | None = None, date_to: str | None = None
) -> list[Row]:
  """fetchUnlinkedGLLines: the get_unlinked_gl_lines RPC's rows (entry_date, voucher_number, line_id order); a failed
  read answers []."""

  async def run() -> list[Row]:
    found = await get_unlinked_gl_lines(
      session,
      company_id,
      account_number,
      date.fromisoformat(date_from) if date_from else None,
      date.fromisoformat(date_to) if date_to else None,
    )
    return sorted(
      (db.plain_row({k: getattr(line, k) for k in line.__dataclass_fields__}) for line in found),
      key=_line_sort_key,
    )

  try:
    return await db.guarded(session, run, [])
  except ValueError:
    return []


async def fetch_gl_lines_for_matching(
  session: AsyncSession,
  company_id: Any,
  account_number: str = "1930",
  date_from: str | None = None,
  date_to: str | None = None,
  include_matched: bool = False,
) -> list[Row]:
  """fetchGLLinesForMatching: get_account_gl_lines_for_matching's rows, linked_transaction_count as a number; a failed
  read answers []."""

  async def run() -> list[Row]:
    return [
      db.plain_row(r) for r in await get_account_gl_lines_for_matching(session, company_id, account_number, date_from, date_to, include_matched=include_matched)
    ]

  try:
    found = await db.guarded(session, run, [])
  except ValueError:
    return []
  for line in found:
    try:
      line["linked_transaction_count"] = int(line.get("linked_transaction_count") or 0)
    except (TypeError, ValueError):
      line["linked_transaction_count"] = 0
  return found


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

_STATUS_COLUMNS = "id, date, amount, journal_entry_id, reconciliation_method, is_ignored, cash_account_id"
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
  columns: Literal["status", "items"],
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

    select = ITEMS_COLUMNS if columns == "items" else _STATUS_COLUMNS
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
      return await db.rows(session, f"SELECT {select} FROM transactions WHERE {' AND '.join(where)} ORDER BY id", params)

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
  confidence_threshold: float | None = None,
  persist_suggestions: bool = False,
) -> ReconciliationRunResult:
  """runReconciliation: match the unmatched, non-ignored transactions on the account against its unlinked lines and,
  unless dry_run, apply the matches (only the `apply_only` pairs `{transactionId, journalEntryId}` the fresh run still
  proposes, and only those at or above `confidence_threshold`, clamped to 0..1). With `persist_suggestions` the
  below-floor band is written onto the rows as suggestions."""
  gl_lines = await fetch_unlinked_gl_lines(session, company_id, account_number, date_from, date_to)

  scope_sql, scope_params = scope_transactions_to_account(cash_account_id, currency, include_unassigned)
  where = ["company_id = CAST(:c AS uuid)", "journal_entry_id IS NULL", "is_ignored = false", scope_sql]
  params: dict[str, Any] = {"c": str(company_id), **scope_params}
  if date_from:
    where.append("date >= CAST(:df AS date)")
    params["df"] = date.fromisoformat(date_from)
  if date_to:
    where.append("date <= CAST(:dt AS date)")
    params["dt"] = date.fromisoformat(date_to)
  txs = await db.rows(session, f"SELECT * FROM transactions WHERE {' AND '.join(where)} ORDER BY id", params)

  _warn_if_unscoped_across_cash_accounts(
    "runReconciliation", txs, cash_account_id=cash_account_id, company_id=company_id, account_number=account_number, currency=currency
  )

  if not txs or not gl_lines:
    return ReconciliationRunResult(candidates=len(txs))

  matches = _greedy_match(txs, gl_lines, currency)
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

  applied = 0
  errors = 0
  for match in to_apply:
    # .is('journal_entry_id', null): the optimistic-lock guard against a concurrent link.
    updated, error = await db.attempt(
      session,
      lambda match=match: db.rows(
        session,
        """
        UPDATE transactions SET journal_entry_id = CAST(:je AS uuid), reconciliation_method = :method, is_business = true
         WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND journal_entry_id IS NULL
        RETURNING id
        """,
        {"je": match.gl_line["journal_entry_id"], "method": match.method, "id": match.transaction["id"], "c": str(company_id)},
      ),
    )
    if error or not updated:
      errors += 1
      continue
    applied += 1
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

  return ReconciliationRunResult(matches=matches, applied=applied, errors=errors, skipped_below_threshold=len(below), suggested=suggested, candidates=len(txs))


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
  account's own currency (see ReconciliationStatus in the TS for each field)."""
  scope_sql, scope_params = scope_transactions_to_account(cash_account_id, currency, include_unassigned)
  where = ["company_id = CAST(:c AS uuid)", scope_sql]
  params: dict[str, Any] = {"c": str(company_id), **scope_params}
  if date_from:
    where.append("date >= CAST(:df AS date)")
    params["df"] = date.fromisoformat(date_from)
  if date_to:
    where.append("date <= CAST(:dt AS date)")
    params["dt"] = date.fromisoformat(date_to)
  txs = await db.rows(session, f"SELECT {_STATUS_COLUMNS} FROM transactions WHERE {' AND '.join(where)} ORDER BY id", params)

  _warn_if_unscoped_across_cash_accounts(
    "getReconciliationStatus", txs, cash_account_id=cash_account_id, company_id=company_id, account_number=bank_account, currency=currency
  )

  junction_links: dict[str, list[str]] = {}
  try:
    async with session.begin_nested():
      junction_links = await fetch_junction_link_map(session, company_id, [t["id"] for t in txs if isinstance(t.get("id"), str)])
  except Exception as err:
    log.warn("junction link read failed", {"companyId": str(company_id), "error": str(err)})

  # posted + reversed lines on the account: the trial balance's inclusion rule.
  line_where = ["je.company_id = CAST(:c AS uuid)", "je.status IN ('posted', 'reversed')", "l.account_number = :acct"]
  line_params: dict[str, Any] = {"c": str(company_id), "acct": bank_account}
  if date_from:
    line_where.append("je.entry_date >= CAST(:df AS date)")
    line_params["df"] = date.fromisoformat(date_from)
  if date_to:
    line_where.append("je.entry_date <= CAST(:dt AS date)")
    line_params["dt"] = date.fromisoformat(date_to)
  fetched = await db.rows(
    session,
    f"""
    SELECT l.debit_amount, l.credit_amount, l.currency, l.amount_in_currency,
           je.id AS entry_id, je.entry_date, je.status, je.source_type
      FROM journal_entry_lines l JOIN journal_entries je ON je.id = l.journal_entry_id
     WHERE {" AND ".join(line_where)}
     ORDER BY l.id
    """,
    line_params,
  )

  effective_from, counted_lines = floor_status_lines(fetched, date_from)

  unlinked_lines = await fetch_gl_lines_for_matching(session, company_id, bank_account, effective_from or None, date_to)

  known_entry_dates: dict[str, str] = {}
  for line in fetched:
    if line.get("entry_id") and isinstance(line.get("entry_date"), str):
      known_entry_dates[line["entry_id"]] = line["entry_date"]
  counted_tx, junction_links = await align_linked_transactions_to_window(
    session,
    company_id=company_id,
    bank_account=bank_account,
    rows=txs,
    junction_links=junction_links,
    from_=effective_from,
    to=date_to or None,
    read_from=date_from or None,
    read_to=date_to or None,
    known_entry_dates=known_entry_dates,
    columns="status",
    cash_account_id=cash_account_id,
    currency=currency,
    include_unassigned=include_unassigned,
  )

  return reconciliation_status_figures(counted_tx, junction_links, counted_lines, unlinked_lines, currency)


def _is_live_ib(line: Mapping[str, Any]) -> bool:
  return line.get("source_type") == "opening_balance" and line.get("status") == "posted"


def floor_status_lines(fetched: Sequence[Row], date_from: str | None) -> tuple[str | None, list[Row]]:
  """getReconciliationStatus' opening-balance floor (issue #751): the later of date_from and the latest POSTED
  opening_balance date on the account, and the fetched lines on or after it (undated lines pass). `fetched` are the
  status read's line rows (entry_id, entry_date, status, source_type flattened onto each line)."""
  ib_dates = [line["entry_date"] for line in fetched if _is_live_ib(line) and isinstance(line.get("entry_date"), str) and line["entry_date"]]
  ib_floor = max(ib_dates) if ib_dates else None
  if date_from and ib_floor:
    effective_from: str | None = date_from if date_from > ib_floor else ib_floor
  else:
    effective_from = date_from or ib_floor or None

  def on_or_after_floor(d: Any) -> bool:
    return True if not effective_from or not isinstance(d, str) else d >= effective_from

  return effective_from, [line for line in fetched if on_or_after_floor(line.get("entry_date"))]


def _tx_amount_double(t: Mapping[str, Any]) -> float:
  """`Number(tx.amount) || 0`: the double the TS summed (NaN and -0 become 0)."""
  x = to_double(db.num(t.get("amount")))
  return x if x and not math.isnan(x) else 0.0


def reconciliation_status_figures(
  counted_tx: Sequence[Row],
  junction_links: Mapping[str, Sequence[str]],
  counted_lines: Sequence[Row],
  unlinked_lines: Sequence[Row],
  currency: str,
) -> dict[str, Any]:
  """The ReconciliationStatus figures from what getReconciliationStatus read: the windowed transactions (id order),
  the junction map, the floored ledger lines on the account (line id order) and the unmatched-voucher RPC rows
  (entry_date, voucher_number, line id order).

  Summed as the TS sums them: `reduce((sum, x) => sum + Number(x), 0)` in doubles, left to right in those orders, then
  Math.round(x * 100) / 100 (js_round2) or roundOre on the double; only the results become Decimals (from_double).
  transactions.amount and the line amounts are unbounded numeric, so an exact Decimal sum of sub-öre values can round
  to another öre than the doubles do (-34.049 + 58.844 - 44.369 + 59.069 is 39.50 in Node, where the exact 39.495
  gives 39.49 through js_round2). Pinned by tests/parity/reconciliation/reconciliation_status.expected.json.gz."""
  reconcilable = [t for t in counted_tx if t.get("is_ignored") is not True]
  ignored = [t for t in counted_tx if t.get("is_ignored") is True]
  bank_total = 0.0
  for t in reconcilable:
    bank_total += _tx_amount_double(t)
  ignored_total = 0.0
  for t in ignored:
    ignored_total += _tx_amount_double(t)

  def line_amount(line: Row) -> float:
    amount = ledger_line_amount_in(line, currency)
    return 0.0 if amount is None else to_double(amount)

  unconvertible = [line for line in counted_lines if ledger_line_amount_in(line, currency) is None]
  gl_balance = 0.0
  for line in counted_lines:
    gl_balance += line_amount(line)
  gl_opening = 0.0
  for line in counted_lines:
    if _is_live_ib(line):
      gl_opening += line_amount(line)
  gl_correction = 0.0
  for line in counted_lines:
    if line.get("source_type") in ("storno", "correction"):
      gl_correction += line_amount(line)
  gl_period = gl_balance - gl_opening

  def is_linked(t: Row) -> bool:
    return t.get("journal_entry_id") is not None or (isinstance(t.get("id"), str) and t["id"] in junction_links)

  matched_count = sum(1 for t in reconcilable if is_linked(t))
  inflow = 0.0
  for t in reconcilable:
    inflow += max(_tx_amount_double(t), 0.0)
  outflow = 0.0
  for t in reconcilable:
    outflow += min(_tx_amount_double(t), 0.0)
  unmatched_tx = [t for t in reconcilable if not is_linked(t)]
  unmatched_total = 0.0
  for t in unmatched_tx:
    unmatched_total += _tx_amount_double(t)

  difference = to_double(js_round2(bank_total - gl_period))

  amounts = [ledger_line_amount_in(line, currency) for line in unlinked_lines]
  unmatched_gl_total: float | None = None
  if not any(a is None for a in amounts):
    gl_sum = 0.0
    for a in amounts:
      gl_sum += 0.0 if a is None else to_double(a)
    unmatched_gl_total = round_ore_double(gl_sum)
  unexplained: float | None = None if unmatched_gl_total is None else round_ore_double(difference - round_ore_double(unmatched_total) + unmatched_gl_total)
  not_reconcilable_reason = "gl_lines_missing_currency_amount" if unconvertible else None

  return {
    "currency": currency,
    "bank_transaction_total": js_round2(bank_total),
    "bank_transaction_inflow": round_ore(inflow),
    "bank_transaction_outflow": round_ore(outflow),
    "bank_transaction_count": len(reconcilable),
    "ignored_transaction_total": round_ore(ignored_total),
    "ignored_transaction_count": len(ignored),
    "gl_1930_balance": js_round2(gl_balance),
    "gl_1930_period_movement": js_round2(gl_period),
    "gl_1930_opening_balance": js_round2(gl_opening),
    "gl_1930_correction_adjustment": js_round2(gl_correction),
    "difference": from_double(difference),
    "is_reconciled": not_reconcilable_reason is None and abs(difference) < 0.01 and len(unmatched_tx) == 0,
    "matched_count": matched_count,
    "unmatched_transaction_count": len(unmatched_tx),
    "unmatched_transaction_total": round_ore(unmatched_total),
    "unmatched_gl_line_count": len(unlinked_lines),
    "unmatched_gl_line_total": None if unmatched_gl_total is None else from_double(unmatched_gl_total),
    "unexplained_difference": None if unexplained is None else from_double(unexplained),
    "unconvertible_gl_line_count": len(unconvertible),
    "not_reconcilable_reason": not_reconcilable_reason,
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


# ── Manual link / unlink ────────────────────────────────────────────────────────────────────────────────────────────


def _refused(code: BankLinkRefusalCode, error: str) -> dict[str, Any]:
  return {"success": False, "error": error, "code": code}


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
  link_basis: str | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """manualLink: link a transaction to an existing posted verifikat with a line on the account (or on a sibling ledger
  of the same physical account, re-pointing the row there, #1643). `{success, error?, code?}`.

  `anchor_underlag`: someone chose the link, so the row's pinned document and the inkorg items matched to it go onto
  the verifikat (crm#1101), best-effort. `link_basis`: why the row is linked
  (transactions.link_basis), a door or `{basis, evidence?}`."""
  tx, junction_rows = await _transaction_with_junction(session, company_id, transaction_id)
  if tx is None:
    return _refused("TRANSACTION_NOT_FOUND", "Transaktionen kunde inte hittas.")
  if transactions_service.has_bank_line_junction_row(junction_rows):
    return _refused("TRANSACTION_ALREADY_LINKED", "Transaktionen är redan kopplad till en verifikation.")
  if tx.get("is_ignored") is True:
    return _refused("TRANSACTION_IGNORED", "Transaktionen är ignorerad. Återställ den innan du kopplar.")
  if isinstance(tx.get("journal_entry_id"), str) and await transactions_service.has_live_journal_entry_link(session, company_id, tx["journal_entry_id"]):
    return _refused("TRANSACTION_ALREADY_LINKED", "Transaktionen är redan kopplad till en verifikation.")

  entry = (
    await db.one(
      session,
      "SELECT id, company_id, status FROM journal_entries WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": journal_entry_id, "c": str(company_id)},
    )
    if is_uuid(journal_entry_id)
    else None
  )
  if entry is None:
    return _refused("ENTRY_NOT_FOUND", "Verifikationen kunde inte hittas.")
  if entry.get("status") == "reversed":
    return _refused("ENTRY_REVERSED", "Verifikationen är makulerad och kan inte kopplas.")
  if entry.get("status") != "posted":
    return _refused("ENTRY_NOT_POSTED", "Verifikationen är inte bokförd ännu.")

  allowed: list[str] = [account_number]
  sibling_info: dict[str, Any] | None = None
  if isinstance(tx.get("cash_account_id"), str):
    ledger = await _ledger_of(session, company_id, tx["cash_account_id"])
    if ledger and ledger != account_number:
      return _refused("TRANSACTION_OTHER_ACCOUNT", f"Transaktionen hör till {ledger}, inte {account_number}")
    sibling_info = await cash_accounts.describe_cash_account_siblings(session, company_id, tx["cash_account_id"])
    if sibling_info and sibling_info.get("siblings"):
      allowed = list(dict.fromkeys([account_number, *(row["ledger_account"] for row in sibling_info["siblings"])]))

  lines = await db.rows(
    session,
    """
    SELECT debit_amount, credit_amount, account_number FROM journal_entry_lines
     WHERE journal_entry_id = CAST(:je AS uuid) AND account_number = ANY(:accts) ORDER BY id
    """,
    {"je": journal_entry_id, "accts": allowed},
  )
  if not lines:
    return _refused("NOT_SETTLED", f"Verifikationen saknar rad på {' eller '.join(allowed)}")

  repoint_cash_account_id: str | None = None
  if not any(line["account_number"] == account_number for line in lines):
    sibling_ledgers = list(dict.fromkeys(line["account_number"] for line in lines))
    siblings = (sibling_info or {}).get("siblings") or []
    candidates = [next((row for row in siblings if row["ledger_account"] == ledger), None) for ledger in sibling_ledgers]
    candidates = [row for row in candidates if row is not None and sibling_info is not None and cash_accounts.should_repoint_to_sibling(sibling_info, row)]
    destination = next((row for row in candidates if row.get("live")), None) or (candidates[0] if candidates else None)
    if destination:
      repoint_cash_account_id = destination["id"]
    else:
      log.warn(
        "manualLink: refused a link to a voucher booked only on a dead sibling ledger",
        {"companyId": str(company_id), "transactionId": transaction_id, "accountNumber": account_number, "siblingLedgers": sibling_ledgers},
      )
      return _refused(
        "NOT_SETTLED",
        f"Verifikationen är bokförd på {' och '.join(sibling_ledgers)}, som inte är transaktionens konto ({account_number}). "  # noqa: ISC002
        "Rätta verifikationen eller flytta transaktionen först.",
      )

  previous = tx["journal_entry_id"] if isinstance(tx.get("journal_entry_id"), str) else None
  sets = "journal_entry_id = CAST(:je AS uuid), reconciliation_method = 'manual', is_business = true"
  params: dict[str, Any] = {"je": journal_entry_id, "id": transaction_id, "c": str(company_id)}
  if repoint_cash_account_id:
    sets += ", cash_account_id = CAST(:ca AS uuid)"
    params["ca"] = repoint_cash_account_id
  if link_basis:
    basis = bookkeeping.link_basis_columns(link_basis if isinstance(link_basis, str) else link_basis["basis"])
    sets += ", link_basis = :basis, link_evidence = CAST(:evidence AS jsonb)"
    params["basis"] = basis["link_basis"]
    params["evidence"] = None if basis["link_evidence"] is None else json.dumps(basis["link_evidence"])
  lock = "journal_entry_id IS NULL" if previous is None else "journal_entry_id = CAST(:prev AS uuid)"
  if previous is not None:
    params["prev"] = previous
  updated, error = await db.attempt(
    session,
    lambda: db.rows(session, f"UPDATE transactions SET {sets} WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND {lock} RETURNING id", params),
  )
  if error:
    return _refused("WRITE_FAILED", "Kunde inte koppla transaktionen. Försök igen.")
  if not updated:
    return _refused("LINK_RACE", "Transaktionen är redan kopplad till en verifikation.")

  if anchor_underlag:
    await inbox_underlag.propagate_underlag_for_booked_transaction(session, company_id, transaction_id, journal_entry_id)
  await _emit_reconciled(session, tx, journal_entry_id, "manual", user_id, company_id)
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
  'bank_line' transaction_voucher_links row per verifikat with its signed slice (an omitted amount is the voucher's
  net line on the account). All or nothing. `{success, error?, code?, allocations?}`."""
  journal_entry_ids = [str(a["journal_entry_id"]) for a in allocations]
  if len(set(journal_entry_ids)) != len(journal_entry_ids):
    return _refused("INVALID_SPLIT", "Samma verifikat förekommer flera gånger i fördelningen.")
  if len(journal_entry_ids) < 2:
    return _refused("INVALID_SPLIT", "En delning kräver minst två verifikat.")
  if len(journal_entry_ids) > 50:
    return _refused("INVALID_SPLIT", "En delning kan omfatta högst 50 verifikat.")

  tx, junction_rows = await _transaction_with_junction(session, company_id, transaction_id)
  if tx is None:
    return _refused("TRANSACTION_NOT_FOUND", "Transaktionen kunde inte hittas.")
  if tx.get("is_ignored") is True:
    return _refused("TRANSACTION_IGNORED", "Transaktionen är ignorerad. Återställ den innan du kopplar.")
  if junction_rows:
    return _refused("TRANSACTION_ALREADY_LINKED", "Transaktionen är redan kopplad till en verifikation.")
  if isinstance(tx.get("journal_entry_id"), str) and await transactions_service.has_live_journal_entry_link(session, company_id, tx["journal_entry_id"]):
    return _refused("TRANSACTION_ALREADY_LINKED", "Transaktionen är redan kopplad till en verifikation.")
  paid = await db.one(
    session,
    """
    SELECT (EXISTS (SELECT 1 FROM invoice_payments WHERE transaction_id = CAST(:id AS uuid))
         OR EXISTS (SELECT 1 FROM supplier_invoice_payments WHERE transaction_id = CAST(:id AS uuid))) AS paid
    """,
    {"id": transaction_id},
  )
  if paid and paid["paid"]:
    return _refused("TRANSACTION_ALREADY_LINKED", "Transaktionen är redan matchad mot en faktura.")

  if isinstance(tx.get("cash_account_id"), str):
    ledger = await _ledger_of(session, company_id, tx["cash_account_id"])
    if ledger and ledger != account_number:
      return _refused("TRANSACTION_OTHER_ACCOUNT", f"Transaktionen hör till {ledger}, inte {account_number}")

  valid_ids = [i for i in journal_entry_ids if is_uuid(i)]
  entries = await db.rows(
    session,
    "SELECT id, status, voucher_series, voucher_number FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))",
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
  outcome = resolve_voucher_allocations(allocations, entry_by_id, lines, tx.get("amount"), currency, account_number)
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
    return _refused("LINK_RACE", "Transaktionen är redan kopplad till en verifikation.")

  _, insert_error = await db.attempt(
    session,
    lambda: db.execute(
      session,
      """
      INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
      SELECT CAST(:u AS uuid), CAST(:c AS uuid), CAST(:id AS uuid), x.je, x.amount, 'bank_line'
        FROM unnest(CAST(:jes AS uuid[]), CAST(:amounts AS numeric[])) AS x(je, amount)
      """,
      {
        "u": str(user_id),
        "c": str(company_id),
        "id": transaction_id,
        "jes": [a["journal_entry_id"] for a in resolved],
        "amounts": [a["amount"] for a in resolved],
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
    return _refused("WRITE_FAILED", "Kunde inte koppla transaktionen. Försök igen.")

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


def resolve_voucher_allocations(
  allocations: Sequence[Mapping[str, Any]],
  entry_by_id: Mapping[str, Mapping[str, Any]],
  lines: Sequence[Mapping[str, Any]],
  tx_amount_raw: Any,
  currency: str,
  account_number: str,
) -> dict[str, Any]:
  """linkTransactionToVouchers from the entry checks to the slice-sum check, over what it read: each verifikat posted,
  its net movement on the account in the transaction's currency, each slice (the given amount, else the net) on the
  same side and within it, and the slices summing to the row. `{success: True, allocations}` or the refusal.

  In doubles, as the TS computes: the net is `roundOre((prev ?? 0) + amount)` per line on the double the line answers
  (ledger_line_amount_in), so a voucher with several sub-öre lines nets as Node does (637.88 and -612.845 net 25.03
  there; the exact 25.035 would round to 25.04). The checks and the slice sum compare doubles; the slices persisted
  as allocated_amount are from_double of the TS's numbers. `lines` in line id order (the TS read has no .order();
  see DECISIONS)."""

  def label_of(eid: str) -> str:
    e = entry_by_id.get(eid)
    return f"{e.get('voucher_series') or 'A'}-{e['voucher_number']}" if e and e.get("voucher_number") is not None else eid[:8]

  for item in allocations:
    eid = str(item["journal_entry_id"])
    found = entry_by_id.get(eid)
    if not found:
      return _refused("ENTRY_NOT_FOUND", f"Verifikationen {eid} kunde inte hittas.")
    if found.get("status") == "reversed":
      return _refused("ENTRY_REVERSED", f"Verifikat {label_of(eid)} är makulerat och kan inte kopplas.")
    if found.get("status") != "posted":
      return _refused("ENTRY_NOT_POSTED", f"Verifikat {label_of(eid)} är inte bokförd ännu.")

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
    label = label_of(eid)
    if eid not in net_by_entry:
      return _refused("NOT_SETTLED", f"Verifikat {label} saknar rad på {account_number}")
    net = net_by_entry[eid]
    if net is None:
      return _refused("NOT_SETTLED", f"Verifikat {label} saknar belopp i {currency} på {account_number}")
    raw = item.get("amount")
    slice_ = round_ore_double(to_double(db.num(raw)) if raw is not None else net)
    if abs(slice_) < VOUCHER_LINK_TOLERANCE_DOUBLE:
      return _refused("NOT_SETTLED", f"Beloppet för verifikat {label} får inte vara 0.")
    if _js_sign(slice_) != _js_sign(net):
      return _refused("NOT_SETTLED", f"Beloppet för verifikat {label} har fel riktning: verifikatet bokför {js_number(net)} på {account_number}.")
    if abs(slice_) > abs(net) + VOUCHER_LINK_TOLERANCE_DOUBLE:
      return _refused(
        "NOT_SETTLED",
        f"Beloppet för verifikat {label} ({js_number(slice_)}) är större än verifikatets rad på {account_number} ({js_number(net)}).",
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


def _js_num(value: Decimal) -> str:
  """A number in a template literal: JS's shortest form (100, -12.5)."""
  return js_number(float(value))


def is_unlinkable_bank_link(row: Mapping[str, Any]) -> bool:
  """isUnlinkableBankLink: whether koppla-bort may undo a bank row's link. A link records how the row was paired with a
  verifikat that already existed (reconciliation_method: the matcher's auto_* or 'manual'); a row without one was booked
  from itself, so its verifikat is its booking, undone by storno and never by unlinking."""
  return bool(row.get("reconciliation_method"))


async def unlink_reconciliation(session: AsyncSession, company_id: Any, transaction_id: str, user_id: Any) -> dict[str, Any]:
  """unlinkReconciliation: clear the pointer and every junction anchor of a reconciliation-linked row (a 1:N split
  row has no pointer). Refused for a categorization-created entry. `{success, error?, previousJournalEntryIds?}`."""
  tx = (
    await db.one(
      session,
      "SELECT id, journal_entry_id, reconciliation_method FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": transaction_id, "c": str(company_id)},
    )
    if is_uuid(transaction_id)
    else None
  )
  if tx is None:
    return {"success": False, "error": "Transaction not found"}

  previous: list[str] = [tx["journal_entry_id"]] if tx.get("journal_entry_id") else []
  if not tx.get("journal_entry_id"):
    junction = await db.rows(
      session,
      "SELECT journal_entry_id FROM transaction_voucher_links WHERE company_id = CAST(:c AS uuid) AND transaction_id = CAST(:id AS uuid)",
      {"c": str(company_id), "id": transaction_id},
    )
    previous.extend(row["journal_entry_id"] for row in junction)
    if not previous:
      return {"success": False, "error": "Transaction is not linked to any journal entry"}

  if not is_unlinkable_bank_link(tx):
    return {"success": False, "error": "Cannot unlink a categorization-created entry. Use storno to reverse it instead."}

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
  if error:
    return {"success": False, "error": "Failed to unlink transaction"}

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
  window), through manual_link. `{linkedTransactionId}` or None; conservative by contract."""
  window = date_window_days if date_window_days is not None else VOUCHER_LINK_DATE_WINDOW_DAYS
  already = await db.one(
    session,
    "SELECT id FROM transactions WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = CAST(:je AS uuid) LIMIT 1",
    {"c": str(company_id), "je": journal_entry_id},
  )
  if already:
    return None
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

  scope_sql, scope_params = scope_transactions_to_account(cash_account["id"], cash_account["currency"], cash_account["is_primary"])
  candidates = await db.rows(
    session,
    f"""
    SELECT id, amount FROM transactions
     WHERE company_id = CAST(:c AS uuid) AND journal_entry_id IS NULL AND is_ignored = false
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
  result = await manual_link(session, company_id, transaction_id, journal_entry_id, user_id, account_number)
  if not result["success"]:
    return None

  tag: dict[str, Any] = {"potential_invoice_id": None, "potential_rot_rut_payout_request_id": None}
  if invoice_id:
    tag["invoice_id"] = invoice_id
  if supplier_invoice_id:
    tag["supplier_invoice_id"] = supplier_invoice_id
    tag["potential_supplier_invoice_id"] = None
  if len(tag) > 2:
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
