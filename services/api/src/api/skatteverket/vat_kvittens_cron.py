# ruff: noqa: E501 (the Swedish messages stay on one line, verbatim from the TS)
"""The VAT kvittens cron (src/app/api/extensions/skatteverket/vat/kvittenser/cron/route.ts), every two hours at half past.

A locked VAT draft (an extension_data row `submission_{period}` with status draft_locked) means the user was handed a signing
link at Skatteverket. Someone who signs and never comes back would leave no trace here, so this run asks /inlamnat about each
locked draft and, once it is filed, stores the state as signed, records the filing on the moms deadline and mails the
confirmation. A row that fails is logged and passed over."""

import json
import time
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.common.cron_context import CronContext
from api.common.error_messages import get_error_message
from api.common.invariants.org_number import same_org_number
from api.common.js_json import js_stringify
from api.companies.capabilities import has_capability
from api.companies.entitlement_keys import CAPABILITY
from api.companies.org_number import company_redovisare
from api.skatteverket.api_client import SkvAuditTarget, audit_user_id_for, skv_request_with_auth
from api.skatteverket.auth_error import SkatteverketAuthError
from api.skatteverket.cron_error_slot import cron_run_raises_errors
from api.skatteverket.enabled import is_skatteverket_enabled
from api.skatteverket.grant_probe import record_grant_refusal
from api.skatteverket.kvittens_notification import KvittensNotification, send_kvittens_notification
from api.skatteverket.resolve_auth import NoReadAuth, resolve_read_auth
from api.skatteverket.token_store import RECONSENT_ERROR_CODES, keep_written, mark_needs_reconsent, usable_again, written
from api.vat.filing_record_store import record_vat_filing_confirmed

# The slowest row is a token refresh (10 s), a second look at the token after a refresh race (1 s), the call (15 s), the writes and
# a mail: started at 30 s it still ends inside a minute.
TIME_BUDGET_MS = 30_000
CRON_INTERVAL_MS = 2 * 60 * 60 * 1000

QUIET_AUTH_CODES = ("TOKEN_REVOKED", "NOT_CONNECTED")
"""A state of the connection, not a failure: revoked by the user, or being replaced by another job's refresh when read."""


def now_ms() -> float:
  return time.time() * 1000


@dataclass(frozen=True, slots=True)
class LockedDraft:
  id: str
  company_id: str
  key: str
  state: dict[str, Any]
  read_at: datetime | None

  @property
  def period(self) -> str:
    return str(self.state["redovisningsperiod"])


@dataclass(slots=True)
class _Unchecked:
  """Failures nobody sees in the run's result: counted, and reported once after the loop."""

  # Skatteverket answered the read with a failure, by HTTP status.
  skatteverket_errors: Counter[str] = field(default_factory=Counter)
  # The system credential was refused for the company.
  grant_refused: int = 0
  # Any other auth failure, by code.
  auth_errors: Counter[str] = field(default_factory=Counter)
  # Failures raised on the way, by their name.
  thrown: Counter[str] = field(default_factory=Counter)
  company_ids: dict[str, None] = field(default_factory=dict)

  def tally(self, counts: Counter[str], key: str, company_id: str) -> None:
    counts[key] += 1
    self.company_ids[company_id] = None

  def report(self) -> dict[str, Any]:
    return {
      "skatteverketErrors": dict(self.skatteverket_errors),
      "grantRefused": self.grant_refused,
      "authErrors": dict(self.auth_errors),
      "thrown": dict(self.thrown),
    }

  def kinds(self) -> list[str]:
    refused = ["OMBUD_GRANT_MISSING"] if self.grant_refused else []
    return sorted([*(f"http_{status}" for status in self.skatteverket_errors), *refused, *self.auth_errors, *self.thrown])


def _parse_state(value: Any) -> dict[str, Any] | None:
  """Every writer stores the state as JSON text inside the jsonb column, so its status cannot be asked for in SQL."""
  try:
    state = json.loads(value) if isinstance(value, str) else value
  except ValueError:
    return None
  return state if isinstance(state, dict) else None


async def _read_locked_drafts(session: AsyncSession) -> list[LockedDraft]:
  """Every submission row is read (AGI's have their own `agi_submission_` prefix): signed and saved states are kept for good, and a
  window over all rows would fill up with them."""
  async with session.begin_nested():
    result = await session.execute(
      text(
        "\n        SELECT id, company_id, key, value, updated_at FROM extension_data\n        WHERE extension_id = 'skatteverket' AND key LIKE 'submission\\_%' ORDER BY id\n      "
      )
    )
    rows = result.all()
  drafts = []
  for row in rows:
    state = _parse_state(row.value)
    if state and state.get("status") == "draft_locked" and state.get("redovisare") and state.get("redovisningsperiod"):
      drafts.append(LockedDraft(str(row.id), str(row.company_id), row.key, state, row.updated_at))
  return drafts


