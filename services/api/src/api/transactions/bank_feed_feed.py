"""Sync one Open Payments connection now (port of src/lib/bank-feed/feed.ts): the shared runner behind the cron, "Synka nu",
the first import after account selection and agents. Failures come back as codes, never raised, so each door maps them to its
own envelope.

- The connection's lease is claimed before the bank is asked (bank_feed_lease): the ordinary 15-minute cooldown, whoever
  asks; a spent daily budget holds it for the service's Retry-After.
- The window: the caller's, or the first import's extended history window while the bank still serves it (Swedbank: 760 days
  for 60 minutes after the consent was created, then 88 days; a first import the cron retries later asks for the ordinary
  window and says so in history_window), or the gap since the last successful sync plus a day of overlap, at least a week, at
  most the bank's transactionHistoryMaxDays (88 when the bank does not say). The bank's limits come from the adapter's cached
  details. A first import never asks past the company's books' start (books_start), short of the ordinary window.
- A consent the bank reports over flips the row to 'expired' through persist_bank_sync_failure, which is what the bank notices
  read to ask for a renewal. So does a refusal the bank repeats until a person acts (a permanent consent failure code,
  bank_feed_failure_text), with that code's own sentence: the cron reads active and error rows only, so it stops asking. A
  provider failure leaves the row alone: the consent is fine and the next run tries again.

Accounted's statements each committed on their own. Here the claim is committed before the bank is asked, so a concurrent
caller sees it instead of waiting on the row, and so is every account's result, so a run that is killed keeps what it stored;
the caller commits the rest.
"""

import json
import math
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal, NamedTuple

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.like_pattern import escape_like_pattern
from api.bookkeeping.rows import pg_error_code, pg_error_message, pg_row
from api.bookkeeping.sie_import_in_place import SIE_IMPORT_IN_PLACE_SQL
from api.cash_accounts.manage import CashAccountRpcError
from api.cash_accounts.mirror_card_account import is_synced_account
from api.common.dates import add_days_iso
from api.common.format import parse_iso_epoch_ms
from api.common.zod import js_trim
from api.events.bus import event_bus
from api.events.types import BankConnectionSyncFailed, event
from api.transactions import (
  announce_synced,
  bank_feed_connect,
  bank_feed_lease,
  bank_feed_party,
  bank_feed_sync,
  bank_sync,
  bank_sync_failure,
  ingest_route,
  post_sync_sweep,
)
from api.transactions.bank_aggregator import OPEN_PAYMENTS_AGGREGATOR
from api.transactions.bank_feed_account_scope import account_dedup_scope
from api.transactions.bank_feed_errors import (
  BankFeedError,
  BankFeedRefusedError,
  BankThrottledError,
  ConsentOverError,
  ProviderUnavailableError,
  RateLimitedError,
)
from api.transactions.bank_feed_failure_text import consent_failure_text, is_permanent_consent_failure
from api.transactions.bank_feed_lease import UNATTENDED_FAILURE_HOLD_MS, rate_limit_cooldown_ms, throttle_cooldown_ms
from api.transactions.books_start import clamp_to_books_start, resolve_books_start
from api.transactions.external_id import stable_external_id_head
from api.transactions.trigger_sync_contract import SYNC_COOLDOWN_MS, iso_ms, rate_limit_hold_until

CONSENT_EXPIRED_MESSAGE = "Samtycket till banken har löpt ut. Koppla banken igen med BankID för att fortsätta synka."
"""Shown on a connection whose consent is over; the bank notices surface it."""
SYNC_FAILED_MESSAGE = "Banksynkningen misslyckades. Försök igen om en stund."

READ_AUTHENTICATION_REFUSED_MESSAGE = "Banken godtar inte längre kopplingens behörighet. Förnya kopplingen med BankID för att fortsätta synka."
"""A read the bank refuses as AUTHENTICATION_FAILED: the bank no longer accepts the consent's access. In production no
connection read again after it without a renewal, while the cron asked every six hours. In the BankID step the same code is a
signing that failed and may be tried again (bank_feed_failure_text), so it is a read refusal only, not one of
OPEN_BANKING_PERMANENT_FAILURES."""

INCREMENTAL_LOOKBACK_DAYS = 7
DEFAULT_TRANSACTION_HISTORY_MAX_DAYS = 88
"""What a bank serves on an ordinary read when it does not say (Swedbank's transactionHistoryMaxDays)."""
MAX_INCREMENTAL_LOOKBACK_DAYS = DEFAULT_TRANSACTION_HISTORY_MAX_DAYS
DEFAULT_EXTENDED_HISTORY_WINDOW_MINUTES = 60
"""How long after the consent was created the extended history is served, when the bank does not say (Swedbank: 60)."""
UNATTENDED_MAX_LOOKBACK_DAYS = 89
"""The most an ordinary read asks for, whatever the bank details say. PSD2 (RTS article 10a) guarantees 90 days without the
person present, and a bank may refuse more: Länsförsäkringar does, although Open Payments lists its transactionHistoryMaxDays
as 180. One day of margin."""
EXTENDED_HISTORY_MARGIN_DAYS = 3
"""Days kept off the edge of the extended history a first import asks for. Länsförsäkringar lists 395 days and refuses a
dateFrom exactly 395 days back; counting in UTC against a bank's Stockholm calendar can also land a day past the edge."""
DEFAULT_EXTENDED_HISTORY_DAYS = 365
"""When the bank does not say how far back it serves right after a consent, a year is asked for."""
EXTENDED_HISTORY_WINDOW_CAP_MINUTES: Mapping[str, int] = {"ELLFSESS": 20}
"""Banks whose extended history closes sooner than the details or the default say, by BIC: Länsförsäkringar serves past 90 days
for 20 minutes after the consent is created (Open Payments support, 2026-10-15). The shorter one counts."""
FIRST_IMPORT_OVERLAP_DAYS = 7
"""The first import overlaps the Enable Banking history by a week; dedupe makes the overlap harmless."""

