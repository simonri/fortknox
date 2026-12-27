"""The momsdeklaration routes under /extensions/ext/skatteverket/declaration (src/extensions/general/skatteverket/index.ts)."""

import re
from typing import Any, Literal

import httpx
from fastapi.responses import JSONResponse
from starlette.requests import Request
from starlette.responses import Response

from api.common.invariants.org_number import same_org_number
from api.deadlines.complete_tax_deadline import complete_tax_deadline
from api.integrations.types import ExtensionContext
from api.reports import vat_close_check
from api.skatteverket.api_client import SkvAuditTarget, SkvAuth, skv_request_with_auth
from api.skatteverket.declaration_prep import DeclarationPrepError, VatPeriodInput, build_momsuppgift, resolve_redovisare
from api.skatteverket.declaration_status import DeclarationView, ViewFailure, fetch_declaration_view, vat_declaration_on_file
from api.skatteverket.resolve_auth import NoReadAuth, resolve_read_auth
from api.skatteverket.route_support import RedovisareNotCompanyError, json_answer, json_body, query_param, read_auth_failure_response
from api.skatteverket.submission_state import awaiting_signature_of
from api.skatteverket.token_store import keep_written
from api.skatteverket.vat_refusal import VatRefusalStep, read_vat_refusal
from api.skatteverket.vat_submit import skv_user_request, store_submission, submit_vat_declaration_chain, vat_declaration_incomplete_failure
from api.vat.filing_record import VAT_FILING_DEADLINE_TYPES
from api.vat.filing_record_store import vat_period_tax_label

_MISSING_FIELDS = "Saknar obligatoriska fält: periodType, year, period"


async def _period_of(request: Request) -> VatPeriodInput | None:
  """The period the body names, or None when a required field is missing."""
  body = await json_body(request)
  period_type, year, period = (body.get(key) for key in ("periodType", "year", "period"))
  return VatPeriodInput(period_type, year, period, body.get("fiscalPeriodId")) if period_type and year and period else None


async def _required_period_of(request: Request) -> VatPeriodInput:
  period = await _period_of(request)
  if period is None:
    raise DeclarationPrepError(_MISSING_FIELDS)
  return period


async def _target_of(request: Request, ctx: ExtensionContext) -> tuple[str, str]:
  """redovisare and redovisningsperiod of the query. The redovisare is always the company's own: a read may run on the platform's
  certificate, which Skatteverket answers for every company that appointed it, so a number taken from the URL would read another
  customer's filings. One that names another number is refused, not corrected: the page that sent it is stale."""
  named, redovisningsperiod = query_param(request, "redovisare"), query_param(request, "redovisningsperiod")
  if not named or not redovisningsperiod:
    raise DeclarationPrepError("Saknar obligatoriska parametrar: redovisare, redovisningsperiod")
  redovisare = await resolve_redovisare(ctx.session, ctx.company_id)
  if not same_org_number(named, redovisare):
    raise RedovisareNotCompanyError
  return redovisare, redovisningsperiod


def _refusal(response: httpx.Response, step: VatRefusalStep) -> Response:
  refusal = read_vat_refusal(response, step)
  return json_answer({"error": refusal.message, "skv": refusal.details}, refusal.status)


async def validate_declaration(request: Request, ctx: ExtensionContext) -> Response:
  """POST /declaration/validate: a dry run at Skatteverket's /kontrollera. Saves nothing."""
  prep = await build_momsuppgift(ctx.session, ctx.company_id, await _required_period_of(request))
  path = f"/kontrollera/{prep.redovisare}/{prep.redovisningsperiod}"
  response = await skv_user_request(ctx, "POST", path, "declaration/validate", prep.redovisare, prep.redovisningsperiod, prep.momsuppgift)
  if not response.is_success:
    ctx.log.error("VAT validate refused", {"redovisningsperiod": prep.redovisningsperiod, "status": response.status_code})
    return _refusal(response, "validate")
  return json_answer({"data": response.json()})


