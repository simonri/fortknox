"""The hourly skattekonto sync (src/app/api/extensions/skatteverket/skattekonto/sync/cron/route.ts).

Hourly because an ombud company costs one shared system token and two reads, and its skattekonto should be as fresh as a logged-in
user's. The work list is keyed by company: those with a verified lasombud grant sync on the platform's own credentials (when
SKATTEVERKET_SYSTEM_AUTH_MODE is on), every other on the active token of a current member. Shadow mode only logs whether a grant would
have served a company.

One company's error does not stop the run. A system credential that cannot be minted stops the remaining system entries: one
configuration problem, not fifty."""

import asyncio
import contextlib
import time
from collections import Counter
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.concurrency import map_with_concurrency
from api.common.cron_context import CronContext
from api.common.error_messages import get_error_message
from api.companies.capabilities import get_company_ids_with_capability
from api.companies.entitlement_keys import CAPABILITY
from api.integrations.context_factory import create_extension_context
from api.skatteverket.api_client import SYSTEM_AUTH, SkvAuth
from api.skatteverket.auth_error import SkatteverketAuthError
from api.skatteverket.connection_store import list_verified_companies
from api.skatteverket.enabled import is_skatteverket_enabled
from api.skatteverket.grant_probe import record_grant_refusal
from api.skatteverket.resolve_auth import current_skv_environment, has_verified_grant, is_system_read_active, keep_rows_of_current_members
from api.skatteverket.skattekonto_client import SkatteverketSkattekontoError
from api.skatteverket.skattekonto_sync import SKATTEKONTO_LAST_SYNCED_AT_KEY, SKATTEKONTO_UNAVAILABLE_KEY, skattekonto_unavailable_reason, sync_skattekonto
from api.skatteverket.sync_order import order_by_stalest_sync
from api.skatteverket.system_auth.config import get_system_auth_mode
from api.skatteverket.token_store import RECONSENT_ERROR_CODES, mark_needs_reconsent, usable_again

MAX_COMPANIES_PER_RUN = 50

# A sync mostly waits on Skatteverket and the database. Its 4 requests a second hold anyway: every call goes through the
# transport's process-wide limiter.
SYNC_CONCURRENCY = 4

# How often a company whose skattekonto Skatteverket would not hand over is asked again. The answer changes in its nightly
# registers; three hours still catches the change within a ten hour BankID consent. A manual sync or a new consent asks at once.
UNAVAILABLE_RECHECK_MS = 3 * 60 * 60 * 1000

TIME_BUDGET_MS = 50_000
# Keeps manual and cron syncs from racing each other; under the hour, so the previous run never blocks the next.
SYNC_COOLDOWN_MS = 50 * 60 * 1000

type SessionOpener = Callable[[], AbstractAsyncContextManager[AsyncSession]]
type Source = Literal["system", "user"]


def now_ms() -> float:
  return time.time() * 1000


def _epoch_ms(iso: str) -> float:
  """NaN for an unreadable time, which no age compares under: the company is asked."""
  try:
    return datetime.fromisoformat(iso).timestamp() * 1000
  except ValueError:
    return float("nan")


@dataclass(frozen=True, slots=True)
class _Token:
  company_id: str
  user_id: str


@dataclass(frozen=True, slots=True)
class _WorkItem:
  company_id: str
  # Whom the sync's events and mails name: the token's owner, else whoever verified the grant.
  user_id: str
  source: Source

  def result(self, status: str, **fields: Any) -> dict[str, Any]:
    return {"userId": self.user_id, "companyId": self.company_id, "source": self.source, "status": status, **fields}


@dataclass(slots=True)
class _Run:
  ctx: CronContext
  open_session: SessionOpener
  # Serializes the run's own database steps, for an opener that hands every worker the same session.
  db_lock: contextlib.AbstractAsyncContextManager[Any]
  shadow: bool
  started_ms: float
  unavailable: dict[str, dict[str, Any]] = field(default_factory=dict)
  system_auth_failed: bool = False
  budget_reached: bool = False


async def _read_tokens(session: AsyncSession) -> list[_Token]:
  """The active tokens, closest to expiry first. Not the ones flagged needs_reconsent, which can never heal on their own, nor those whose
  owner has left the company: the connection is that person's."""
  async with session.begin_nested():
    result = await session.execute(text("SELECT user_id, company_id FROM skatteverket_tokens WHERE status = 'active' ORDER BY expires_at, user_id"))
    active = [_Token(str(row.company_id), str(row.user_id)) for row in result]
    return await keep_rows_of_current_members(session, active)