_DAY_MS = 24 * 60 * 60 * 1000

_FEED_CONNECTION_COLUMNS = (
  "id, company_id, user_id, bank_name, session_id, status, bic, affiliated_aspsp_id, psu_type, accounts_data, last_synced_at,"
  + " initial_sync_completed_at, sync_lease_until, last_enriched_at, created_at, consent_attempt"
)

type SyncTrigger = Literal["agent", "cron", "manual", "initial"]
type FailureClass = Literal["session_expired", "consent_refused", "rate_limited", "throttled", "bank_unavailable", "unknown"]


class SyncWindow(NamedTuple):
  from_date: str
  to_date: str
  lookback_days: int


class BankHistoryLimits(NamedTuple):
  """What the bank serves: on an ordinary read, and for how long after the consent the extended range."""

  max_days: int
  extended_window_minutes: int


DEFAULT_BANK_HISTORY_LIMITS = BankHistoryLimits(DEFAULT_TRANSACTION_HISTORY_MAX_DAYS, DEFAULT_EXTENDED_HISTORY_WINDOW_MINUTES)


def _wall_ms() -> float:
  """Date.now()."""
  return float(int(time.time() * 1000))


def _instant(value: Any) -> float | None:
  """new Date(value).getTime(); None for no value or no instant."""
  if not value:
    return None
  return value.timestamp() * 1000 if isinstance(value, datetime) else parse_iso_epoch_ms(str(value))


def _iso_day(ms: float) -> str:
  return iso_ms(ms)[:10]


def _js_round(value: float) -> int:
  return math.floor(value + 0.5)


def _day_ms(day: str) -> float:
  return datetime.fromisoformat(day).replace(tzinfo=UTC).timestamp() * 1000


def _is_read_authentication_refusal(provider_code: str | None) -> bool:
  return js_trim(provider_code or "").upper() == "AUTHENTICATION_FAILED"


def consent_refused_message(provider_code: str | None) -> str:
  """consentRefusedMessage: shown on a connection the bank refuses with a permanent consent failure code: the code's own
  sentence (the one the BankID step shows for it), then the renewal, since only a new consent signed by someone the bank
  accepts brings the feed back."""
  if _is_read_authentication_refusal(provider_code):
    return READ_AUTHENTICATION_REFUSED_MESSAGE
  return f"{consent_failure_text(provider_code).sv} Förnya kopplingen med BankID för att fortsätta synka."


def should_ask_for_enrichment(connection: Mapping[str, Any], unattended: bool, now: float) -> bool:
  """shouldAskForEnrichment: whether an unattended sync asks the service for the account's enrichment facts (one details read
  at the bank per account). Only the first sync of a UTC day may ask, and only while the stored last_enriched_at is missing or
  older than today: a bank that reports no stamp at all (Swedbank) would otherwise be asked on every run, and two details reads
  a day on top of the two transaction reads is the whole of the four unattended reads Open Payments allows. A sync a person
  triggered never asks."""
  if not unattended:
    return False
  today = _iso_day(now)
  synced = _instant(connection.get("last_synced_at"))
  if synced is not None and _iso_day(synced) >= today:
    return False
  stamped = _instant(connection.get("last_enriched_at"))
  return stamped is None or _iso_day(stamped) < today


def _cap_extended_window(bic: str, limits: BankHistoryLimits) -> BankHistoryLimits:
  cap = EXTENDED_HISTORY_WINDOW_CAP_MINUTES.get(bic.upper())
  return limits if cap is None else limits._replace(extended_window_minutes=min(limits.extended_window_minutes, cap))


async def bank_history_limits(connect: Any, company_id: str, bic: str) -> BankHistoryLimits:
  """bankHistoryLimits: the bank's history limits from the adapter's cached details, an ordinary read never past
  UNATTENDED_MAX_LOOKBACK_DAYS and the extended window never past the bank's known cap; the defaults when the bank or the
  adapter cannot say."""
  try:
    bank = await connect.get_bank_details(company_id, bic)
    max_days = bank.get("transactionHistoryMaxDays")
    window = bank.get("extendedTransactionHistoryAvailableWindowMinutes")
    limits = BankHistoryLimits(
      min(UNATTENDED_MAX_LOOKBACK_DAYS, max_days if max_days and max_days > 0 else DEFAULT_TRANSACTION_HISTORY_MAX_DAYS),
      DEFAULT_EXTENDED_HISTORY_WINDOW_MINUTES if window is None else window,
    )
  except Exception:
    limits = DEFAULT_BANK_HISTORY_LIMITS
  return _cap_extended_window(bic, limits)


def extended_history_window_open(connection: Mapping[str, Any], extended_window_minutes: float, now: float) -> bool:
  """extendedHistoryWindowOpen: whether the bank still serves the extended history: the consent was created (the row inserted
  right after it) less than the bank's window ago. A consent made anew by a restart is younger than the row, so this errs
  towards the ordinary window, never the other way. An unknown creation time counts as open."""
  created_at = _instant(connection.get("created_at"))
  return created_at is None or now - created_at < extended_window_minutes * 60 * 1000