async def save_draft(request: Request, ctx: ExtensionContext) -> Response:
  """POST /declaration/draft: save the momsuppgift to Eget utrymme. The panel's completeness check is no gate for a caller that
  posts here directly, so the verdict is judged before anything is sent."""
  period = await _required_period_of(request)
  prep = await build_momsuppgift(ctx.session, ctx.company_id, period)
  verdict = await vat_close_check.vat_filing_verdict(ctx.session, ctx.company_id, prep.declaration, fiscal_period_id=period.fiscal_period_id)
  if verdict["blocked"]:
    refused = vat_declaration_incomplete_failure(verdict["checks"])
    body = {
      "error": refused["error"],
      "code": "VAT_DECLARATION_INCOMPLETE",
      "stage": refused["stage"],
      "completeness_checks": refused["completenessChecks"],
    }
    return json_answer(body, refused["httpStatus"])
  path = f"/utkast/{prep.redovisare}/{prep.redovisningsperiod}"
  response = await skv_user_request(ctx, "POST", path, "declaration/draft", prep.redovisare, prep.redovisningsperiod, prep.momsuppgift)
  if not response.is_success:
    ctx.log.error("VAT draft refused", {"redovisningsperiod": prep.redovisningsperiod, "status": response.status_code})
    return _refusal(response, "draft")
  data = response.json()
  await store_submission(ctx, "draft_saved", prep.redovisare, prep.redovisningsperiod, None, kontrollresultat=data.get("kontrollresultat"))
  return json_answer({"data": data})


async def read_draft(request: Request, ctx: ExtensionContext) -> Response:
  """GET /declaration/draft."""
  redovisare, period = await _target_of(request, ctx)
  audit = SkvAuditTarget("declaration/draft/read", ctx.company_id, ctx.user_id, ag_registrerad_id=redovisare, redovisningsperiod=period, ok_statuses=(404,))
  response = await skv_request_with_auth(ctx.session, SkvAuth("user", ctx.user_id, ctx.company_id), "GET", f"/utkast/{redovisare}/{period}", audit)
  if response.status_code == 404:
    return json_answer({"data": None})
  return json_answer({"data": response.json()}) if response.is_success else _refusal(response, "draft_read")


async def delete_draft(request: Request, ctx: ExtensionContext) -> Response:
  """DELETE /declaration/draft."""
  redovisare, period = await _target_of(request, ctx)
  response = await skv_user_request(ctx, "DELETE", f"/utkast/{redovisare}/{period}", "declaration/draft/delete", redovisare, period)
  if not response.is_success:
    return _refusal(response, "draft_delete")
  await ctx.settings.clear(f"submission_{period}")
  await keep_written(ctx.session)
  return json_answer({"success": True})


async def lock_draft(request: Request, ctx: ExtensionContext) -> Response:
  """PUT /declaration/lock: lock for signing; the answer carries the link the user signs at. The reset guards read
  'declaration/lock' with outcome 'ok': never relabel it."""
  redovisare, period = await _target_of(request, ctx)
  response = await skv_user_request(ctx, "PUT", f"/las/{redovisare}/{period}", "declaration/lock", redovisare, period)
  if not response.is_success:
    return _refusal(response, "lock")
  data = response.json()
  await store_submission(ctx, "draft_locked", redovisare, period, None, signeringsLank=data.get("signeringsLank"))
  return json_answer({"data": data})


async def unlock_draft(request: Request, ctx: ExtensionContext) -> Response:
  """DELETE /declaration/lock. Not behind the paywall."""
  redovisare, period = await _target_of(request, ctx)
  response = await skv_user_request(ctx, "DELETE", f"/las/{redovisare}/{period}", "declaration/unlock", redovisare, period)
  if not response.is_success:
    return _refusal(response, "unlock")
  await store_submission(ctx, "draft_saved", redovisare, period, None)
  return json_answer({"success": True})


