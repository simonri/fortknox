"""The Stripe balance-transaction feed: the connected Stripe balance treated as a bank feed (port of
src/extensions/general/stripe/lib/transaction-sync.ts; the rows themselves are api.stripe_payments.balance_rows).

The Stripe balance is a cash account on ledger 1686 (Fordringar för kontokort), and the account's balance transactions land in the
transactions inbox like bank rows: deduped on external_id, bound to the cash account so booking settles against 1686, and booked by the
user through the normal flows. Nothing here auto-books.

Cursor: stripe_connections.last_balance_txn_synced_at, re-polled with a 24h overlap, which a run reads first as one window. From the
cursor on it reads in bounded windows (created in [gte, lt)), oldest first: it lists a window to its end, ingests it and moves the
cursor to the window's end before the next one, so a run that stops loses at most the window it was in and the next run goes on from
the cursor. A window read in part is never ingested: Stripe lists newest first, so the part holds the window's newest transactions, and
moving the cursor past it would skip the older ones for good. Rereading is safe because balance transactions are immutable and carry
stable txn_... ids. The OAuth callback seeds the cursor with the connection moment; older history is an explicit choice (the backfill
moves the cursor back to the start of a Swedish day). Every window is floored at the day after the company lock date: rows behind the
lock can never be booked and would only be permanent inbox noise.

Feed start (crm#1344): neither the connection moment nor a backfill day may cut through the Stripe balance. Money Stripe paid out before
the start is in the bank and already booked from there; money still on the balance is not, and the next payout carries it out against
1686. So the run from a start reads that balance into the feed (plan_fetch) unless 1686 already holds a balance in the ledger, in which
case the books carry it and the feed starts at Swedish midnight of the start day.

Times are epoch numbers as the TS's: milliseconds for our own clock and cursors, whole seconds for Stripe's `created`. Every PostgREST
write was its own transaction, so the run commits after each ingested chunk and each cursor move: an interrupted run keeps what it
processed. The platform client is synchronous, so its calls run in a thread."""

import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import anyio
import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import db_message
from api.auth.dates import js_date_parse
from api.billing import service as billing
from api.bookkeeping import ledger_balance
from api.cash_accounts import service as cash_accounts_service
from api.common.concurrency import map_with_concurrency
from api.common.dates import add_days_iso, stockholm_wall_time_to_utc
from api.common.js_error import error_message
from api.common.observability.redact import iso_string
from api.common.utils import chunk as chunked
from api.logging import Logger
from api.money import js_math_round
from api.sie import account_sync
from api.stripe_payments.balance_rows import (
  STRIPE_LEDGER_CURRENCY,
  is_ledger_currency,
  map_balance_transaction,
  payment_intent_id_of,
  stripe_fee_external_id,
  swedish_day,
  withheld_tax_of,
)
from api.stripe_payments.connect import connected_account_options, dig, is_revoked_connection_error
from api.stripe_payments.repository import StripeRepository
from api.stripe_payments.revoked import mark_connection_revoked_upstream
from api.transactions import ingest
from api.transactions.external_id import amount_to_ore
from api.transactions.feed_sync import CursorWindowConnection, connection_start_ms, is_before_first_advance, resolve_window_start_ms
from api.webshop_orders.order_cron import TIME_BUDGET_MS

_default_log: Logger = structlog.get_logger("stripe/transaction-sync")

STRIPE_LEDGER_ACCOUNT = "1686"
"""BAS ledger account for the Stripe balance cash account."""
_LEDGER_ACCOUNT_NAME = "Fordringar för kontokort och kuponger"
"""BAS 2026 name for 1686; used when creating the chart account."""

