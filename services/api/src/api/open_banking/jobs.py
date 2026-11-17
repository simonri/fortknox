"""The Enable Banking crons (PLAN 4.5), Dramatiq actors replacing their placeholders in api.worker.cron_placeholders.

- `open_banking.health_probe` (30 4 * * *): the daily session health probe (port of
  src/app/api/extensions/enable-banking/health-probe/cron/route.ts, banking.api.01).

A session killed bank-side (several ASPSPs drop the previous AIS session when the same PSU authorizes again) used to
keep rendering as healthy until a transaction fetch failed; connections the sync cron skips and connections parked in
'pending_selection' were never checked. The probe asks Enable Banking about each session once (sessions are shared
across companies) and expires every connection on a dead one. A session a sync proved alive in the last 24 hours is
not probed.

No CRON_SECRET and no maxDuration: a run is an actor, its JSON summary the return value. Cross-company by design.
"""

import time
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.cron_context import CronContext, with_cron_context
from api.common.db import DBContext, db_context
from api.integrations.registry import extension_registry
from api.open_banking import api_client
from api.open_banking.consent_expiry_notification import send_consent_expiry_notification
from api.settings import settings
from api.worker import AsyncSessionMaker, TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger

PROBE_BUDGET_S = 280
PROVEN_ALIVE_S = 24 * 60 * 60

_IDS = bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=False)))


class ExtensionDisabled(RuntimeError):
  """The TS's 503 `{ error: 'Enable Banking extension is not enabled', code: 'EXTENSION_DISABLED' }`."""

  code = "EXTENSION_DISABLED"


def _ts(value: Any) -> float | None:
  if value is None:
    return None
  if isinstance(value, datetime):
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).timestamp()
  return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()


async def run_health_probe(session: AsyncSession, ctx: CronContext) -> dict[str, Any]:
  if not extension_registry.get("enable-banking"):
    ctx.log.warning("enable-banking extension is not enabled; cron refused")
    raise ExtensionDisabled("Enable Banking extension is not enabled")

  start = time.monotonic()
  now = time.time()
  base_url = settings.FRONTEND_BASE_URL or "http://localhost:3000"
  probe_results: list[dict[str, Any]] = []

  try:
    async with session.begin_nested():
      candidates = [
        dict(r)
        for r in (
          await session.execute(
            text("""
              SELECT id, company_id, user_id, bank_name, session_id, status, last_synced_at, last_expiry_notification_at
                FROM bank_connections
               WHERE status IN ('active', 'pending_selection') AND session_id IS NOT NULL
               ORDER BY last_synced_at ASC NULLS FIRST
               LIMIT 100
            """)
          )
        )
        .mappings()
        .all()
      ]
  except DBAPIError as e:
    ctx.log.error("failed to fetch connections for health probe", message=str(e.orig))  # noqa: TRY400 - logged as the TS log.error did
    candidates = []

  # A session a recent sync proved alive through ANY of its companies is not probed.
  proven_alive = {c["session_id"] for c in candidates if (ts := _ts(c["last_synced_at"])) is not None and now - ts < PROVEN_ALIVE_S}
  groups: dict[str, list[dict[str, Any]]] = {}
  for connection in candidates:
    if connection["session_id"] in proven_alive:
      continue
    groups.setdefault(connection["session_id"], []).append(connection)

  probed = 0
  for session_id, group in groups.items():
    if time.monotonic() - start > PROBE_BUDGET_S:
      ctx.log.info("probe budget reached", probedSoFar=probed)
      break
    try:
      probed += 1
      health = await api_client.probe_session_health(session_id)
      if health != "dead":
        continue
      group_ids = [str(c["id"]) for c in group]
      try:
        async with session.begin_nested():
          await session.execute(
            text("UPDATE bank_connections SET status = 'expired', error_message = :m WHERE id = ANY(:ids)").bindparams(_IDS),
            {"m": api_client.REAUTH_REQUIRED_MESSAGE, "ids": group_ids},
          )
      except DBAPIError as e:
        ctx.log.error("failed to mark probed-dead connections as expired", error=str(e.orig), connectionIds=group_ids)  # noqa: TRY400
        continue
      first = group[0]
      await send_consent_expiry_notification(session, first, 0, True, base_url)
      ctx.log.info("health probe found a dead session", connectionIds=group_ids, sharedAcrossCompanies=len(group) > 1, bankName=first["bank_name"])
      probe_results.extend({"connectionId": str(c["id"]), "bankName": c["bank_name"]} for c in group)
    except Exception as err:
      ctx.log.error("health probe failed for session", error=str(err), connectionIds=[str(c["id"]) for c in group], bankName=group[0]["bank_name"])  # noqa: TRY400

  summary = {"candidates": len(candidates), "sessions": len(groups), "probed": probed, "probedDead": len(probe_results)}
  ctx.log.info("bank session probe summary", **summary)
  return {**summary, "probeResults": probe_results}


async def _run(name: str, run: Any) -> dict[str, Any]:
  @with_cron_context(name)
  async def wrapped(ctx: CronContext) -> dict[str, Any]:
    with db_context(DBContext(actor_type="cron", actor_label=name)):
      async with AsyncSessionMaker() as session:
        result = await run(session, ctx)
        await session.commit()
        return result

  return await wrapped()


@actor(actor_name="open_banking.health_probe", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("30 4 * * *"))
async def open_banking_health_probe() -> None:
  await _run("cron.bank_session_probe", run_health_probe)