async def _work_list(session: AsyncSession, tokens: list[_Token]) -> list[_WorkItem]:
  verified = await list_verified_companies(session, current_skv_environment(), "lasombud") if is_system_read_active() else []
  token_owner = {token.company_id: token.user_id for token in tokens}
  system = [_WorkItem(company.company_id, user_id, "system") for company in verified if (user_id := token_owner.get(company.company_id) or company.created_by)]
  on_system = {item.company_id for item in system}
  return [*system, *(_WorkItem(token.company_id, token.user_id, "user") for token in tokens if token.company_id not in on_system)]


async def _stalest_first(session: AsyncSession, run: _Run, work: list[_WorkItem]) -> list[_WorkItem]:
  """By when Skatteverket was last asked, not only when it last answered: a company without a skattekonto never gets a last-synced stamp
  and would otherwise head every run. A failed read keeps the token order."""
  last_asked: dict[str, str | None] = {}
  try:
    async with session.begin_nested():
      result = await session.execute(
        text("SELECT company_id, key, value FROM extension_data WHERE extension_id = 'skatteverket' AND key = ANY(:keys) ORDER BY company_id, key"),
        {"keys": [SKATTEKONTO_LAST_SYNCED_AT_KEY, SKATTEKONTO_UNAVAILABLE_KEY]},
      )
      stored = result.all()
    for row in stored:
      if row.key == SKATTEKONTO_LAST_SYNCED_AT_KEY:
        last_asked[str(row.company_id)] = row.value
      elif isinstance(row.value, dict) and row.value.get("checkedAt"):
        run.unavailable[str(row.company_id)] = row.value
    for company_id, state in run.unavailable.items():
      synced = last_asked.get(company_id)
      if not synced or state["checkedAt"] > synced:
        last_asked[company_id] = state["checkedAt"]
  except Exception as err:
    run.ctx.log.warning("last-synced read failed; keeping token order", message=str(err))
  return order_by_stalest_sync(work, last_asked, lambda item: item.company_id)


async def _synced_recently(session: AsyncSession, company_id: str) -> bool:
  """Read again just before the sync: a manual one may have run since the list was built."""
  async with session.begin_nested():
    value = (
      await session.execute(
        text("SELECT value FROM extension_data WHERE company_id = :c AND extension_id = 'skatteverket' AND key = :k"),
        {"c": company_id, "k": SKATTEKONTO_LAST_SYNCED_AT_KEY},
      )
    ).scalar_one_or_none()
  return isinstance(value, str) and now_ms() - _epoch_ms(value) < SYNC_COOLDOWN_MS


async def _sync_one(session: AsyncSession, run: _Run, item: _WorkItem) -> dict[str, Any]:
  if item.source == "system" and run.system_auth_failed:
    return item.result("system_auth_failed", error="skipped after first failure")
  state = run.unavailable.get(item.company_id)
  if state and now_ms() - _epoch_ms(state["checkedAt"]) < UNAVAILABLE_RECHECK_MS:
    return item.result("skipped_cooldown", error=state.get("reason"))
  try:
    async with run.db_lock:
      if await _synced_recently(session, item.company_id):
        return item.result("skipped_cooldown")
      if run.shadow:
        run.ctx.log.info("shadow: grant state", companyId=item.company_id, grantReady=await has_verified_grant(session, item.company_id, "lasombud"))
    ctx = create_extension_context(session, item.user_id, item.company_id, "skatteverket")
    auth = SYSTEM_AUTH if item.source == "system" else SkvAuth("user", item.user_id, item.company_id)
    synced = await sync_skattekonto(ctx, auth)
    return item.result("synced", booked=synced.booked, upcoming=synced.upcoming)
  except Exception as err:
    await usable_again(session)
    return await _failed(session, run, item, err)