_DAY_SECONDS = 86_400
_HOUR_MS = 3_600_000
_CURSOR_OVERLAP_MS = _DAY_SECONDS * 1000
"""Cursor re-poll overlap; external_id dedup makes duplicates no-ops."""
_INGEST_CHUNK_SIZE = 200
"""Balance transactions per ingest chunk (each maps to at most 3 rows)."""
_MAX_TXNS_PER_RUN = 10_000
"""Balance transactions a run reads from where its cursor stood before it stops: it starts no window that could take it past this, and
the next run goes on from the cursor. A bound on one run's work, never on what the feed imports. Not counted: the re-read before the
cursor (FetchPlan.whole_until). One window can still take a run past it: a single second, which cannot be split and is read whole (up to
_WHOLE_WINDOW_PAGE_CAP) once the windows before it are in."""
_LIST_PAGE_SIZE = 100
"""Balance transactions per list call: Stripe's largest page."""
_WINDOW_PAGE_CAP = 10
"""Pages one window may take. A window with more is dropped, and since Stripe lists newest first, the part it listed tells where the next
one ends. A cut at the deadline loses ten pages at most."""
_MAX_TXNS_PER_WINDOW = _WINDOW_PAGE_CAP * _LIST_PAGE_SIZE
_WHOLE_WINDOW_PAGE_CAP = _MAX_TXNS_PER_RUN // _LIST_PAGE_SIZE
"""Pages a window that cannot be split may take: a first run's window before its feed start, or a single second. One that holds more gets
through no run."""
_FIRST_WINDOW_SECONDS = 7 * _DAY_SECONDS
"""Span of a run's first window; a window under half full doubles the next."""
_FAIR_SHARE_MS = 120_000
"""The longest one connection may take of the nightly runner's deadline, which all its connections share, counted from its own start. A
connection that reaches it without moving its cursor does not fit any run: its cursor stays, so it stays first in the cron's
oldest-cursor-first order, and would take every night's run from the connections behind it. That is a failure, not a pause."""
_BEHIND_WARN_MS = 48 * _HOUR_MS
"""After a pause that moved the cursor less than a day: a warning this far behind."""
_BEHIND_ERROR_MS = 7 * _DAY_SECONDS * 1000
"""...and an error, once, on the run that takes it this far behind."""
STRIPE_HISTORY_TOO_LARGE_MESSAGE = "Historiken hos Stripe är för stor för att hämtas automatiskt. Supporten har fått veta det."
"""What the connection says when no run can get through (the cron's runner stores it after its lead sentence). It promises no retry: this
is for us to solve, and the error log is how we hear of it."""
_DEADLINE_ATTEMPT_SECONDS = 25
_DEADLINE_RETRIES = 1
"""Bound on one Stripe call under a deadline: 25 s and one retry, so a page started at the last moment ends within the minute the cron's
budget leaves. The client's defaults (80 s, two retries) allow four minutes for one page. The Python SDK takes the retries per request
but no timeout, so call_stripe bounds the call as a whole."""
_MAX_PAYOUT_DELAY_SECONDS = 31 * _DAY_SECONDS
"""Longest time Stripe holds a charge before it can be paid out (a payout schedule's delay_days stays within 30)."""
_NO_PAYOUT_LOOKBACK_SECONDS = 90 * _DAY_SECONDS
"""How far back a feed start reads when the account had no payout before it: then everything on it is still on the balance. Bounded so a
dormant account cannot ask for an unbounded scan."""
_PAYOUT_PAGE_SIZE = 100
"""Payouts read to find the last one per currency before a feed start."""
_PAYMENT_INTENT_LOOKUP_CONCURRENCY = 8
_MANAGED_PAYMENTS_PROBE_SESSIONS = 10
"""Checkout Sessions the Managed Payments probe reads: the account's newest. One with it switched on is enough, and most accounts answer
no every run, so the page is kept short."""

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(slots=True)
class StripeTransactionSyncSummary:
  fetched: int = 0
  """Balance transactions listed from Stripe."""
  imported: int = 0
  """New inbox rows inserted."""
  duplicates: int = 0
  """Rows skipped by external_id / content dedup."""
  errors: int = 0
  foreign_currency: int = 0
  """Processed balance transactions left out for not being in SEK."""
  deadline_reached: bool = False
  """The run stopped before the end of its range (the caller's time budget, or the per-run bound). The cursor holds what was
  ingested, and the next run goes on from there."""
  revoked: bool = False
  """The connection turned out to be revoked upstream."""

  def to_wire(self) -> dict[str, Any]:
    """The summary as the manual routes answer it: the flags only when they are set."""
    return {
      "fetched": self.fetched,
      "imported": self.imported,
      "duplicates": self.duplicates,
      "errors": self.errors,
      "foreignCurrency": self.foreign_currency,
      **({"deadlineReached": True} if self.deadline_reached else {}),
      **({"revoked": True} if self.revoked else {}),
    }


def _now_ms() -> float:
  return float(math.floor(time.time() * 1000))


def _at(ms: float) -> datetime:
  return _EPOCH + timedelta(milliseconds=ms)


def _iso(ms: float) -> str:
  return iso_string(_at(ms))


def _parse_ms(iso: str | None) -> float:
  """`Date.parse`: NaN for a missing or unreadable value."""
  ms = js_date_parse(iso) if iso else None
  return math.nan if ms is None else ms


def _to_seconds(ms: float) -> int:
  return max(0, math.floor(ms / 1000))


def _past(deadline_ms: float | None) -> bool:
  return deadline_ms is not None and _now_ms() >= deadline_ms


async def call_stripe[T](method: Callable[..., T], *args: Any, account: str, deadline_ms: float | None) -> T:
  """One call of the platform client on the connected account, bounded when the run has a deadline."""
  options: dict[str, Any] = dict(connected_account_options(account))
  if deadline_ms is None:
    return await anyio.to_thread.run_sync(lambda: method(*args, options))
  options["max_network_retries"] = _DEADLINE_RETRIES
  with anyio.fail_after(_DEADLINE_ATTEMPT_SECONDS * (_DEADLINE_RETRIES + 1)):
    return await anyio.to_thread.run_sync(lambda: method(*args, options), abandon_on_cancel=True)


