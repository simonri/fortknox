"""The arbetsgivardeklaration routes under /extensions/ext/skatteverket/agi (src/extensions/general/skatteverket/index.ts)."""

import json
from collections.abc import Mapping, Sequence
from typing import Any

from fastapi.responses import JSONResponse
from sqlalchemy import text
from starlette.requests import Request
from starlette.responses import Response

from api.common.js_json import js_stringify
from api.integrations.types import ExtensionContext
from api.skatteverket.agi_client import AgiError, agi_get_kvittenser, agi_las_upp_period
from api.skatteverket.agi_kvittens_history import record_agi_kvittenser
from api.skatteverket.agi_kvittens_reconcile import (
  AgiKvittens,
  AgiOutcome,
  PendingAgiDeclaration,
  declaration_kvittens,
  newest_agi_kvittens,
  promote_agi_declaration,
)
from api.skatteverket.agi_submission_status import read_agi_submission_status
from api.skatteverket.agi_submit import AgiStepFailure, PollPatience, create_agi_signing_link, submit_agi_chain, submit_agi_underlag
from api.skatteverket.api_client import SkvAuth
from api.skatteverket.audit import SkvAuditActor
from api.skatteverket.auth_error import SkatteverketAuthError, is_apigw_client_refusal
from api.skatteverket.declaration_prep import build_agi_underlag
from api.skatteverket.route_support import json_answer, json_body_or_empty, query_param
from api.skatteverket.token_store import keep_written, written
from api.skatteverket.vat_submit import iso_now

_UNFILED_STATUSES = ("pending_signature", "generated", "exported")
"""agi_declarations statuses that do not yet carry a filing receipt."""

_KVITTENS_UNAVAILABLE_MESSAGE = "Fortknox kan just nu inte hämta kvittensen från Skatteverket. Inlämningen påverkas inte: kontrollera i Skatteverkets e-tjänst Arbetsgivardeklaration att perioden är signerad och inlämnad. Kvittensen kan hämtas hit senare."  # noqa: E501
"""What the person filing is told when the gateway refuses the kvittens read for the whole installation (#2226): the filing itself is
unaffected, and they cannot fix an API subscription."""

PANEL_PATIENCE = PollPatience(extra_polls=7, interval_seconds=1)


async def _salary_run_id(request: Request) -> str | None:
  value = (await json_body_or_empty(request)).get("salaryRunId")
  return value if isinstance(value, str) and value else None


def _missing_run() -> Response:
  return JSONResponse({"error": "Saknar parameter: salaryRunId"}, 400)


def _step_failure(failure: AgiStepFailure) -> Response:
  """One shape for the chain and both steps. Still processing is no success, so never a 2xx: the user tries again."""
  body = {"error": failure.error, "code": failure.code, **({"details": failure.details} if failure.details else {})}
  return json_answer(body, 409 if failure.http_status == 202 else failure.http_status)


async def submit_underlag(request: Request, ctx: ExtensionContext) -> Response:
  """POST /agi/submit {salaryRunId}: the first step on its own. underlag_regenerated when the stored XML was replaced first."""
  salary_run_id = await _salary_run_id(request)
  if not salary_run_id:
    return _missing_run()
  result = await submit_agi_underlag(ctx, salary_run_id, PANEL_PATIENCE)
  if isinstance(result, AgiStepFailure):
    if result.code == "SKATTEVERKET_SUBMIT_REJECTED":
      ctx.log.error("AGI underlag refused", {"status": result.http_status, "kod": result.skv_kod})
    return _step_failure(result)
  regenerated = {"underlag_regenerated": True} if result.underlag_regenerated else {}
  return json_answer({"data": {"inlamningId": result.inlamning_id, "kontrollrapport": result.kontrollrapport, **regenerated}})


async def send_for_signing(request: Request, ctx: ExtensionContext) -> Response:
  """POST /agi/send-for-signing {salaryRunId}: the whole chain, as an approved MCP submit runs it."""
  salary_run_id = await _salary_run_id(request)
  if not salary_run_id:
    return _missing_run()
  result = await submit_agi_chain(ctx, salary_run_id, PANEL_PATIENCE)
  if isinstance(result, AgiStepFailure):
    return _step_failure(result)
  regenerated = {"underlag_regenerated": True} if result.posted.underlag_regenerated else {}
  data = {"signing_url": result.link.signing_url, "tillstand": result.link.tillstand, "period": result.posted.target.period, **regenerated}
  return json_answer({"data": data})