async def _failed(session: AsyncSession, run: _Run, item: _WorkItem, err: Exception) -> dict[str, Any]:
  # A state of the account or the person, which the sync stored for the settings panel. A refused system read is never one: it is
  # OMBUD_GRANT_MISSING.
  if unavailable := skattekonto_unavailable_reason(err):
    return item.result("unavailable", error=unavailable)

  if isinstance(err, SkatteverketAuthError) and item.source == "system":
    if err.code == "SYSTEM_AUTH_FAILED":
      if not run.system_auth_failed:
        run.system_auth_failed = True
        run.ctx.log.error(
          "system token minting/authentication failed; skipping remaining system-mode entries this run", companyId=item.company_id, message=str(err)
        )
      return item.result("system_auth_failed", error=err.code)
    if err.code == "OMBUD_GRANT_MISSING":
      # The ombudsregister decides whether the company withdrew the behörighet; then the next run falls back to a member's token.
      grant = await record_grant_refusal(session, item.company_id, "lasombud")
      return item.result("grant_withdrawn" if grant == "withdrawn" else "grant_refused", error=err.code)

  if isinstance(err, SkatteverketAuthError) and item.source == "user":
    if err.code in RECONSENT_ERROR_CODES:
      # Only while the row is still the token the verdict is about: another job may have refreshed it meanwhile.
      await mark_needs_reconsent(session, item.user_id, item.company_id, err.code, err.token_row.version if err.token_row else None)
      return item.result("expired", error=err.code)
    if err.code == "TOKEN_REVOKED":
      return item.result("expired", error=err.code)
    if err.code == "NOT_CONNECTED":
      # Disconnected, or being replaced by another job's refresh when the sync read it; the next run reads it as it is.
      return item.result("not_connected", error=err.code)

  felkod = err.felkod if isinstance(err, SkatteverketSkattekontoError) else None
  run.ctx.log.error("Sync failed", userId=item.user_id, companyId=item.company_id, source=item.source, message=str(err), felkod=felkod)
  return item.result("error", error=get_error_message(err))


async def run_skattekonto_sync(open_session: SessionOpener, ctx: CronContext, *, db_lock: asyncio.Lock | None = None) -> dict[str, Any]:
  """One session builds the work list, then each company syncs on a session of its own."""
  if not is_skatteverket_enabled():
    return {"message": "Skatteverket extension disabled", "processed": 0}

  run = _Run(ctx, open_session, db_lock or contextlib.nullcontext(), get_system_auth_mode() == "shadow", now_ms())
  async with open_session() as session:
    try:
      tokens = await _read_tokens(session)
    except Exception as err:
      ctx.log.error("Failed to fetch tokens", message=str(err))  # noqa: TRY400 - the TS log.error
      raise
    work = await _work_list(session, tokens)
    if not work:
      return {"message": "No connected companies", "processed": 0}
    try:
      entitled = await get_company_ids_with_capability(session, [item.company_id for item in work], CAPABILITY.skatteverket)
    except Exception as err:
      ctx.log.error("Failed to resolve entitled companies", message=str(err))  # noqa: TRY400 - the TS log.error
      raise
    # The limit is on the entitled companies: expired trials must not hold the places ahead of paying ones.
    eligible = await _stalest_first(session, run, [item for item in work if item.company_id in entitled])
  selected = eligible[:MAX_COMPANIES_PER_RUN]
  ctx.log.info("Work list built", candidates=len(work), entitledCompanies=len(entitled), selected=len(selected))

  async def sync_in_budget(item: _WorkItem, _index: int) -> dict[str, Any] | None:
    if now_ms() - run.started_ms > TIME_BUDGET_MS:
      run.budget_reached = True
      return None
    async with open_session() as session:
      result = await _sync_one(session, run, item)
      async with run.db_lock:
        await session.commit()
      return result

  results = [result for result in await map_with_concurrency(selected, SYNC_CONCURRENCY, sync_in_budget) if result]
  if run.budget_reached:
    ctx.log.info("time budget reached", companies=len(results))

  counts = Counter(result["status"] for result in results)
  summary = {
    "processed": len(results),
    "synced": counts["synced"],
    "skipped": counts["skipped_cooldown"],
    "unavailable": counts["unavailable"],
    "expired": counts["expired"],
    "notConnected": counts["not_connected"],
    "grantWithdrawn": counts["grant_withdrawn"],
    "grantRefused": counts["grant_refused"],
    "systemAuthFailures": counts["system_auth_failed"],
    "errors": counts["error"],
  }
  ctx.log.info("skattekonto sync run", **summary)
  return {**summary, "results": results}