@dataclass(frozen=True, slots=True)
class _Marks:
  """What one chunk's transactions need beside their own data."""

  managed: frozenset[str] = frozenset()
  """Transactions of a sale Stripe made under Managed Payments: every row is marked."""
  whole_fee: frozenset[str] = frozenset()
  """Transactions whose fee row is stored whole, tax inside (map_balance_transaction keep_fee_whole)."""


class _ManagedPayments:
  """Managed Payments for one run: which sales Stripe made as the seller, read per chunk. The PaymentIntent says so
  (`managed_payments.enabled`); the balance transaction does not, and `withheld_tax` alone misses a sale on which Stripe withheld nothing
  (one to a business).

  - The intents are read only for an account that uses Managed Payments: one whose transactions carry withheld tax, or whose newest
    Checkout Sessions have it switched on. That probe is one call per run, made only when a chunk has a sale. A probe that fails for any
    reason but a severed connection counts as no, the feed as it was before Managed Payments.
  - One read of the rows already stored: a sale with no row left to store (the 24h overlap, a re-read) needs no PaymentIntent, and a fee
    row stored whole keeps its tax inside it.
  - Every call is bounded by the run's deadline. When the deadline comes before every intent is read, the answer is None and the chunk is
    not ingested: the cursor stays, and the next run marks the sale instead of storing it unmarked for good. A failed read fails the run
    for the same reason.

  Not one expand of data.source.payment_intent on the listing: Stripe documents a nested expansion through `source` only for one source
  type at a time, and the listing mixes charges, refunds and payouts; an expansion Stripe refused would stop the feed for every company."""

  def __init__(self, stripe: Any, repository: StripeRepository, connection: dict[str, Any], deadline_ms: float | None, log: Logger) -> None:
    self._stripe, self._repository, self._connection = stripe, repository, connection
    self._account: str = connection["stripe_account_id"]
    self._deadline_ms, self._log = deadline_ms, log
    self._uses_it: bool | None = None
    self._intents: dict[str, bool] = {}

  async def _probe(self) -> bool:
    try:
      page = await call_stripe(
        self._stripe.v1.checkout.sessions.list, {"limit": _MANAGED_PAYMENTS_PROBE_SESSIONS}, account=self._account, deadline_ms=self._deadline_ms
      )
    except Exception as err:
      if is_revoked_connection_error(err):
        raise
      self._log.warning("managed payments probe failed; sales are left unmarked", connectionId=self._connection["id"], error=error_message(err))
      return False
    return any(dig(session, "managed_payments", "enabled") is True for session in page.data)

  async def _read_intent(self, intent_id: str, _index: int) -> None:
    if _past(self._deadline_ms):
      return
    intent = await call_stripe(self._stripe.v1.payment_intents.retrieve, intent_id, {}, account=self._account, deadline_ms=self._deadline_ms)
    self._intents[intent_id] = dig(intent, "managed_payments", "enabled") is True

  def _row_ids(self, txn: Any, *, keep_fee_whole: bool) -> list[str]:
    return [row["external_id"] for row in map_balance_transaction(self._account, txn, keep_fee_whole=keep_fee_whole)]

  async def marks_of(self, txns: Sequence[Any]) -> _Marks | None:
    sales = [(txn, intent) for txn in txns if (intent := payment_intent_id_of(txn))]
    taxed = [txn for txn in txns if withheld_tax_of(txn) != 0]
    if taxed:
      self._uses_it = True
    if not sales and not taxed:
      return _Marks()
    if self._uses_it is None:
      self._uses_it = await self._probe()
    if not self._uses_it:
      return _Marks()

    ids = dict.fromkeys(row_id for txn in [*(txn for txn, _ in sales), *taxed] for row_id in self._row_ids(txn, keep_fee_whole=False))
    result = await self._repository.stored_amounts(list(ids))
    # Better no run than a tax counted twice: the next run reads it again.
    if result.error is not None:
      raise RuntimeError(f"stored Stripe rows could not be read: {db_message(result.error)}")
    stored = {row["external_id"]: amount_to_ore(row["amount"]) for row in result.rows}
    whole_fee = frozenset(txn.id for txn in taxed if stored.get(stripe_fee_external_id(self._account, txn.id)) == -txn.fee)
    to_store = [(txn, intent) for txn, intent in sales if any(i not in stored for i in self._row_ids(txn, keep_fee_whole=txn.id in whole_fee))]

    unread = [intent for intent in dict.fromkeys(intent for _, intent in to_store) if intent not in self._intents]
    await map_with_concurrency(unread, _PAYMENT_INTENT_LOOKUP_CONCURRENCY, self._read_intent)
    if any(intent not in self._intents for intent in unread):
      return None
    return _Marks(managed=frozenset(txn.id for txn, intent in to_store if self._intents[intent]), whole_fee=whole_fee)