def initial_window(*, extended_history_days: int | None, last_booked_date: str | None, now: float) -> SyncWindow:
  """initialWindow: the first import's window: banks serve their extended history only right after the consent, so the import
  asks for it at once, from the later of the Enable Banking history's last booked day minus a week (a switch) and today minus
  the extended window."""
  days = extended_history_days if extended_history_days and extended_history_days > 0 else DEFAULT_EXTENDED_HISTORY_DAYS
  start = now - days * _DAY_MS
  if last_booked_date:
    start = max(start, _day_ms(last_booked_date) - FIRST_IMPORT_OVERLAP_DAYS * _DAY_MS)
  start = min(start, now)
  return SyncWindow(_iso_day(start), _iso_day(now), max(1, _js_round((now - start) / _DAY_MS)))


def incremental_window(connection: Mapping[str, Any], now: float, max_lookback_days: int = MAX_INCREMENTAL_LOOKBACK_DAYS) -> SyncWindow:
  """incrementalWindow: the gap since the last success plus a day of overlap, between a week and what the bank serves (88 days
  unless it says)."""
  synced_at = _instant(connection.get("last_synced_at"))
  cap = max(1, max_lookback_days)
  days = min(INCREMENTAL_LOOKBACK_DAYS, cap)
  if synced_at is not None:
    days = min(cap, max(days, math.ceil(max(0.0, now - synced_at) / _DAY_MS) + 1))
  return SyncWindow(_iso_day(now - days * _DAY_MS), _iso_day(now), days)


async def _newest_booking_day(session: AsyncSession, connection: Mapping[str, Any], condition: str, params: Mapping[str, Any]) -> str | None:
  """A read that fails counts as no row: the longer window, whose overlap the stored keys dedupe."""
  try:
    async with session.begin_nested():
      day = (
        await session.execute(
          text(
            "SELECT date FROM transactions WHERE company_id = CAST(:c AS uuid) AND bank_connection_id = CAST(:conn AS uuid)"
            + f"{condition} ORDER BY date DESC LIMIT 1"
          ),
          {"c": connection["company_id"], "conn": connection["id"], **params},
        )
      ).scalar_one_or_none()
  except DBAPIError:
    return None
  return day.isoformat() if day else None


async def _own_last_booked_day(session: AsyncSession, connection: Mapping[str, Any], account: Mapping[str, Any]) -> str | None:
  """ownLastBookedDay: the newest booking day among the rows one account has stored on this connection, found by the start of
  its own keys (`eb_{scope}_`).

  A first import overlaps, per account, the later of this and the history the connection took over: never the connection's
  newest row. A first import stopped after one account (the run's deadline, a failure, a kill) has stored that account's rows
  up to today, and the next attempt asked every other account for a week only, then marked the import done, so their history
  was cut short for good. A first import the bank had not finished (PH 195) still resumes, per account."""
  head = stable_external_id_head("eb", account_dedup_scope(account))
  return await _newest_booking_day(session, connection, " AND external_id LIKE :pattern", {"pattern": f"{escape_like_pattern(head)}%"})


async def _taken_over_last_booked_day(session: AsyncSession, connection: Mapping[str, Any]) -> str | None:
  """takenOverLastBookedDay: the newest booking day of the history a connection took over: rows stored before the connection
  was made. Without a creation time every row counts."""
  if not connection.get("created_at"):
    return await _newest_booking_day(session, connection, "", {})
  return await _newest_booking_day(session, connection, " AND created_at < CAST(CAST(:made AS text) AS timestamptz)", {"made": connection["created_at"]})


class _Failure(NamedTuple):
  status: Literal["expired", "error"] | None
  code: Literal["BANK_SESSION_EXPIRED", "BANK_RATE_LIMITED", "BANK_THROTTLED", "BANK_SYNC_FAILED"]
  error_class: FailureClass


def _classify(error: BaseException) -> _Failure:
  if isinstance(error, ConsentOverError):
    return _Failure("expired", "BANK_SESSION_EXPIRED", "session_expired")
  # The bank refuses the consent with a code the person resolves in the online bank (an agreement, a right, KYC, crm#1355):
  # it answers the same on every read until someone renews, so the row needs a renewal exactly like a consent that is over,
  # never an endless retry.
  if isinstance(error, BankFeedRefusedError) and (is_permanent_consent_failure(error.provider_code) or _is_read_authentication_refusal(error.provider_code)):
    return _Failure("expired", "BANK_SESSION_EXPIRED", "consent_refused")
  if isinstance(error, RateLimitedError):
    return _Failure(None, "BANK_RATE_LIMITED", "rate_limited")
  if isinstance(error, BankThrottledError):
    return _Failure(None, "BANK_THROTTLED", "throttled")
  if isinstance(error, ProviderUnavailableError):
    return _Failure(None, "BANK_SYNC_FAILED", "bank_unavailable")
  return _Failure("error", "BANK_SYNC_FAILED", "unknown")


async def _hold_quietly(session: AsyncSession, connection_id: str, until: float) -> None:
  """holdBankFeedLease(...).catch(() => {})."""
  try:
    await bank_feed_lease.hold_bank_feed_lease(session, connection_id, until)
  except DBAPIError:
    return