def _from_random_point(drafts: list[LockedDraft]) -> list[LockedDraft]:
  """Id order from a random point, wrapping round: an unsigned draft is never written, so any fixed order would ask about the same
  head on every run and never reach the rows behind it."""
  pivot = str(uuid4())
  return [draft for draft in drafts if draft.id > pivot] + [draft for draft in drafts if draft.id <= pivot]


async def _store_signed(session: AsyncSession, draft: LockedDraft, inlamnat: Mapping[str, Any]) -> bool:
  """Flip the stored state to signed, only if the row is still the one this run read: a write without the guard would put the
  old draft back over a new lock, or over the signed state the panel's own check stored meanwhile."""
  signed = {
    **draft.state,
    "status": "signed",
    "kvittensnummer": inlamnat.get("kvittensnummer"),
    "tidpunkt": inlamnat.get("tidpunkt"),
    "updatedAt": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
  }

  async def write() -> bool:
    result = await session.execute(
      text("""
        UPDATE extension_data SET value = to_jsonb(CAST(:value AS text))
        WHERE company_id = :c AND extension_id = 'skatteverket' AND key = :key AND updated_at IS NOT DISTINCT FROM CAST(:read_at AS timestamptz)
        RETURNING id
      """),
      {"value": js_stringify(signed), "c": draft.company_id, "key": draft.key, "read_at": draft.read_at},
    )
    return result.first() is not None

  return await written(session, write)


async def _record_filing(session: AsyncSession, ctx: CronContext, draft: LockedDraft) -> None:
  """Record the filing on the period's moms deadline, creating it when the company has none. Only possible when the state carries
  the picker's params, which the older step-by-step routes did not store. A failure is logged, never raised."""
  state = draft.state
  if state.get("periodType") not in ("monthly", "quarterly", "yearly") or not state.get("year") or not state.get("period"):
    return
  try:
    # A yearly period is always 1 (year: the one the räkenskapsår ends in); the stored one is not trusted for it.
    period = {"periodType": state["periodType"], "year": int(state["year"]), "period": 1 if state["periodType"] == "yearly" else int(state["period"])}
    async with session.begin_nested():
      await record_vat_filing_confirmed(session, draft.company_id, period)
    await keep_written(session)
  except Exception as err:
    ctx.log.error("Failed to record filing on the moms deadline", companyId=draft.company_id, period=draft.period, message=str(err))  # noqa: TRY400 - the TS log.error


async def _check_draft(session: AsyncSession, ctx: CronContext, draft: LockedDraft, unchecked: _Unchecked) -> dict[str, Any]:
  company_id, period = draft.company_id, draft.period
  # The company's own number, never the stored state's: members can write extension_data, and on the platform's certificate the
  # number alone picks whose filing Skatteverket answers.
  redovisare = await company_redovisare(session, company_id)
  if not redovisare or not same_org_number(redovisare, draft.state["redovisare"]):
    ctx.log.warning("locked draft names another redovisare than the company; not checked", companyId=company_id, key=draft.key)
    return {"status": "error", "error": "redovisare_mismatch"}

  # System credentials first (a verified momsombud grant): after the signing the 65-minute personal session is usually dead.
  resolved = await resolve_read_auth(session, company_id, requires="moms_ombud")
  if isinstance(resolved, NoReadAuth):
    return {"status": "expired_token", "error": "needs_reconsent"} if resolved.reason == "needs_reconsent" else {"status": "no_token"}

  audit = SkvAuditTarget(
    endpoint="inlamnat",
    company_id=company_id,
    user_id=audit_user_id_for(resolved.auth),
    ag_registrerad_id=redovisare,
    redovisningsperiod=period,
    ok_statuses=(404,),
  )
  response = await skv_request_with_auth(session, resolved.auth, "GET", f"/inlamnat/{redovisare}/{period}", audit)
  if response.status_code == 404:
    return {"status": "still_pending"}
  if not response.is_success:
    unchecked.tally(unchecked.skatteverket_errors, str(response.status_code), company_id)
    return {"status": "error", "error": f"{response.status_code}: {response.text}"}
  inlamnat = response.json()

  try:
    stored = await _store_signed(session, draft, inlamnat)
  except DBAPIError as e:
    # Still draft_locked, so the next run retries: recording and mailing now would do both twice.
    message, code = pg_error_message(e), pg_error_code(e)
    ctx.log.error("Failed to persist signed state", companyId=company_id, period=period, message=message, code=code)  # noqa: TRY400 - the TS log.error
    return {"status": "error", "error": f"Failed to persist signed state: {get_error_message({'message': message, 'code': code})}"}
  if not stored:
    # Whoever wrote the state meanwhile owns it now: nothing is recorded or mailed from the old snapshot.
    return {"status": "state_changed"}

  await _record_filing(session, ctx, draft)
  if resolved.token_user_id:
    kvittensnummer = inlamnat.get("kvittensnummer")
    await send_kvittens_notification(
      session,
      KvittensNotification(
        company_id, resolved.token_user_id, "vat", period, kvittensnummer if kvittensnummer is not None else period, f"vat_{company_id}_{period}"
      ),
    )
  return {"status": "signed"}


