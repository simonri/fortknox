"""The detection of each notice (port of src/lib/notices/categories.ts). `types` says when each is active and done.

Each detector soft-fails to None with a logged error, in a savepoint of its own: a broken health check never takes down the
page it is read for.
"""

import hashlib
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import db_message
from api.agent.notices.predicates import expiring_bank_connections_from, skv_status_needs_reconnect
from api.agent.notices.types import Notice
from api.common.format import format_currency
from api.common.logger import create_logger
from api.companies import other_account_hint
from api.events.pg_timestamptz import postgres_json_timestamptz
from api.integrations import skatteverket
from api.integrations.catalog import is_extension_enabled
from api.reconciliation.skattekonto_latest import (
  DEFAULT_SKATTEKONTO_TOLERANCE_SEK,
  SKATTEKONTO_DRIFT_TOLERANCE_KEY,
  SKATTEKONTO_EXTENSION_ID,
  SKATTEKONTO_RECONCILIATION_LATEST_KEY,
  skattekonto_unexplained_from,
)
from api.settings import settings
from api.skatteverket.session_lifetime import is_skv_session_refreshable
from api.transactions import bank_feed_switch_campaign
from api.transactions.bank_feed_switch_link import switch_deep_link

log = create_logger("notices")


async def _soft_fail[T](category: str, session: AsyncSession, company_id: UUID, detect: Callable[[], Awaitable[T | None]]) -> T | None:
  try:
    async with session.begin_nested():
      return await detect()
  except Exception as err:
    # company_id is its own field, so repeated failures can be tied to a tenant in monitoring.
    log.error(f"notice predicate failed: {category}", {"companyId": str(company_id), "reason": db_message(err)})  # noqa: TRY400 (the ported logger)
    return None


async def _rows(session: AsyncSession, sql: str, **params: Any) -> list[dict[str, Any]]:
  return [dict(row) for row in (await session.execute(text(sql), params)).mappings()]


def _bounded_discriminator(parts: Sequence[str]) -> str:
  """One part stays readable; several collapse to `<count>@<8 hex of sha256 over the sorted parts>`, so an id never grows with
  the connections and does not depend on their order."""
  if len(parts) == 1:
    return parts[0]
  return f"{len(parts)}@{hashlib.sha256(','.join(sorted(parts)).encode()).hexdigest()[:8]}"


async def detect_no_fiscal_year(session: AsyncSession, company_id: UUID) -> Notice | None:
  """no_fiscal_year. A failed count is never read as zero: telling a company with real books that it has no fiscal year would be
  worse than saying nothing."""

  async def detect() -> Notice | None:
    if await _rows(session, "SELECT 1 FROM fiscal_periods WHERE company_id = :c LIMIT 1", c=company_id):
      return None
    return {
      "id": "no_fiscal_year:0",
      "category": "no_fiscal_year",
      "severity": "warning",
      "messageKey": "no_fiscal_year",
      "actionKey": "no_fiscal_year_action",
      "actionHref": "/settings/fiscal-years",
    }

  return await _soft_fail("no_fiscal_year", session, company_id, detect)


async def detect_broken_bank_connections(session: AsyncSession, company_id: UUID) -> Notice | None:
  """bank_connection_broken: whatever the provider or aggregator. Disjoint from bank_connection_expiring by the status."""

  async def detect() -> Notice | None:
    rows = await _rows(
      session, "SELECT id, status, bank_name FROM bank_connections WHERE company_id = :c AND status IN ('expired', 'error') ORDER BY id", c=company_id
    )
    if not rows:
      return None
    notice: Notice = {
      "id": f"bank_connection_broken:{_bounded_discriminator([f'{row["id"]}={row["status"]}' for row in rows])}",
      "category": "bank_connection_broken",
      "severity": "error",
      "messageKey": "bank_broken_many",
      "messageParams": {"count": len(rows)},
      "actionKey": "bank_broken_action",
      "actionHref": "/settings/banking",
    }
    if len(rows) == 1:
      # No bank name takes the unnamed wording: a fallback word would leak Swedish into English.
      if bank_name := rows[0]["bank_name"]:
        notice["messageKey"] = "bank_broken_one"
        notice["messageParams"] = {"bank": bank_name}
      else:
        notice["messageKey"] = "bank_broken_one_unnamed"
        del notice["messageParams"]
    return notice

  return await _soft_fail("bank_connection_broken", session, company_id, detect)