async def create_signing_link(request: Request, ctx: ExtensionContext) -> Response:
  """POST /agi/granskningsunderlag {salaryRunId}: the second step on its own."""
  salary_run_id = await _salary_run_id(request)
  if not salary_run_id:
    return _missing_run()
  result = await create_agi_signing_link(ctx, await build_agi_underlag(ctx.session, ctx.company_id, salary_run_id))
  if isinstance(result, AgiStepFailure):
    return _step_failure(result)
  return json_answer({"data": {"link": result.signing_url, "tillstand": result.tillstand}})


def _arbetsgivare_and_period(request: Request) -> tuple[str, str] | None:
  arbetsgivare, period = query_param(request, "arbetsgivare"), query_param(request, "period")
  return (arbetsgivare, period) if arbetsgivare and period else None


def _missing_period() -> Response:
  return JSONResponse({"error": "Saknar parametrar: arbetsgivare, period"}, 400)


def _refused(refusal: AgiError) -> Response:
  kod = refusal.body.get("kod") if isinstance(refusal.body, dict) else None
  return JSONResponse({"error": refusal.error, **({"code": kod} if kod is not None else {})}, refusal.status)


async def fetch_kvittenser(request: Request, ctx: ExtensionContext) -> Response:
  """GET /agi/kvittenser?arbetsgivare&period: the period's receipts, and `declarationKvittens`, the number of the current
  declaration's own (the raw list also holds earlier filings')."""
  target = _arbetsgivare_and_period(request)
  if target is None:
    return _missing_period()
  arbetsgivare, period = target
  auth = SkvAuth("user", ctx.user_id, ctx.company_id)
  try:
    result = await agi_get_kvittenser(ctx.session, auth, arbetsgivare, period, SkvAuditActor(ctx.company_id, ctx.user_id))
  except SkatteverketAuthError as err:
    if not is_apigw_client_refusal(err):
      raise
    # The thrown message is operator guidance (#2226), nothing the person filing can act on.
    return JSONResponse({"error": _KVITTENS_UNAVAILABLE_MESSAGE, "code": "KVITTENS_UNAVAILABLE"}, 403)
  if isinstance(result, AgiError):
    return _refused(result)
  kvittenser = result.data.get("kvittenser")
  own = await _record_receipts(ctx, arbetsgivare, period, kvittenser) if newest_agi_kvittens(kvittenser) else None
  return json_answer({"data": {**result.data, "declarationKvittens": own}})


async def _record_receipts(ctx: ExtensionContext, arbetsgivare: str, period: str, kvittenser: Sequence[AgiKvittens]) -> str | None:
  """Keep every receipt listed, then move the period's declaration to its own. Answers that one's number, None while the
  declaration is not signed yet."""
  year, month = int(period[:4]), int(period[4:6])
  about = {"companyId": ctx.company_id, "period": period}
  # Recorded first: the declaration follows the newest, and a correction's must not cost the original filing its receipt.
  not_recorded = await record_agi_kvittenser(ctx.session, ctx.company_id, year, month, kvittenser, "interactive")
  if not_recorded:
    ctx.log.warn("kvittenser read but not recorded", {**about, "message": not_recorded})

  result = await ctx.session.execute(
    text("""
      SELECT id, salary_run_id, status FROM agi_declarations
      WHERE company_id = :c AND period_year = :y AND period_month = :m ORDER BY created_at DESC LIMIT 1
    """),
    {"c": ctx.company_id, "y": year, "m": month},
  )
  latest = result.mappings().first()
  run_id = str(latest["salary_run_id"]) if latest and latest["salary_run_id"] else None

  # The declaration's own receipt, never an earlier filing's of the month: the same pick the cron makes.
  own = await declaration_kvittens(ctx.session, ctx.company_id, run_id, kvittenser)
  if isinstance(own, AgiOutcome):
    ctx.log.warn("kvittenser read but the declaration's own could not be resolved", {**about, "message": own.error})
    return None
  if own is None:
    return None

  if latest and latest["status"] in _UNFILED_STATUSES:
    # Usually the first observer of the kvittens, so it takes the cron's promotion: one claim, and the side effects once.
    # No mail: the user is looking at the panel.
    declaration = PendingAgiDeclaration(str(latest["id"]), ctx.company_id, run_id, year, month)
    outcome = await promote_agi_declaration(
      ctx.session, declaration, own, reconciled_by="interactive", submitted_by=ctx.user_id, notify_user_id=None, from_statuses=_UNFILED_STATUSES
    )
    if outcome.status == "error":
      ctx.log.warn("kvittens observed but the declaration was not updated", {**about, "message": outcome.error})
  else:
    await _move_filed_period(ctx, arbetsgivare, period, own, latest, replace=not not_recorded)
  return own.get("uuidKvittens")