async def _refusal(session: AsyncSession, ctx: CronContext, draft: LockedDraft, err: SkatteverketAuthError, unchecked: _Unchecked) -> dict[str, Any]:
  """What a refused read means for the row and the connection. Each write is best effort: a failure in it does not stop the
  remaining companies."""
  ids = {"companyId": draft.company_id, "period": draft.period}
  if err.code == "OMBUD_GRANT_MISSING":
    # The ombudsregister decides whether the grant is gone; only then does the next run fall back to a member's token.
    try:
      await record_grant_refusal(session, draft.company_id, "moms_ombud")
    except Exception as refusal_err:
      await usable_again(session)
      ctx.log.warning("Failed to record the grant refusal", **ids, message=str(refusal_err))
    unchecked.grant_refused += 1
    unchecked.company_ids[draft.company_id] = None
    return {"status": "error", "error": err.code}
  if err.code in RECONSENT_ERROR_CODES:
    # The flag lands on the token the verdict is about, and only while it is still that token.
    if err.token_row:
      try:
        await mark_needs_reconsent(session, err.token_row.user_id, draft.company_id, err.code, err.token_row.version)
      except Exception as flag_err:
        await usable_again(session)
        ctx.log.warning("Failed to persist reconsent flag", **ids, message=str(flag_err))
  elif err.code not in QUIET_AUTH_CODES:
    unchecked.tally(unchecked.auth_errors, err.code, draft.company_id)
  return {"status": "expired_token", "error": err.code}


async def run_vat_kvittens_cron(session: AsyncSession, ctx: CronContext) -> dict[str, Any]:
  if not is_skatteverket_enabled():
    return {"message": "Skatteverket extension disabled", "processed": 0}
  try:
    locked = await _read_locked_drafts(session)
  except DBAPIError as e:
    ctx.log.error("Failed to fetch submission states", message=pg_error_message(e))  # noqa: TRY400 - the TS log.error
    raise
  if not locked:
    return {"message": "No locked drafts", "processed": 0}

  started = now_ms()
  results: list[dict[str, Any]] = []
  unchecked = _Unchecked()
  for draft in _from_random_point(locked):
    if now_ms() - started > TIME_BUDGET_MS:
      ctx.log.info("time budget reached", rows=len(results))
      break
    if not await has_capability(session, draft.company_id, CAPABILITY.skatteverket):
      continue
    try:
      outcome = await _check_draft(session, ctx, draft, unchecked)
    except SkatteverketAuthError as err:
      outcome = await _refusal(session, ctx, draft, err, unchecked)
    except Exception as err:
      await usable_again(session)
      # Into the run's report by name; the message is for whoever reads the run's own log.
      ctx.log.warning("Reconciliation failed", companyId=draft.company_id, period=draft.period, message=str(err))
      unchecked.tally(unchecked.thrown, type(err).__name__, draft.company_id)
      outcome = {"status": "error", "error": get_error_message(err)}
    results.append({"companyId": draft.company_id, "period": draft.period, **outcome})

  if unchecked.company_ids:
    # One line per run, at error level once per six hours: a declaration Skatteverket keeps refusing is in every run. The kinds
    # are in the message, which is what error tracking groups by, and never Skatteverket's text.
    report = ctx.log.error if cron_run_raises_errors(started, CRON_INTERVAL_MS) else ctx.log.warning
    report(
      f"vat kvittens: filings could not be checked at Skatteverket (kinds: {', '.join(unchecked.kinds())})",
      **unchecked.report(),
      companyIds=list(unchecked.company_ids)[:20],
    )

  counts = Counter(result["status"] for result in results)
  summary = {
    "processed": len(results),
    "signed": counts["signed"],
    "stillPending": counts["still_pending"],
    "expired": counts["expired_token"],
    "errors": counts["error"],
  }
  ctx.log.info("vat kvittens reconciliation run", **summary, stateChanged=counts["state_changed"], **unchecked.report())
  return {**summary, "results": results}