async def awaiting_signature(request: Request, ctx: ExtensionContext | None) -> Response:
  """GET /declaration/signing: the period's locked declaration and its BankID link, from the state the lock stored. No call to
  Skatteverket: the lock may have happened elsewhere, e.g. an approved operation in /pending (crm#1478)."""
  if ctx is None:
    raise RuntimeError("Skatteverket's routes run in a company context")
  period = query_param(request, "redovisningsperiod") or ""
  if not re.fullmatch("[0-9]{6}", period):
    return JSONResponse({"error": "Ogiltig redovisningsperiod"}, 400)
  return json_answer({"data": awaiting_signature_of(await ctx.settings.get(f"submission_{period}"))})


async def submit_declaration(request: Request, ctx: ExtensionContext) -> Response:
  """POST /declaration/submit: the whole chain behind one button. A lock failure leaves the saved draft and says so
  (draft_saved), so the UI can offer a lock-only retry."""
  period = await _period_of(request)
  if period is None:
    return JSONResponse({"error": _MISSING_FIELDS}, 400)
  result = await submit_vat_declaration_chain(ctx, period, validate=True)
  if not result["ok"]:
    body: dict[str, Any] = {
      "error": result["error"],
      "stage": result["stage"],
      "draft_saved": result["draftSaved"],
      "kontrollResultat": result["kontrollresultat"],
    }
    if "completenessChecks" in result:
      body |= {"code": "VAT_DECLARATION_INCOMPLETE", "completeness_checks": result["completenessChecks"]}
    if "skv" in result:
      body["skv"] = result["skv"]
    return json_answer(body, result["httpStatus"])
  data = {
    "signeringsLank": result["signingUrl"],
    "redovisare": result["redovisare"],
    "redovisningsperiod": result["redovisningsperiod"],
    "kontrollResultat": result["kontrollresultat"],
  }
  return json_answer({"data": data})


async def _complete_vat_deadline(request: Request, ctx: ExtensionContext, new_status: Literal["submitted", "confirmed"]) -> None:
  """Complete the moms deadline of the period the optional periodType, year and period name (older clients omit them). Every moms
  deadline type is passed: the cadences' tax_period formats never overlap, so the label alone picks the row."""
  period_type = query_param(request, "periodType")
  try:
    year, period = (int(query_param(request, name) or 0) for name in ("year", "period"))
  except ValueError:
    return
  if period_type not in ("monthly", "quarterly", "yearly") or not year or not period:
    return
  label = await vat_period_tax_label(ctx.session, ctx.company_id, {"periodType": period_type, "year": year, "period": period})
  await complete_tax_deadline(ctx.session, ctx.company_id, VAT_FILING_DEADLINE_TYPES, label, new_status)


async def _read_view(request: Request, ctx: ExtensionContext, view: DeclarationView, completes_as: Literal["submitted", "confirmed"]) -> Response:
  """A filed view, on any member's token or the moms_ombud grant: a check after signing should outlive the user's session. A body
  means the period is filed (or decided), so its deadline is completed."""
  redovisare, period = await _target_of(request, ctx)
  resolved = await resolve_read_auth(ctx.session, ctx.company_id, requires="moms_ombud", user_id=ctx.user_id)
  if isinstance(resolved, NoReadAuth):
    return read_auth_failure_response(resolved)
  fetched = await fetch_declaration_view(ctx, resolved.auth, view, redovisare, period)
  if isinstance(fetched, ViewFailure):
    return JSONResponse({"error": fetched.error, "code": fetched.code}, fetched.http_status)
  if vat_declaration_on_file(fetched.body, None):
    await _complete_vat_deadline(request, ctx, completes_as)
  return json_answer({"data": fetched.body})


async def submitted_declaration(request: Request, ctx: ExtensionContext) -> Response:
  """GET /declaration/submitted."""
  return await _read_view(request, ctx, "inlamnat", "submitted")


async def decided_declaration(request: Request, ctx: ExtensionContext) -> Response:
  """GET /declaration/decided."""
  return await _read_view(request, ctx, "beslutat", "confirmed")