async def detect_expiring_bank_connections(session: AsyncSession, company_id: UUID, now: datetime | None = None) -> Notice | None:
  """bank_connection_expiring."""

  async def detect() -> Notice | None:
    rows = await _rows(
      session,
      "SELECT id, bank_name, consent_expires FROM bank_connections WHERE company_id = :c AND status = 'active' AND consent_expires IS NOT NULL ORDER BY id",
      c=company_id,
    )
    expiring = expiring_bank_connections_from(rows, now)
    if not expiring:
      return None
    # The consent date, not days_left: the countdown ticking from 14 to 13 must not bring a dismissed notice back.
    consent = {str(row["id"]): postgres_json_timestamptz(row["consent_expires"]) for row in rows}
    one = expiring[0] if len(expiring) == 1 else None
    return {
      "id": f"bank_connection_expiring:{_bounded_discriminator([f'{c["id"]}={consent[c["id"]]}' for c in expiring])}",
      "category": "bank_connection_expiring",
      "severity": "warning",
      "messageKey": "bank_expiring_one" if one else "bank_expiring_many",
      "messageParams": {"bank": one["bank_name"], "days": one["days_left"]} if one else {"count": len(expiring)},
      "actionKey": "bank_expiring_action",
      "actionHref": "/settings/banking",
    }

  return await _soft_fail("bank_connection_expiring", session, company_id, detect)


def _deadline_param(deadline: str) -> int:
  """The deadline as an ICU date argument: midday UTC, so the day shown is the Swedish one whatever the reader's nearby zone."""
  return int(datetime.fromisoformat(f"{deadline}T12:00:00+00:00").timestamp() * 1000)


async def _read_switch_state(category: str, session: AsyncSession, company_id: UUID, now: datetime | None) -> dict[str, Any] | None:
  return await _soft_fail(category, session, company_id, lambda: bank_feed_switch_campaign.switch_state_for(session, company_id, now=now))


async def detect_bank_switch_needed(session: AsyncSession, company_id: UUID, now: datetime | None = None) -> Notice | None:
  """bank_switch_needed, over the campaign state the Att göra row and the mails read."""
  state = await _read_switch_state("bank_switch_needed", session, company_id, now)
  return bank_switch_needed_notice(state) if state else None


async def detect_bank_switch_uncovered(session: AsyncSession, company_id: UUID, now: datetime | None = None) -> Notice | None:
  """bank_switch_uncovered."""
  state = await _read_switch_state("bank_switch_uncovered", session, company_id, now)
  return bank_switch_uncovered_notice(state) if state else None


async def detect_bank_switch_notices(session: AsyncSession, company_id: UUID, now: datetime | None = None) -> list[Notice]:
  """Both switch notices from one read of the campaign state."""
  state = await _read_switch_state("bank_switch", session, company_id, now)
  if state is None:
    return []
  return [notice for notice in (bank_switch_needed_notice(state), bank_switch_uncovered_notice(state)) if notice is not None]


def bank_switch_needed_notice(state: Mapping[str, Any]) -> Notice | None:
  """One notice however many connections: a single one links straight into the switch, several to Kopplingar. Past the deadline the
  wording is the broken connection's, under an id of its own, so a dismissal before the deadline does not hide the stopped feed."""
  pending = state["pending"]
  if not pending:
    return None
  one = pending[0] if len(pending) == 1 else None
  bank_name = one["bank_name"] if one else ""
  params: dict[str, str | int] = {"deadline": _deadline_param(state["deadline"])}
  if one is None:
    params = {"count": len(pending), **params}
  elif bank_name:
    params = {"bank": bank_name, **params}
  notice: Notice = {
    "id": f"bank_switch_needed:{_bounded_discriminator([f'{p["connection_id"]}={state["deadline"]}' for p in pending])}",
    "category": "bank_switch_needed",
    "severity": "warning",
    "messageKey": "bank_switch_update_one" if one else "bank_switch_update_many",
    "messageParams": params,
    "actionKey": "bank_switch_here",
    "actionHref": switch_deep_link(one["connection_id"]) if one else "/settings/connections",
  }
  if state["passed"]:
    notice["id"] += ":stopped"
    notice["severity"] = "error"
    notice["messageKey"] = ("bank_switch_stopped_one" if bank_name else "bank_switch_stopped_one_unnamed") if one else "bank_switch_stopped_many"
    notice["actionKey"] = "bank_switch_action"
  return notice


