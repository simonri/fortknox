"""The AGI kvittens cron (src/app/api/extensions/skatteverket/agi/kvittenser/cron/route.ts), every 15 minutes.

The user signs the AGI in Mina Sidor. Without this run salary_runs.agi_submitted_at would be stamped only when they come back
to the panel, and the behandlingshistorik would be out of step with the filing (BFNAR 2013:2 kap 8, BFL 5 kap 5 §). Every
pending_signature declaration is asked about on a member's own token, and promoted when its kvittens exists. A declaration that
fails is logged and passed over: one expired token does not stop the other companies."""

import time
from collections import Counter
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.common.cron_context import CronContext
from api.common.error_messages import get_error_message
from api.companies.capabilities import has_capability
from api.companies.entitlement_keys import CAPABILITY
from api.skatteverket.agi_kvittens_reconcile import GatewayRefused, PendingAgiDeclaration, SkvGatewayRoute, reconcile_agi_declaration
from api.skatteverket.auth_error import SkatteverketAuthError
from api.skatteverket.cron_error_slot import cron_run_raises_errors
from api.skatteverket.enabled import is_skatteverket_enabled
from api.skatteverket.token_store import RECONSENT_ERROR_CODES, mark_needs_reconsent, usable_again

PENDING_BATCH = 100
# The slowest declaration is a token refresh (10 s), a second look at the token after a refresh race (1 s), the call (15 s) and a
# handful of writes: started at 30 s it still ends inside a minute.
TIME_BUDGET_MS = 30_000
CRON_INTERVAL_MS = 15 * 60 * 1000


def now_ms() -> float:
  return time.time() * 1000


async def _read_pending(session: AsyncSession, pivot: str) -> list[PendingAgiDeclaration]:
  """The batch from a random point in id order, wrapping round to the start. Oldest first, a hundred declarations nobody signs
  would keep every newer one from ever being asked about; ids are random, so each has the same chance in every run."""
  async with session.begin_nested():
    result = await session.execute(
      text("""
        SELECT id, company_id, salary_run_id, period_year, period_month FROM agi_declarations
        WHERE status = 'pending_signature' ORDER BY (id > :pivot) DESC, id LIMIT :batch
      """),
      {"pivot": pivot, "batch": PENDING_BATCH},
    )
    return [
      PendingAgiDeclaration(str(row.id), str(row.company_id), str(row.salary_run_id) if row.salary_run_id else None, row.period_year, row.period_month)
      for row in result
    ]


def failure_kinds(failures: list[dict[str, Any]]) -> dict[str, int]:
  """What could not be done, by Skatteverket's HTTP status or error code."""
  return dict(Counter(f"http_{failure['httpStatus']}" if "httpStatus" in failure else failure["code"] for failure in failures))


async def run_agi_kvittens_cron(session: AsyncSession, ctx: CronContext) -> dict[str, Any]:
  if not is_skatteverket_enabled():
    return {"message": "Skatteverket extension disabled", "processed": 0}
  try:
    pending = await _read_pending(session, str(uuid4()))
  except DBAPIError as e:
    ctx.log.error("Failed to fetch pending declarations", message=pg_error_message(e), code=pg_error_code(e))  # noqa: TRY400 - the TS log.error
    raise
  if not pending:
    return {"message": "No pending signatures", "processed": 0}

  started = now_ms()
  # No company id in the results: the declaration id finds the row.
  results: list[dict[str, Any]] = []
  # What could not be reconciled, reported once after the loop with an HTTP status or an error code, never the error text: for a
  # refused read that is Skatteverket's, which for an enskild firma can carry a personnummer.
  unreconciled: list[dict[str, Any]] = []
  # Per gateway client: a refusal of this installation's says nothing about the companies behind the connector's.
  refused_routes: set[SkvGatewayRoute] = set()

  for decl in pending:
    if now_ms() - started > TIME_BUDGET_MS:
      ctx.log.info("time budget reached", declarations=len(results))
      break
    if not await has_capability(session, decl.company_id, CAPABILITY.skatteverket):
      ctx.log.info("skip: capability not entitled", companyId=decl.company_id)
      continue

    entry: dict[str, Any] = {"declarationId": decl.id, "period": decl.period}
    ids = {"declarationId": decl.id, "companyId": decl.company_id}
    try:
      outcome = await reconcile_agi_declaration(session, decl, reconciled_by="cron", refused_routes=refused_routes)
      results.append({**entry, "status": outcome.status, **({"error": outcome.error} if outcome.error is not None else {})})
      if isinstance(outcome, GatewayRefused):
        if outcome.asked:
          refused_routes.add(outcome.route)
          # A warning once per run: the APIGW client has no subscription to the AGI hantera API, which no retry, reconnect
          # or code change clears. The declarations stay pending and heal on the first run after it exists.
          ctx.log.warning(
            "Skatteverket gateway refuses the APIGW client for AGI kvittens reads; no further calls this run",
            issue="#2226",
            route=outcome.route,
            pending=len(pending),
          )
      elif outcome.status == "error":
        unreconciled.append({**ids, "httpStatus": outcome.http_status} if outcome.http_status is not None else {**ids, "code": "recording_failed"})
    except Exception as err:
      await usable_again(session)
      if isinstance(err, SkatteverketAuthError):
        if err.code in RECONSENT_ERROR_CODES:
          # The flag lands on the token the verdict is about, and only while it is still that token.
          if err.token_row:
            await mark_needs_reconsent(session, err.token_row.user_id, decl.company_id, err.code, err.token_row.version)
          results.append({**entry, "status": "expired_token", "error": err.code})
          continue
        if err.code in ("TOKEN_REVOKED", "NOT_CONNECTED"):
          # The row is gone, removed or being replaced by another job's refresh: the next run reads it as it is.
          results.append({**entry, "status": "expired_token", "error": err.code})
          continue
      ctx.log.warning("Reconciliation failed", **ids, period=decl.period, message=str(err))
      code = err.code if isinstance(err, SkatteverketAuthError) else type(err).__name__
      unreconciled.append({**ids, "code": code})
      # An access denial keeps its code: get_error_message would answer the generic sentence for the gateway's wording.
      results.append({**entry, "status": "error", "error": code if code == "ACCESS_DENIED" else get_error_message(err)})

  counts = Counter(result["status"] for result in results)
  kinds = failure_kinds(unreconciled)
  if unreconciled:
    # One line per run, at error level once per six hours. The kinds are in the message, which is what error tracking groups by.
    report = ctx.log.error if cron_run_raises_errors(started, CRON_INTERVAL_MS) else ctx.log.warning
    report(
      f"agi kvittens: declarations could not be reconciled (kinds: {', '.join(sorted(kinds))})",
      count=len(unreconciled),
      failureKinds=kinds,
      declarations=unreconciled[:20],
    )

  summary = {
    "processed": len(results),
    "signed": counts["signed"],
    "stillPending": counts["still_pending"],
    "alreadyClaimed": counts["already_claimed"],
    "expired": counts["expired_token"],
    "errors": counts["error"],
    "gatewayRefused": bool(refused_routes),
  }
  # no_token and expired_token are counted, not raised: a BankID session lasts 65 minutes and only its user can renew it.
  ctx.log.info("agi kvittens reconciliation run", **summary, noToken=counts["no_token"], failureKinds=kinds)
  return {**summary, "results": results}