def _held(code: str, connection_id: str, until: float, now: float, **fields: Any) -> dict[str, Any]:
  return {
    "ok": False,
    "code": code,
    "connection_id": connection_id,
    **fields,
    "next_allowed_at": iso_ms(until),
    "retry_after_seconds": max(1, math.ceil((until - now) / 1000)),
  }


async def _load_connection(session: AsyncSession, company_id: str, connection_id: str) -> dict[str, Any] | None:
  row = (
    (
      await session.execute(
        text(
          f"SELECT {_FEED_CONNECTION_COLUMNS} FROM bank_connections WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND aggregator = :aggregator"
        ),
        {"id": connection_id, "c": company_id, "aggregator": OPEN_PAYMENTS_AGGREGATOR},
      )
    )
    .mappings()
    .first()
  )
  if row is None:
    return None
  connection = pg_row(row)
  for key in ("accounts_data", "consent_attempt"):
    if isinstance(connection[key], str):
      connection[key] = json.loads(connection[key])
  return connection


async def run_open_payments_sync(session: AsyncSession, input_: Mapping[str, Any]) -> dict[str, Any]:
  """runOpenPaymentsSync. `input_`: {companyId, userId, connectionId, log, trigger?, now?, window?, signer?, unattended?,
  ingest?, connect?, deadlineMs?}. `log` is a (message, meta) logger (api.common.logger).

  - `window`: {fromDate, toDate} to ask for instead of the computed one (the first import after account selection).
  - `signer`: a person is present (IP and user agent): the bank does not count the read against the unattended budget.
  - `unattended`: the cron acts for the connection's owner, not a signed-in member.
  - `deadlineMs`: absolute deadline (epoch ms) from the cron's time budget, checked before each account is read: one read can
    wait AIS_SYNC_TIMEOUT_MS at Connect, and a connection has as many reads as it has accounts.

  Answers `{ok: True, connection_id, bank, imported, duplicates, from_date, to_date, last_synced_at, history_window?,
  enriched_updated, window_enriched}` or `{ok: False, code, connection_id, status?, next_allowed_at?, retry_after_seconds?,
  deadline_reached?}`."""
  company_id, user_id, connection_id, log = str(input_["companyId"]), str(input_["userId"]), str(input_["connectionId"]), input_["log"]
  now: float = input_["now"] if input_.get("now") is not None else _wall_ms()
  unattended = input_.get("unattended") is True

  connection = await _load_connection(session, company_id, connection_id)
  if connection is None:
    return {"ok": False, "code": "NOT_FOUND", "connection_id": connection_id}
  connect = input_.get("connect") or bank_feed_connect.get_bank_feed_connect()
  if connect is None:
    log.error("open payments sync without a connector key", {"connectionId": connection_id})
    return {"ok": False, "code": "BANK_SYNC_FAILED", "connection_id": connection_id}
  if connection["status"] not in ("active", "error"):
    return {"ok": False, "code": "BANK_SYNC_NOT_ACTIVE", "connection_id": connection_id, "status": connection["status"]}
  accounts = [dict(a) for a in connection["accounts_data"] or [] if is_synced_account(a)]
  if not accounts or not connection["session_id"] or not connection["bic"]:
    return {"ok": False, "code": "BANK_SYNC_NO_ACCOUNTS", "connection_id": connection_id}

  # A person or an agent writes as themselves: viewers get raw inserts only.
  raw_insert_only = False
  if not unattended:
    role = (
      await session.execute(
        text("SELECT role FROM company_members WHERE company_id = CAST(:c AS uuid) AND user_id = CAST(:u AS uuid)"), {"c": company_id, "u": user_id}
      )
    ).scalar_one_or_none()
    if role is None:
      return {"ok": False, "code": "NOT_FOUND", "connection_id": connection_id}
    raw_insert_only = role == "viewer"

  # A lease held for hours is a spent daily budget or a failed unattended read: say so, do not spend another read. A person at
  # the screen (their IP address forwarded) reads outside that budget, since Connect does not count the read and the bank lifts
  # its four-a-day limit (Open Payments support, 2026-10-14), so the hold does not keep them away; a sync in progress still
  # does.
  rate_limited_until = rate_limit_hold_until(connection, now)
  person_present = not unattended and bool(js_trim((input_.get("signer") or {}).get("ipAddress") or ""))
  hold_to_pass = rate_limited_until if person_present else None
  if rate_limited_until is not None and hold_to_pass is None:
    return _held("BANK_RATE_LIMITED", connection_id, rate_limited_until, now, status=connection["status"])
  # A successful sync within the window: the data is fresh. The first import (a connection that has never completed one) is
  # never fresh, whatever asks.
  initial = not connection["initial_sync_completed_at"]
  last_synced = _instant(connection["last_synced_at"])
  if not initial and last_synced is not None and now - last_synced < SYNC_COOLDOWN_MS:
    return _held("BANK_SYNC_COOLDOWN", connection_id, last_synced + SYNC_COOLDOWN_MS, now)
  held_lease = _instant(connection["sync_lease_until"])
  if held_lease is not None and held_lease > now and hold_to_pass is None:
    return _held("BANK_SYNC_COOLDOWN", connection_id, held_lease, now)
  if hold_to_pass is not None:
    claimed = await bank_feed_lease.take_over_bank_feed_hold(session, connection_id, connection["sync_lease_until"], now)
  else:
    claimed = await bank_feed_lease.claim_bank_feed_lease(session, connection_id, now)
  await session.commit()
  if not claimed:
    log.info("open payments sync: lease held by a concurrent caller", {"connectionId": connection_id})
    return _held("BANK_SYNC_COOLDOWN", connection_id, now + SYNC_COOLDOWN_MS, now)

  # PSU-ID on every read, attended or not: the one the consent was created with (several banks require the same PSU-ID on every
  # later call to it), else the connection owner's number on file. An unattended read sends no IP or user agent: that would
  # claim a person is present.
  party = await bank_feed_party.build_bank_feed_party(
    session,
    {
      "companyId": company_id,
      "bic": connection["bic"],
      "affiliatedAspspId": connection["affiliated_aspsp_id"],
      "psuType": connection["psu_type"],
      "signer": input_.get("signer") or bank_feed_party.UNATTENDED_SIGNER,
      "userId": connection["user_id"],
      "connectionId": connection_id,
    },
  )
  if not party["ok"]:
    log.error("open payments sync has no organisationsnummer", {"connectionId": connection_id, "code": party["outcome"]["code"]})
    return {"ok": False, "code": "BANK_SYNC_FAILED", "connection_id": connection_id}

  run = _Sync(
    session=session,
    input_=input_,
    connection=connection,
    accounts=accounts,
    connect=connect,
    party=party["party"],
    now=now,
    initial=initial,
    person_present=person_present,
    raw_insert_only=raw_insert_only,
    hold_to_pass=hold_to_pass,
  )
  await run.plan()
  try:
    return await run.read()
  except Exception as error:
    return await run.failed(error)