def bank_switch_uncovered_notice(state: Mapping[str, Any]) -> Notice | None:
  """These banks' statements come in as files once Enable Banking ends, so the notice links to the import. Before the deadline it
  names the day the feed ends; past it, it says the old connection has ended, under an id of its own."""
  uncovered = state["uncovered"]
  if not uncovered:
    return None
  one = uncovered[0] if len(uncovered) == 1 else None
  passed = state["passed"]
  params: dict[str, str | int] = {}
  if one is None:
    params["count"] = len(uncovered)
  elif one["bank_name"]:
    params["bank"] = one["bank_name"]
  if not passed:
    params["deadline"] = _deadline_param(state["deadline"])
  form = ("one" if one["bank_name"] else "one_unnamed") if one else "many"
  notice: Notice = {
    "id": f"bank_switch_uncovered:{_bounded_discriminator([u['connection_id'] for u in uncovered])}{':stopped' if passed else ''}",
    "category": "bank_switch_uncovered",
    "severity": "warning",
    "messageKey": f"bank_uncovered{'_stopped' if passed else ''}_{form}",
    "actionKey": "bank_uncovered_action",
    "actionHref": "/import",
  }
  if params:
    notice["messageParams"] = params
  return notice


async def detect_skv_disconnected(session: AsyncSession, user_id: UUID, company_id: UUID, now: datetime | None = None) -> Notice | None:
  """skv_disconnected: the caller's own stored session, decided as the integration's /status route decides. The refresh token is
  only asked whether it is there."""
  at = now or datetime.now(UTC)

  async def detect() -> Notice | None:
    if settings.SKATTEVERKET_DISABLED.lower() == "true":
      return None
    rows = await _rows(
      session,
      """SELECT status, expires_at, refresh_token IS NOT NULL AS has_refresh_token, refresh_count, last_error_at
         FROM skatteverket_tokens WHERE user_id = :u AND company_id = :c""",
      u=user_id,
      c=company_id,
    )
    if not rows:
      return None
    token = rows[0]
    needs_reconsent = token["status"] == "needs_reconsent"
    can_refresh = is_skv_session_refreshable(
      expires_at=token["expires_at"], has_refresh_token=token["has_refresh_token"], refresh_count=token["refresh_count"], now=at
    )
    if not skv_status_needs_reconnect(connected=True, needs_reconsent=needs_reconsent, expired=token["expires_at"] < at, can_refresh=can_refresh):
      return None
    # Last, so the lookup only runs for a session that would nag.
    if await skatteverket.has_skatteverket_ombud_read_access(session, company_id):
      return None
    # When the error was found, or when the token expired: a new failure after a new consent is a new id.
    since = token["last_error_at"] if needs_reconsent else token["expires_at"]
    return {
      "id": f"skv_disconnected:{'needs_reconsent' if needs_reconsent else 'expired'}@{postgres_json_timestamptz(since) if since else ''}",
      "category": "skv_disconnected",
      "severity": "error",
      "messageKey": "skv_disconnected",
      "actionKey": "skv_disconnected_action",
      "actionHref": "/settings/skatteverket",
    }

  return await _soft_fail("skv_disconnected", session, company_id, detect)


async def detect_pos_connection_action(session: AsyncSession, company_id: UUID) -> Notice | None:
  """pos_connection_action. The id holds the connection ids only: health_code can change between retries of one incident."""

  async def detect() -> Notice | None:
    rows = await _rows(
      session,
      "SELECT id, venue_name FROM pos_connections WHERE company_id = :c AND status = 'active' AND health = 'action_required' ORDER BY id",
      c=company_id,
    )
    if not rows:
      return None
    return {
      "id": f"pos_connection_action:{_bounded_discriminator([str(row['id']) for row in rows])}",
      "category": "pos_connection_action",
      "severity": "error",
      "messageKey": "pos_action_one" if len(rows) == 1 else "pos_action_many",
      "messageParams": {"venue": rows[0]["venue_name"]} if len(rows) == 1 else {"count": len(rows)},
      "actionKey": "pos_action_action",
      "actionHref": "/settings/pos",
    }

  return await _soft_fail("pos_connection_action", session, company_id, detect)