async def _move_filed_period(
  ctx: ExtensionContext, arbetsgivare: str, period: str, kvittens: AgiKvittens, latest: Mapping[str, Any] | None, *, replace: bool
) -> None:
  """No declaration row, or one that already carries a receipt (a correction filed on a submitted period): the period's state
  moves to the newest receipt. The row's own is replaced only once every receipt is kept (`replace`)."""
  state = {
    "status": "signed",
    "arbetsgivare": arbetsgivare,
    "period": period,
    "kvittensnummer": kvittens.get("uuidKvittens"),
    **{key: kvittens[key] for key in ("signeradAv", "signeradTid") if key in kvittens},  # type: ignore[literal-required]
    "updatedAt": iso_now(),
  }
  await ctx.settings.set(f"agi_submission_{period}", js_stringify(state))
  await keep_written(ctx.session)

  # uuidKvittens confirms that Skatteverket accepted the AGI. NULL would hide that the filing happened at all (BFNAR 2013:2 kap
  # 8, BFL 5 kap 6 §), so without signeradTid the time of this read is recorded.
  submitted_at = kvittens.get("signeradTid") or iso_now()
  if not kvittens.get("signeradTid"):
    fields = {"companyId": ctx.company_id, "period": period, "uuidKvittens": kvittens.get("uuidKvittens")}
    ctx.log.warn("kvittens missing signeradTid; using reconciliation time", fields)
  if not latest or not replace:
    return

  async def move() -> None:
    # submitted_by is who polled; the BankID signer is response_data.signeradAv, the audit record of the filing.
    response_data = {key: kvittens.get(key) for key in ("signeradAv", "signeradTid", "uuidKvittens", "arbetsgivare", "period", "underlag")}
    await ctx.session.execute(
      text("""
        UPDATE agi_declarations SET status = 'submitted', kvittensnummer = :number, submitted_at = CAST(CAST(:at AS text) AS timestamptz),
          submitted_by = :by, response_data = CAST(:data AS jsonb)
        WHERE id = :id AND company_id = :c
      """),
      {
        "number": kvittens.get("uuidKvittens"),
        "at": submitted_at,
        "by": ctx.user_id,
        "data": json.dumps(response_data),
        "id": latest["id"],
        "c": ctx.company_id,
      },
    )
    if latest["salary_run_id"]:
      await ctx.session.execute(
        text("UPDATE salary_runs SET agi_submitted_at = CAST(CAST(:at AS text) AS timestamptz) WHERE id = :run AND company_id = :c"),
        {"at": submitted_at, "run": latest["salary_run_id"], "c": ctx.company_id},
      )

  await written(ctx.session, move)


async def unlock_period(request: Request, ctx: ExtensionContext) -> Response:
  """POST /agi/lasUpp?arbetsgivare&period. Not behind the paywall. The cached state goes too: its signing link points at a
  released draft."""
  target = _arbetsgivare_and_period(request)
  if target is None:
    return _missing_period()
  result = await agi_las_upp_period(ctx.session, SkvAuth("user", ctx.user_id, ctx.company_id), *target)
  if isinstance(result, AgiError):
    return _refused(result)
  await ctx.settings.clear(f"agi_submission_{target[1]}")
  await keep_written(ctx.session)
  return json_answer({"data": result.data})


async def submission_status(request: Request, ctx: ExtensionContext | None) -> Response:
  """GET /agi/status?period: the local submission record. Never calls Skatteverket."""
  if ctx is None:
    raise RuntimeError("Skatteverket's routes run in a company context")
  period = query_param(request, "period")
  if not period:
    return JSONResponse({"error": "Saknar parameter: period"}, 400)
  cached = await ctx.settings.get(f"agi_submission_{period}")
  return json_answer({"data": await read_agi_submission_status(ctx.session, ctx.company_id, period, cached)})