@dataclass(slots=True)
class _WindowListing:
  """One window's listing, whole only when neither `cut` nor `overflow` is set."""

  kept: list[Any] = field(default_factory=list)
  """The window's transactions the plan keeps, oldest first. After an overflow: its listed, newest part only. After a cut: nothing."""
  listed: int = 0
  """Balance transactions listed, kept or not."""
  oldest: int | None = None
  """The oldest `created` listed (epoch seconds); None when nothing was."""
  cut: bool = False
  """The deadline came before the window's end."""
  overflow: bool = False
  """The window took its page cap and Stripe had more: the rest was not listed."""


async def _list_window(stripe: Any, account: str, gte: int, lt: int, keep: Callable[[Any], bool], deadline_ms: float | None, page_cap: int) -> _WindowListing:
  """List one window, created in [gte, lt), page by page (newest first, as Stripe returns them), checking the caller's deadline before
  each page.

  A cut or an overflow leaves the window's newest part only: the cursor must not pass the older transactions behind that part. A cut
  returns nothing; an overflow stops at the page cap without asking for one more, and returns its listed part, which only a re-read behind
  the cursor may ingest."""
  listing = _WindowListing()
  starting_after: str | None = None
  pages = 0
  while True:
    if pages == page_cap:
      listing.overflow = True
      break
    if _past(deadline_ms):
      listing.kept, listing.cut = [], True
      return listing
    params: dict[str, Any] = {"created": {"gte": gte, "lt": lt}, "limit": _LIST_PAGE_SIZE, "expand": ["data.source"]}
    if starting_after:
      params["starting_after"] = starting_after
    page = await call_stripe(stripe.v1.balance_transactions.list, params, account=account, deadline_ms=deadline_ms)
    pages += 1
    listing.listed += len(page.data)
    for txn in page.data:
      if listing.oldest is None or txn.created < listing.oldest:
        listing.oldest = txn.created
      if keep(txn):
        listing.kept.append(txn)
    if not page.has_more or not page.data:
      break
    starting_after = page.data[-1].id
  # Oldest first: the cursor moves through the window in time order.
  listing.kept.sort(key=lambda txn: txn.created)
  return listing


def _cursor_window_of(connection: dict[str, Any]) -> CursorWindowConnection:
  """The cursor-window view of a connection (api.transactions.feed_sync). Its start is the feed start the feed has read the open balance
  of, when one is recorded (a backfill's day): a cursor past it is a later run, so a backfill paused partway resumes from its cursor
  instead of reading the balance there as a new start."""
  feed_start = connection.get("balance_txn_feed_start")
  return CursorWindowConnection(
    cursor=connection["last_balance_txn_synced_at"],
    connected_at=feed_start if feed_start is not None else connection["connected_at"],
    created_at=connection["created_at"],
  )


def _stockholm_day_start_ms(iso_day: str) -> float:
  """Midnight in Stockholm at the start of a Swedish calendar day (epoch ms)."""
  return (stockholm_wall_time_to_utc(iso_day, "00:00") - _EPOCH) / timedelta(milliseconds=1)


async def _first_bookable_ms(repository: StripeRepository) -> float:
  """Start (epoch ms) of the first Swedish day after the company lock date, or 0 when nothing is locked: rows on or before the lock date
  are unbookable by the enforce_company_lock_date trigger. Swedish midnight, because rows are dated on the Swedish day."""
  lock_through = await repository.bookkeeping_locked_through()
  return _stockholm_day_start_ms(add_days_iso(lock_through, 1)) if lock_through else 0.0


@dataclass(frozen=True, slots=True)
class FetchPlan:
  """What one run lists from Stripe, and which listed transactions it keeps."""

  gte: int
  """created.gte of the run's first window (epoch seconds)."""
  whole_until: int
  """Where the cursor stands (epoch seconds): a later run's cursor, or a first run's feed start. What the run reads before it (the 24h
  overlap, or the open balance at a feed start) is one window, never split and not counted against _MAX_TXNS_PER_RUN: the cursor cannot
  record progress there. An overlap too large for one window is only a re-read: its older part is skipped. An open balance too large for
  one fails the run."""
  keep: Callable[[Any], bool] = lambda _txn: True
  """False for a listed transaction the feed must leave out."""


async def _last_payout_per_currency(stripe: Any, account: str, before_sec: int, deadline_ms: float | None) -> dict[str, int]:
  """The newest payout per currency created before `before_sec`, as its `created` (epoch seconds). A payout takes everything payable when
  it is created off the balance, so funds that became payable after the last one were still on the balance at `before_sec`. Failed and
  cancelled payouts count too: the money they return comes back as its own payout_failure/payout_cancel transaction after them."""
  page = await call_stripe(stripe.v1.payouts.list, {"created": {"lt": before_sec}, "limit": _PAYOUT_PAGE_SIZE}, account=account, deadline_ms=deadline_ms)
  last: dict[str, int] = {}
  for payout in page.data:
    currency = payout.currency.lower()
    last[currency] = max(last.get(currency, 0), payout.created)
  return last