class _Sync:
  """One claimed sync: what to ask for (plan), the accounts' reads (read), and what a failure means (failed)."""

  def __init__(
    self,
    *,
    session: AsyncSession,
    input_: Mapping[str, Any],
    connection: dict[str, Any],
    accounts: list[dict[str, Any]],
    connect: Any,
    party: Mapping[str, Any],
    now: float,
    initial: bool,
    person_present: bool,
    raw_insert_only: bool,
    hold_to_pass: float | None,
  ) -> None:
    self.session, self.connection, self.accounts, self.connect, self.party, self.now = session, connection, accounts, connect, party, now
    self.initial, self.person_present, self.raw_insert_only, self.hold_to_pass = initial, person_present, raw_insert_only, hold_to_pass
    self.company_id, self.user_id, self.connection_id = str(input_["companyId"]), str(input_["userId"]), connection["id"]
    self.log = input_["log"]
    self.trigger: SyncTrigger = input_.get("trigger") or "agent"
    self.unattended = input_.get("unattended") is True
    self.asked_window: Mapping[str, str] | None = input_.get("window")
    self.ingest = input_.get("ingest")
    self.deadline_ms: float | None = input_.get("deadlineMs")
    self.started_at = iso_ms(now)

    self.from_date = self.to_date = _iso_day(now)
    self.account_from: dict[str, str] = {}
    """A first import's window start per account uid (_own_last_booked_day); `from_date` is then the earliest."""
    self.read_order = accounts
    self.history_window: Literal["extended", "ordinary"] | None = None
    self.books_start: str | None = None
    self.sie_overlap = False
    # Kept on the run: rows an account stored before a later one failed are in the inbox all the same, and the failure path
    # announces them too. So are the rows the failing account itself stored before it failed (rows ingest rejected beside them,
    # a consent that ended on the balance read after them): its account sync reports them as soon as they are stored.
    self.transaction_ids: list[str] = []
    self.stored_by_failing_account: list[str] = []
    self.announced = False

  async def plan(self) -> None:
    if self.asked_window:
      self.from_date, self.to_date = self.asked_window["fromDate"], self.asked_window["toDate"]
    else:
      limits = await bank_history_limits(self.connect, self.company_id, self.connection["bic"])
      if self.initial:
        await self._plan_first_import(limits)
      else:
        self.from_date, self.to_date, _ = incremental_window(self.connection, self.now, limits.max_days)
    self.lookback_days = max(1, _js_round((_day_ms(self.to_date) - _day_ms(self.from_date)) / _DAY_MS))
    await self._check_sie_overlap()

  async def _plan_first_import(self, limits: BankHistoryLimits) -> None:
    # The extended range only with the person present and while the bank still serves it. A first import the cron or an agent
    # retries would otherwise ask for two years without anyone there: Swedbank refuses that ("Mandatory header is missing:
    # PSU-User-Agent", 2026-10-26) and PSD2 guarantees 90 days only, so it asks for the ordinary window and says so. A period
    # the bank refuses with the person present is stepped later by Connect (effective_date_from).
    extended = self.person_present and extended_history_window_open(self.connection, limits.extended_window_minutes, self.now)
    self.history_window = "extended" if extended else "ordinary"
    attempt = self.connection["consent_attempt"] or {}
    listed = (attempt.get("selection") or {}).get("extended_history_days")
    if listed is None:
      listed = attempt.get("extended_history_days")
    days: int | None = limits.max_days
    if extended:
      days = listed - EXTENDED_HISTORY_MARGIN_DAYS if listed and listed > EXTENDED_HISTORY_MARGIN_DAYS else None
    # Bank history starts where the books start (books_start): rows from before it have no verifikat to land in here. Only the
    # extended history is cut; the ordinary window always comes, and a company without a fiscal period (or an unanswered read)
    # gets the whole range.
    self.books_start = await resolve_books_start(self.session, self.company_id, now=self.now, log=self.log)
    taken_over = await _taken_over_last_booked_day(self.session, self.connection)
    floor = add_days_iso(_iso_day(self.now), -limits.max_days)
    stored_nothing: list[dict[str, Any]] = []
    stored_some: list[dict[str, Any]] = []
    for account in self.accounts:
      own = await _own_last_booked_day(self.session, self.connection, account)
      (stored_some if own else stored_nothing).append(account)
      last_booked = max((day for day in (own, taken_over) if day), default=None)
      asked = initial_window(extended_history_days=days, last_booked_date=last_booked, now=self.now)
      self.account_from[account["uid"]] = clamp_to_books_start(asked.from_date, self.books_start, floor)
    self.from_date = min(self.account_from.values())
    # The accounts that have stored nothing yet are read first. A first import the run's deadline cut short read the first
    # accounts; its retry read them again before the rest, each read one of the four unattended reads a day the bank allows an
    # account, so a connection that kept landing late in its bank's turn could spend the first account's budget while the next
    # one was never read.
    self.read_order = [*stored_nothing, *stored_some]

  async def _check_sie_overlap(self) -> None:
    try:
      async with self.session.begin_nested():
        found = (
          await self.session.execute(
            text(f"""SELECT id FROM sie_imports WHERE company_id = CAST(:c AS uuid) AND {SIE_IMPORT_IN_PLACE_SQL}
                      AND fiscal_year_end >= CAST(CAST(:f AS text) AS date) LIMIT 1"""),
            {"c": self.company_id, "f": self.from_date},
          )
        ).first()
      self.sie_overlap = found is not None
    except DBAPIError as error:
      # An unanswered check counts as an overlap: auto-categorizing rows an import already booked, or skipping the sweep that
      # links them, is what books them twice (crm#1282); suppressing and sweeping costs nothing.
      self.sie_overlap = True
      self.log.error(  # noqa: TRY400 - logged as the TS log.error did
        "SIE overlap check failed: treating the window as covered by an import",
        {"connectionId": self.connection_id, "companyId": self.company_id, "code": pg_error_code(error), "message": pg_error_message(error)},
      )

  async def announce(self) -> None:
    if self.announced or self.raw_insert_only:
      return
    self.announced = True
    await announce_synced.announce_synced_transactions(
      self.session,
      company_id=self.company_id,
      user_id=self.user_id,
      transaction_ids=self.transaction_ids,
      log=self.log,
      context={"connectionId": self.connection_id},
    )

  def _stored(self, ids: Any) -> None:
    self.stored_by_failing_account = list(ids)

  async def _read_account(self, account: dict[str, Any], include_enrichment: bool, ledger_accounts: list[str]) -> dict[str, Any]:
    async with self.session.begin_nested():
      route = await ingest_route.resolve_bank_ingest_route(self.session, self.company_id, self.connection_id, account["uid"], account["currency"])
    ledger_accounts.append(route["ledgerAccount"])
    if account.get("ledger_account") and account["ledger_account"] != route["ledgerAccount"]:
      raise CashAccountRpcError("Bank account configuration changed before sync; reload the connection", "PT409")
    result = await bank_feed_sync.sync_open_payments_account(
      self.session,
      {
        "companyId": self.company_id,
        "userId": self.user_id,
        "connectionId": self.connection_id,
        "account": account,
        "bankRoute": route,
        "party": self.party,
        "bankName": self.connection["bank_name"],
        "fromDate": self.account_from.get(account["uid"], self.from_date),
        "toDate": self.to_date,
        "ingest": self.ingest,
        "connect": self.connect,
        "now": self.now,
        "options": {
          **({"rawInsertOnly": True} if self.raw_insert_only else {}),
          **({"skipAutoCategorization": True} if self.sie_overlap else {}),
        },
        **({"includeEnrichment": True} if include_enrichment else {}),
        "onStored": self._stored,
      },
    )
    self.stored_by_failing_account = []
    self.transaction_ids.extend(str(i) for i in result["transactionIds"])
    await self.session.commit()
    return result

  async def read(self) -> dict[str, Any]:
    imported = duplicates = enriched_updated = 0
    # The bank's enrichment time is per account (Get Account Details): the connection keeps the latest, and the window counts as
    # enriched only when every account that reports says so. None when none reports.
    last_enriched_at: str | None = None
    window_enriched: bool | None = None
    returned_min: str | None = None
    returned_max: str | None = None
    truncated = deadline_reached = False
    ledger_accounts: list[str] = []
    include_enrichment = should_ask_for_enrichment(self.connection, self.unattended, self.now)
    for account in self.read_order:
      if self.deadline_ms is not None and _wall_ms() >= self.deadline_ms:
        deadline_reached = True
        break
      result = await self._read_account(account, include_enrichment, ledger_accounts)
      imported += result["imported"]
      duplicates += result["duplicates"]
      enriched_updated += result.get("enrichedUpdated") or 0
      enrichment = result.get("enrichment")
      if enrichment:
        window_enriched = (window_enriched is not False) and enrichment["windowEnriched"]
        last_enriched_at = max((at for at in (last_enriched_at, enrichment.get("lastEnrichedAt")) if at), default=None)
      returned_min = min((day for day in (returned_min, result.get("returnedMinBookingDate")) if day), default=None)
      returned_max = max((day for day in (returned_max, result.get("returnedMaxBookingDate")) if day), default=None)
      if result.get("truncated"):
        truncated = True
        self.log.warn("open payments sync: the bank had more pages than the service read", {"connectionId": self.connection_id, "accountUid": account["uid"]})
    # History the books already hold (a completed SIE import over the window) is linked to its verifikat, never left as
    # unhandled rows. A viewer cannot update transactions, so a viewer's sync never sweeps.
    if self.sie_overlap and imported > 0 and not self.raw_insert_only:
      await post_sync_sweep.sweep_after_overlapping_sync(
        self.session,
        company_id=self.company_id,
        user_id=self.user_id,
        connection_id=self.connection_id,
        ledger_accounts=ledger_accounts,
        from_date=self.from_date,
        to_date=self.to_date,
        returned_min=returned_min,
        log=self.log,
      )
    if deadline_reached:
      return await self._stopped_on_deadline(len(ledger_accounts), imported, duplicates)

    completed_at = iso_ms(_wall_ms())
    # A first import the bank had not finished stays owed: the rows that came are stored and the next sync asks for the first
    # import again (PH 195).
    first_import = (
      {"requestedFrom": self.from_date, "returnedMin": returned_min, "returnedMax": returned_max, "lookbackDays": self.lookback_days}
      if self.initial and not truncated
      else None
    )
    await bank_sync.persist_bank_sync_result(
      self.session,
      {
        "companyId": self.company_id,
        "connectionId": self.connection_id,
        "sessionId": self.connection["session_id"],
        "startedAt": self.started_at,
        "completedAt": completed_at,
        # Provider results only: balances and the dedup scope the first import stamped.
        "accounts": [
          {
            "uid": a["uid"],
            **{key: a[key] for key in ("balance", "available_balance", "balance_updated_at") if key in a},
            **({"dedup_scope": a["dedup_scope"]} if a.get("dedup_scope") else {}),
          }
          for a in self.accounts
        ],
        "initialSync": first_import,
      },
    )
    if last_enriched_at:
      await self._stamp_enriched(last_enriched_at)
    await self.announce()
    self.log.info(
      "open payments sync completed",
      {
        "connectionId": self.connection_id,
        "trigger": self.trigger,
        "imported": imported,
        "duplicates": duplicates,
        "enrichedUpdated": enriched_updated,
        "windowEnriched": window_enriched,
        "lastEnrichedAt": last_enriched_at,
        "from": self.from_date,
        "to": self.to_date,
        **({"historyWindow": self.history_window} if self.history_window else {}),
        **({"booksStart": self.books_start} if self.books_start else {}),
      },
    )
    return {
      "ok": True,
      "connection_id": self.connection_id,
      "bank": self.connection["bank_name"],
      "imported": imported,
      "duplicates": duplicates,
      "from_date": self.from_date,
      "to_date": self.to_date,
      "last_synced_at": completed_at,
      **({"history_window": self.history_window} if self.history_window else {}),
      "enriched_updated": enriched_updated,
      "window_enriched": window_enriched,
    }

  async def _stopped_on_deadline(self, accounts_read: int, imported: int, duplicates: int) -> dict[str, Any]:
    """Not stamped as synced: an account was left unread, and last_synced_at decides both when the connection is due and how
    far back the next read asks, so moving it would hide the unread account's days. On a first import the window is per
    account, so the unread account still gets its whole history next time. The rows of the accounts that were read are stored
    and announced here; the next read of them finds duplicates. The claim is given back, so a person's Synka nu is not answered
    with a cooldown meanwhile."""
    await self.announce()
    until = self.now + SYNC_COOLDOWN_MS
    try:
      await bank_feed_lease.release_bank_feed_lease(self.session, self.connection_id, iso_ms(until), self.now)
    except DBAPIError as error:
      # The claim then runs out by itself (SYNC_COOLDOWN_MS).
      self.log.warn("open payments sync: the lease was not given back", {"connectionId": self.connection_id, "message": pg_error_message(error)})
    self.log.info(
      "open payments sync stopped on the run deadline; the connection stays due",
      {
        "connectionId": self.connection_id,
        "trigger": self.trigger,
        "accounts": len(self.accounts),
        "accountsRead": accounts_read,
        "imported": imported,
        "duplicates": duplicates,
      },
    )
    return {**_held("BANK_SYNC_COOLDOWN", self.connection_id, until, self.now, status=self.connection["status"]), "deadline_reached": True}

  async def _stamp_enriched(self, last_enriched_at: str) -> None:
    """An observation, not configuration: the writer guard lets it through like error_message, and a failed stamp never fails a
    sync whose rows are already stored."""
    try:
      async with self.session.begin_nested():
        await self.session.execute(
          text(
            "UPDATE bank_connections SET last_enriched_at = CAST(CAST(:at AS text) AS timestamptz)"
            + " WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"
          ),
          {"at": last_enriched_at, "id": self.connection_id, "c": self.company_id},
        )
    except DBAPIError as error:
      self.log.warn("open payments sync: last_enriched_at not stored", {"connectionId": self.connection_id, "message": pg_error_message(error)})

  async def failed(self, error: Exception) -> dict[str, Any]:
    connection_id, now = self.connection_id, self.now
    # In the TS each statement stands alone; here one that failed outside a savepoint takes the transaction down, and with it
    # every write below. The claim and the earlier accounts are committed; rows the failing account stored go with it, and
    # announce() reads back only the rows that are there.
    await bank_sync_failure.recover_transaction(self.session)
    # Rows stored before the failure are in the inbox: without the event, matching and the forecast never see them, and the next
    # read only finds them as duplicates.
    self.transaction_ids.extend(str(i) for i in self.stored_by_failing_account)
    await self.announce()
    if isinstance(error, bank_sync.BankSyncResultObsoleteError):
      self.log.warn("open payments sync result not persisted: the connection changed meanwhile", {"connectionId": connection_id})
      return {"ok": False, "code": "BANK_SYNC_FAILED", "connection_id": connection_id}
    if bank_sync.is_bank_routing_conflict(error):
      if bank_sync.is_bank_route_unresolved(error):
        try:
          await bank_sync.persist_bank_route_needs_configuration(self.session, {"companyId": self.company_id, "connectionId": connection_id})
        except Exception as advice_error:
          self.log.warn("open payments sync: the account selection advice was not stored", {"connectionId": connection_id, "message": str(advice_error)})
      self.log.warn("open payments sync stopped on a routing change", {"connectionId": connection_id})
      return {"ok": False, "code": "BANK_SYNC_FAILED", "connection_id": connection_id}

    failure = _classify(error)
    status = self.connection["status"]
    # A person's read that took a hold over and failed puts the hold back: the unattended budget it guards is still spent or
    # still failing.
    if self.hold_to_pass is not None:
      await _hold_quietly(self.session, connection_id, self.hold_to_pass)
    if isinstance(error, RateLimitedError | BankThrottledError):
      # A spent budget is held for hours. The bank's short throttle is a short hold: the next cron window or Synka nu reads
      # again. The row is untouched either way.
      spent = isinstance(error, RateLimitedError)
      cooldown_ms = rate_limit_cooldown_ms(error.retry_after_seconds) if spent else throttle_cooldown_ms(error.retry_after_seconds)
      cooldown_seconds = _js_round(cooldown_ms / 1000)
      await _hold_quietly(self.session, connection_id, now + cooldown_ms)
      await self._emit_failed(failure, status, error, cooldown_seconds)
      if spent:
        self.log.warn("open payments sync: the consent's daily read budget is spent", {"connectionId": connection_id, "cooldownMs": cooldown_ms})
      else:
        self.log.info("open payments sync: the bank is busy, trying again shortly", {"connectionId": connection_id, "cooldownMs": cooldown_ms})
      return {
        "ok": False,
        "code": failure.code,
        "connection_id": connection_id,
        "status": status,
        "next_allowed_at": iso_ms(now + cooldown_ms),
        "retry_after_seconds": cooldown_seconds,
      }

    if failure.status and await self._park(failure, error):
      status = failure.status
    feed_error = error if isinstance(error, BankFeedError) else None
    meta = {
      "connectionId": connection_id,
      "trigger": self.trigger,
      "code": feed_error.code if feed_error else None,
      "providerCode": feed_error.provider_code if feed_error else None,
      "httpStatus": feed_error.status if feed_error else None,
      "message": str(error),
    }
    (self.log.error if failure.error_class == "unknown" else self.log.warn)("open payments sync failed", meta)
    # A failed unattended read (a timeout in the bank's night window, a refusal) is not tried again in the next cron window:
    # every attempt counts against the consent's four reads a day (UNATTENDED_FAILURE_HOLD_MS).
    if self.trigger == "cron" and failure.error_class in ("bank_unavailable", "unknown"):
      await _hold_quietly(self.session, connection_id, now + UNATTENDED_FAILURE_HOLD_MS)
    await self._emit_failed(failure, status, error)
    return {"ok": False, "code": failure.code, "connection_id": connection_id, "status": status}

  async def _park(self, failure: _Failure, error: Exception) -> bool:
    if failure.error_class == "consent_refused":
      message = consent_refused_message(error.provider_code if isinstance(error, BankFeedError) else None)
    else:
      message = CONSENT_EXPIRED_MESSAGE if failure.status == "expired" else SYNC_FAILED_MESSAGE
    try:
      return await bank_sync_failure.persist_bank_sync_failure(
        self.session,
        {
          "companyId": self.company_id,
          "connectionId": self.connection_id,
          "sessionId": self.connection["session_id"],
          "startedAt": self.started_at,
          "status": failure.status,
          "message": message,
        },
      )
    except Exception as park_error:
      self.log.warn("open payments sync: the failure was not stored", {"connectionId": self.connection_id, "message": str(park_error)})
      return False

  async def _emit_failed(self, failure: _Failure, status: str, error: Exception, cooldown_seconds: int | None = None) -> None:
    """One bank_connection.sync_failed. A failed emit is logged: the failure is already stored on the row and in the log."""
    # Our own code and status only: never a provider body.
    diagnostic, http_status, provider_code = "Error", None, None
    if isinstance(error, BankFeedError):
      http_status, provider_code = error.status, error.provider_code or None
      parts = (type(error).__name__, "no-status" if http_status is None else str(http_status), error.code, provider_code)
      diagnostic = " ".join(part for part in parts if part)[:160]
    try:
      await event_bus.emit(
        event(
          BankConnectionSyncFailed(
            connection_id=self.connection_id,
            bank_name=self.connection["bank_name"],
            provider="open_payments",
            trigger="manual" if self.trigger == "initial" else self.trigger,
            error_class=failure.error_class,
            status=status,
            diagnostic=diagnostic,
            **{
              key: value
              for key, value in (("http_status", http_status), ("eb_code", provider_code), ("cooldown_seconds", cooldown_seconds))
              if value is not None
            },
            user_id=self.connection["user_id"],
            company_id=self.connection["company_id"],
          )
        ),
        session=self.session,
      )
    except Exception as emit_error:
      self.log.warn("bank_connection.sync_failed could not be emitted", {"connectionId": self.connection_id, "message": str(emit_error)})