async def _extension_values(session: AsyncSession, company_id: UUID, extension_id: str, keys: Sequence[str]) -> dict[str, Any]:
  rows = await _rows(
    session,
    "SELECT key, value FROM extension_data WHERE company_id = :c AND extension_id = :e AND key = ANY(:keys)",
    c=company_id,
    e=extension_id,
    keys=list(keys),
  )
  return {row["key"]: row["value"] for row in rows}


# Brand names stay untranslated; the sentence around them is localised.
_BACKUP_PROVIDERS = {"google_drive": "Google Drive", "dropbox": "Dropbox"}


def _field(value: Any, key: str) -> Any:
  return value.get(key) if isinstance(value, dict) else None


async def detect_backup_failing(session: AsyncSession, company_id: UUID) -> Notice | None:
  """backup_failing, read from the cloud backup's rows in extension_data. Several failing destinations are one notice. No
  timestamp in the id: the cron re-stamps last_auto_sync_at on every failed run, and the reap in `aggregate` lets a new failure
  after a healthy spell show again."""

  async def detect() -> Notice | None:
    if not is_extension_enabled("cloud-backup"):
      return None
    values = await _extension_values(session, company_id, "cloud-backup", [f"{p}_{kind}" for p in _BACKUP_PROVIDERS for kind in ("connection", "schedule")])
    failing: dict[str, str] = {}
    for provider in _BACKUP_PROVIDERS:
      connection = values.get(f"{provider}_connection")
      if connection is None:
        continue
      if _field(connection, "status") == "needs_reauth":
        failing[provider] = "reauth"
      elif _field(values.get(f"{provider}_schedule"), "last_auto_sync_status") == "error":
        failing[provider] = "sync_error"
    if not failing:
      return None
    return {
      "id": f"backup_failing:{','.join(sorted(f'{provider}={reason}' for provider, reason in failing.items()))}",
      "category": "backup_failing",
      "severity": "error",
      "messageKey": "backup_reauth" if set(failing.values()) == {"reauth"} else "backup_failing",
      "messageParams": {"provider": " + ".join(_BACKUP_PROVIDERS[provider] for provider in failing)},
      "actionKey": "backup_action",
      "actionHref": "/import#cloud-backup",
    }

  return await _soft_fail("backup_failing", session, company_id, detect)


async def detect_other_account_hint(session: AsyncSession, company_id: UUID, user_id: UUID) -> Notice | None:
  """other_account_hint: no state in the id, the condition holds or it does not."""

  async def detect() -> Notice | None:
    if not await other_account_hint.should_show_other_account_hint(session, user_id):
      return None
    return {
      "id": "other_account_hint",
      "category": "other_account_hint",
      "severity": "warning",
      "messageKey": "other_account_hint",
      "actionKey": "other_account_hint_action",
      # The web overrides it with a sign-out.
      "actionHref": "/login",
    }

  return await _soft_fail("other_account_hint", session, company_id, detect)


async def detect_skv_unexplained(session: AsyncSession, company_id: UUID) -> Notice | None:
  """skv_unexplained, from the summary every skattekonto sync stores. The id holds the signed whole-krona amount: öre do not bring
  a dismissed notice back, a materially different difference does."""

  async def detect() -> Notice | None:
    if not is_extension_enabled(SKATTEKONTO_EXTENSION_ID):
      return None
    values = await _extension_values(session, company_id, SKATTEKONTO_EXTENSION_ID, [SKATTEKONTO_RECONCILIATION_LATEST_KEY, SKATTEKONTO_DRIFT_TOLERANCE_KEY])
    tolerance = values.get(SKATTEKONTO_DRIFT_TOLERANCE_KEY)
    if isinstance(tolerance, bool) or not isinstance(tolerance, int | float | Decimal):
      tolerance = DEFAULT_SKATTEKONTO_TOLERANCE_SEK
    unexplained = skattekonto_unexplained_from(values.get(SKATTEKONTO_RECONCILIATION_LATEST_KEY), tolerance)
    if unexplained is None:
      return None
    # Math.round: exact halves go up.
    whole = math.floor(unexplained + Decimal("0.5"))
    return {
      "id": f"skv_unexplained:{whole:+d}",
      "category": "skv_unexplained",
      "severity": "warning",
      "messageKey": "skv_unexplained",
      "messageParams": {"amount": format_currency(unexplained, "SEK")},
      "actionKey": "skv_unexplained_action",
      "actionHref": "/reconciliation?account=skattekonto",
    }

  return await _soft_fail("skv_unexplained", session, company_id, detect)