async def plan_fetch(session: AsyncSession, connection: dict[str, Any], stripe: Any, log: Logger, deadline_ms: float | None = None) -> FetchPlan | None:
  """Where a run starts reading, and what it keeps (crm#1344).

  Once the cursor has passed the connection moment, a run reads from its cursor minus the 24h overlap and keeps everything.

  Until then the cursor is a feed start: the connection moment the OAuth callback seeded, or the day a backfill chose. The balance at the
  start has to reach the books exactly once:
  - 1686 already has a balance in the ledger before the start day (kept by hand, imported, or an earlier connection): the books carry it,
    and the feed starts at Swedish midnight of the start day, as the panel promises. A failed ledger read takes this path too: it never
    reads more than the feed did before.
  - 1686 is empty: the run also reads every transaction that was still on the balance at the start, i.e. made payable after the last
    payout before it, and never an earlier payout itself.
  Either way, what the run reads before the feed start is one window. external_id dedup keeps a rerun from the same start idempotent.
  Every window is floored at the day after the company lock date.

  None when `deadline_ms` passed before the payout list: the run stops there."""
  floor_ms = await _first_bookable_ms(StripeRepository(session, connection["company_id"]))
  window = _cursor_window_of(connection)
  cursor_ms = _parse_ms(window.cursor)
  if not is_before_first_advance(window):
    from_ms = resolve_window_start_ms(window, _CURSOR_OVERLAP_MS)
    return FetchPlan(gte=_to_seconds(max(from_ms, floor_ms)), whole_until=_to_seconds(cursor_ms))

  start_sec = math.floor((cursor_ms if math.isfinite(cursor_ms) else connection_start_ms(window)) / 1000)
  start_day = swedish_day(start_sec)
  from_start_day = FetchPlan(gte=_to_seconds(max(_stockholm_day_start_ms(start_day), floor_ms)), whole_until=start_sec)

  balance = await ledger_balance.sum_account_balance(session, connection["company_id"], STRIPE_LEDGER_ACCOUNT, before_date=start_day)
  if balance is None or balance != 0:
    return from_start_day

  if _past(deadline_ms):
    return None
  try:
    last_payout = await _last_payout_per_currency(stripe, connection["stripe_account_id"], start_sec, deadline_ms)
  except Exception as err:
    if is_revoked_connection_error(err):
      raise
    log.warning("payout list failed; the feed starts at the start day", connectionId=connection["id"], error=error_message(err))
    return from_start_day

  def still_on_the_balance(txn: Any) -> bool:
    if txn.created >= start_sec:
      return True
    if txn.type == "payout":
      return False
    swept_at = last_payout.get(txn.currency.lower())
    available_on = dig(txn, "available_on")
    return swept_at is None or (txn.created if available_on is None else available_on) > swept_at

  list_from_sec = min(last_payout.values()) - _MAX_PAYOUT_DELAY_SECONDS if last_payout else start_sec - _NO_PAYOUT_LOOKBACK_SECONDS
  return FetchPlan(gte=_to_seconds(max(list_from_sec * 1000, floor_ms)), whole_until=start_sec, keep=still_on_the_balance)


class _FeedRun:
  """One run over the connection's windows."""

  def __init__(self, session: AsyncSession, connection: dict[str, Any], log: Logger, deadline_ms: float | None, *, fair_share: bool) -> None:
    self.session, self.connection, self.log = session, connection, log
    self.repository = StripeRepository(session, connection["company_id"])
    self.account: str = connection["stripe_account_id"]
    self.stripe = billing.get_stripe()
    self.summary = StripeTransactionSyncSummary()
    self.started_ms = _now_ms()
    view = _cursor_window_of(connection)
    # One-time chart setup (1686) runs until the cursor has moved past the connection moment: a freshly activated connection carries a
    # seeded cursor, so "no cursor" no longer identifies the first run.
    self.first_run = is_before_first_advance(view)
    # Where the cursor stood. What the run reads before it is a re-read: the 24h overlap, or a first run's window before its feed start.
    cursor_ms = _parse_ms(view.cursor)
    self.start_ms = cursor_ms if math.isfinite(cursor_ms) else connection_start_ms(view)
    # The run reads up to its own start, in Stripe's whole seconds: what is created while it runs is the next run's.
    self.until_sec = math.floor(self.started_ms / 1000)
    # Under the nightly runner's shared deadline a connection also has a share of its own. A manual run's deadline is all its own.
    self.deadline_ms = deadline_ms
    self.share_end_ms = self.started_ms + _FAIR_SHARE_MS if deadline_ms is not None and fair_share else None
    self.stop_at_ms = deadline_ms if deadline_ms is None or self.share_end_ms is None else min(deadline_ms, self.share_end_ms)
    self.managed_payments = _ManagedPayments(self.stripe, self.repository, connection, self.stop_at_ms, log)
    self.foreign_by_currency: dict[str, int] = {}
    # Earliest chunk with a row that failed to insert; the cursor never passes it, as in the webshop order syncs.
    self.failure_floor_ms = math.inf
    # Whether the 1686 cash account is ensured this run. A first run moves no cursor before that: the cursor passing the connection moment
    # is what ends the one-time chart setup, which only an imported row needs.
    self.account_ready = False
    # Whether the run got past where its cursor stood, whatever a failed row let the cursor record: a stop after that is a pause, never a
    # failure. Not for a first run before its first row: its cursor cannot move yet, so the next run would do the same again.
    self.progressed = False
    self.feed_start_recorded = False

  def too_large(self, reason: str, **details: Any) -> RuntimeError:
    """No run gets through: an error for us, and the message for the connection."""
    self.log.error(reason, connectionId=self.connection["id"], companyId=self.connection["company_id"], **details)
    return RuntimeError(STRIPE_HISTORY_TOO_LARGE_MESSAGE)

  async def ensure_account(self) -> None:
    """Make sure the Stripe balance cash account exists (ledger 1686, source manual so a later remap follows the normal cash-account
    rules) and, on the first run, that 1686 exists in the chart of accounts: the booking dialog only lists chart accounts."""
    company_id = self.connection["company_id"]
    await cash_accounts_service.ensure_manual_cash_account(self.session, company_id, STRIPE_LEDGER_ACCOUNT, STRIPE_LEDGER_CURRENCY, "Stripe-saldo")
    if not self.first_run:
      return
    mapping = {
      "sourceAccount": STRIPE_LEDGER_ACCOUNT,
      "sourceName": _LEDGER_ACCOUNT_NAME,
      "targetAccount": STRIPE_LEDGER_ACCOUNT,
      "targetName": _LEDGER_ACCOUNT_NAME,
      "confidence": 1,
      "matchType": "exact",
      "isOverride": False,
    }
    result = await account_sync.sync_mapped_accounts(self.session, company_id, self.connection["user_id"], [mapping], update_account_names=False)
    if result["error"]:
      # Rows still import and bind to the cash account; only the chart listing is affected (the account can be added manually), so this is
      # deliberately non-fatal.
      self.log.warning("chart sync for 1686 failed", companyId=company_id, error=result["error"])

  async def record_feed_start(self) -> None:
    """Record the start this first run read the open balance of, once its cursor is past it, so the next run resumes from the cursor
    instead of reading that balance again. Best effort: without it the next run reads it again, which the external_id dedup makes
    harmless."""
    if self.feed_start_recorded:
      return
    self.feed_start_recorded = True
    if _parse_ms(_cursor_window_of(self.connection).connected_at) == self.start_ms:
      return
    result = await self.repository.update_connection(self.connection["id"], balance_txn_feed_start=_at(self.start_ms))
    if result.error is not None:
      self.log.warning(
        "could not record the feed start; the next run reads its open balance again", connectionId=self.connection["id"], error=db_message(result.error)
      )
      return
    self.connection["balance_txn_feed_start"] = _iso(self.start_ms)

  async def advance_to(self, ms: float) -> None:
    """Move the cursor forward to `ms`, held below a failed row. Never back: a first run's window before the connection moment leaves the
    seeded cursor where it is, so a stopped first run reruns as a first run instead of reading as a backfill to that earlier date.
    Progress also clears error_message: a failure the nightly run wrote on the connection is over once a sync gets through."""
    if self.first_run and not self.account_ready:
      return
    if ms > self.start_ms:
      self.progressed = True
    target_ms = min(ms, self.failure_floor_ms)
    current = self.connection["last_balance_txn_synced_at"]
    if current and not target_ms > _parse_ms(current):
      return
    await self.repository.update_connection(self.connection["id"], last_balance_txn_synced_at=_at(target_ms), error_message=None)
    self.connection["last_balance_txn_synced_at"] = _iso(target_ms)
    if self.first_run:
      await self.record_feed_start()
    await self.session.commit()

  async def ingest_chunk(self, chunk: Sequence[Any]) -> bool:
    """Import one chunk's SEK rows; the rest are counted as foreign_currency. False when the deadline came before its Managed Payments
    sales were read: nothing of the chunk is ingested then."""
    bookable: list[Any] = []
    for txn in chunk:
      if is_ledger_currency(txn):
        bookable.append(txn)
      else:
        currency = txn.currency.upper()
        self.foreign_by_currency[currency] = self.foreign_by_currency.get(currency, 0) + 1
        self.summary.foreign_currency += 1
    marks = await self.managed_payments.marks_of(bookable)
    if marks is None:
      return False
    rows = [
      row
      for txn in bookable
      for row in map_balance_transaction(self.account, txn, managed_payments=txn.id in marks.managed, keep_fee_whole=txn.id in marks.whole_fee)
    ]
    if not rows:
      return True
    # Auto-categorization is skipped on purpose: booking Stripe money is a human decision in the inbox, like any bank feed. Invoice
    # matching still runs (suggestions only).
    #
    # stableExternalIds: the ids embed Stripe's balance-transaction id, which names one booking for good. Two refunds of the same amount on
    # the same day share a title; when they land in different ingest calls, the second must not be dropped as a copy of the first.
    result = await ingest.ingest_transactions(
      self.session,
      self.connection["company_id"],
      self.connection["user_id"],
      rows,
      {"settlementAccount": STRIPE_LEDGER_ACCOUNT, "skipAutoCategorization": True, "stableExternalIds": True},
    )
    await self.session.commit()
    self.summary.imported += result["imported"]
    self.summary.duplicates += result["duplicates"]
    self.summary.errors += result["errors"]
    if result["errors"] > 0:
      # A failed insert is counted, not stored. Hold the cursor below this chunk so the next run lists it again and retries the row (the
      # stored ones are external_id duplicates there); moving on would leave a row that fails two runs in a row outside the 24h overlap for
      # good. The cron runner reports the count as an error.
      self.failure_floor_ms = min(self.failure_floor_ms, chunk[0].created * 1000 - 1000)
      first_error = result.get("first_error") or {}
      self.log.warning(
        "balance-transaction rows not imported; cursor held below them",
        connectionId=self.connection["id"],
        errors=result["errors"],
        code=first_error.get("code"),
        reason=first_error.get("message"),
      )
    return True

  async def ingest_window(self, txns: Sequence[Any]) -> bool:
    """Ingest one window's transactions, oldest first; False when the deadline stopped it."""
    if not txns:
      return True
    if not self.account_ready:
      await self.ensure_account()
      self.account_ready = True
    self.summary.fetched += len(txns)
    for chunk in chunked(txns, _INGEST_CHUNK_SIZE):
      if _past(self.stop_at_ms) or not await self.ingest_chunk(chunk):
        return False
      # Persist the cursor after each chunk so a crash or deadline stop resumes from the last fully-processed chunk (the 24h overlap
      # absorbs the rest), capped by the failure floor.
      await self.advance_to(chunk[-1].created * 1000)
    return True

  def report_behind(self) -> None:
    """After a later run's pause that moved the cursor less than a day, a feed synced once a night falls further behind: a warning past
    _BEHIND_WARN_MS, and an error on the run that takes it past _BEHIND_ERROR_MS. Where the cursor stood when the row was last written (its
    previous run, updated_at) tells that run apart, so the error comes once, not every night; that write came up to one run budget after the
    previous run measured its own lag, hence the slack. Not on a first run: a backfill pausing on its way catches up on the later runs."""
    if self.first_run:
      return
    cursor_after_ms = _parse_ms(self.connection["last_balance_txn_synced_at"])
    if not math.isfinite(cursor_after_ms) or cursor_after_ms - self.start_ms >= 24 * _HOUR_MS:
      return
    behind_ms = self.started_ms - cursor_after_ms
    if behind_ms <= _BEHIND_WARN_MS:
      return
    last_written_ms = _parse_ms(self.connection["updated_at"])
    behind_before_ms = last_written_ms - self.start_ms - TIME_BUDGET_MS if math.isfinite(last_written_ms) else 0
    details = {"connectionId": self.connection["id"], "companyId": self.connection["company_id"], "behindHours": int(js_math_round(behind_ms / _HOUR_MS))}
    if behind_ms > _BEHIND_ERROR_MS and behind_before_ms <= _BEHIND_ERROR_MS:
      self.log.error("stripe balance-transaction feed has fallen more than a week behind", **details)
    else:
      self.log.warning("stripe balance-transaction feed is falling behind", **details)

  async def read_windows(self, plan: FetchPlan) -> None:
    connection_id = self.connection["id"]
    # What lies before where the cursor stands is read as one window: a later run's 24h overlap, or a first run's open balance at its feed
    # start.
    whole_until = plan.whole_until
    start = plan.gte
    span = _FIRST_WINDOW_SECONDS
    # After a window too full to list: the oldest second its listed part reached. The windows before it end there, and that second is then
    # read on its own, whole, since it can hold more than a window does.
    barrier: int | None = None
    # Rows of this run's finished windows from where the cursor stood (_MAX_TXNS_PER_RUN).
    fresh = 0
    windows = 0
    stop: Literal["deadline", "bound"] | None = None
    while start < self.until_sec:
      whole = start < whole_until
      second = not whole and barrier == start
      if not whole and not second and fresh + _MAX_TXNS_PER_WINDOW > _MAX_TXNS_PER_RUN:
        stop = "bound"
        break
      if whole:
        end = min(whole_until, self.until_sec)
      elif second:
        end = start + 1
      else:
        end = min(start + span, self.until_sec if barrier is None else barrier, self.until_sec)
      unsplittable = whole or end - start == 1
      page_cap = _WHOLE_WINDOW_PAGE_CAP if unsplittable else _WINDOW_PAGE_CAP
      listing = await _list_window(self.stripe, self.account, start, end, plan.keep, self.stop_at_ms, page_cap)
      if listing.cut:
        stop = "deadline"
        break
      oldest = start if listing.oldest is None else listing.oldest
      if listing.overflow and whole and not self.first_run:
        # A later run's 24h overlap with more than one window holds is only a re-read of what the cursor has passed: its listed, newest part
        # goes in, its older part is skipped, and the run goes on from the cursor.
        self.log.warning(
          "stripe balance-transaction overlap too large to re-read whole; its older part is skipped",
          connectionId=connection_id,
          skippedBefore=_iso(oldest * 1000),
        )
        windows += 1
        if not await self.ingest_window(listing.kept):
          stop = "deadline"
          break
        start = end
        continue
      if listing.overflow and unsplittable:
        raise self.too_large(
          "stripe balance-transaction window that cannot be split holds more than one run reads",
          **{"from": _iso(start * 1000), "to": _iso(end * 1000), "listed": listing.listed},
        )
      if listing.overflow:
        # Stripe lists newest first, so the listed part is the window's newest, from its oldest second on. The next window ends at that
        # second, and is half as long as the listed part took; a shorter guess than needed grows back by doubling.
        barrier = oldest
        span = max(1, (end - oldest) // 2)
        continue
      windows += 1
      if not whole:
        fresh += sum(1 for txn in listing.kept if txn.created * 1000 >= self.start_ms)
      if not await self.ingest_window(listing.kept):
        stop = "deadline"
        break
      # Listed to its end and ingested: the cursor moves to the window's end, even when its last transaction is days older.
      await self.advance_to(end * 1000)
      if second:
        barrier = None
      elif not whole and listing.listed < _MAX_TXNS_PER_WINDOW / 2:
        span *= 2
      start = end

    if stop == "deadline":
      self.stopped_at_the_deadline(start, windows)
    elif stop == "bound":
      self.summary.deadline_reached = True
      self.log.info("balance-transaction run bound reached; the next run goes on from the cursor", connectionId=connection_id, fresh=fresh)
      self.report_behind()
    else:
      # Read through to the run start, also when there was nothing to read: a quiet account leaves the front of the cron's
      # oldest-cursor-first order.
      await self.advance_to(self.until_sec * 1000)

    if self.summary.foreign_currency > 0:
      self.log.warning("non-SEK balance transactions left out of the feed", connectionId=connection_id, currencies=self.foreign_by_currency)
    self.log.info("stripe balance-transaction sync done", connectionId=connection_id, windows=windows, **self.summary.to_wire())

  def stopped_at_the_deadline(self, start: int, windows: int) -> None:
    """The time this connection had ran out. When it also got nowhere, it fits no run, and a pause would hand it the front of every
    night's run. Under the nightly runner that time is its share; when the run's end came first, it started late and the next night gives
    it the whole share. A manual run's deadline is all its own."""
    assert self.deadline_ms is not None
    own_time_over = self.share_end_ms is None or (self.share_end_ms < self.deadline_ms and _past(self.share_end_ms))
    if not self.progressed and own_time_over:
      raise self.too_large(
        "stripe balance-transaction sync does not fit its share of the run",
        **{
          "from": _iso(start * 1000),
          "windows": windows,
          "shareMs": self.deadline_ms - self.started_ms if self.share_end_ms is None else _FAIR_SHARE_MS,
        },
      )
    self.summary.deadline_reached = True
    self.log.info(
      "time budget exhausted; the next run goes on from the cursor",
      **{"connectionId": self.connection["id"], "from": _iso(start * 1000), "progressed": self.progressed},
    )
    if self.progressed:
      self.report_behind()

  async def run(self) -> StripeTransactionSyncSummary:
    try:
      plan = await plan_fetch(self.session, self.connection, self.stripe, self.log, self.stop_at_ms)
      if plan is None:
        self.summary.deadline_reached = True
        self.log.info("time budget exhausted before listing; the next run starts here", connectionId=self.connection["id"])
      else:
        await self.read_windows(plan)
    except Exception as err:
      # Any Stripe call can find the connection severed: it is then marked revoked, and the run ends with what it did.
      if not is_revoked_connection_error(err):
        raise
      await mark_connection_revoked_upstream(self.session, self.connection, self.log)
      self.summary.revoked = True
    return self.summary


async def sync_stripe_balance_transactions(
  session: AsyncSession, connection: dict[str, Any], log: Logger | None = None, deadline_ms: float | None = None, *, fair_share: bool = False
) -> StripeTransactionSyncSummary:
  """One run of the feed over a stripe_connections row. `log` None: the module's own logger.

  `deadline_ms` is the absolute deadline (epoch ms) of the caller's time budget, checked before each Stripe call and each ingest chunk.
  The cursor advances only over what was ingested, so the next run resumes where this one stopped. `fair_share`: the deadline is the
  nightly runner's, shared with the connections behind this one: take at most _FAIR_SHARE_MS of it. Without it, as for "Synka nu" and a
  backfill, the deadline is all this connection's own."""
  if not connection["stripe_account_id"] or connection["status"] != "active":
    return StripeTransactionSyncSummary()
  return await _FeedRun(session, connection, log or _default_log, deadline_ms, fair_share=fair_share).run()
