"""The VAT "skicka för signering" chain (src/extensions/general/skatteverket/lib/vat-submit.ts): (kontrollera) -> POST /utkast ->
PUT /las -> signing link.

Both filing callers go through here: the one-click route, which runs the kontrollera step first, and the commit service, whose
staged figures were already reviewed. The momsuppgift is computed again here and the completeness verdict judged on it before any
call to Skatteverket. SkatteverketAuthError propagates to the caller.

The transport audits each call as 'declaration/validate', 'declaration/draft' and 'declaration/lock'. The reset guards read
'declaration/lock' with outcome 'ok': never relabel it."""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal

import httpx

from api.common.js_json import js_stringify
from api.common.structured_errors import get_error_entry
from api.integrations.types import ExtensionContext
from api.reports import vat_close_check
from api.sie import service as sie_service
from api.skatteverket.api_client import SkvAuditTarget, SkvAuth, skv_request_with_auth
from api.skatteverket.declaration_prep import VatDeclarationPrep, VatPeriodInput, build_momsuppgift
from api.skatteverket.token_store import keep_written
from api.skatteverket.vat_refusal import VatRefusal, kontroll_errors, read_vat_refusal

type VatSubmitStage = Literal["completeness", "validation", "draft", "lock"]
"""Where the chain stopped: `completeness` is our own gate, before any call; `validation` is before any write at Skatteverket;
after `draft` retrying the whole chain is safe; `lock` leaves a saved draft, so the retry only needs the lock."""


def iso_now() -> str:
  return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def skv_user_request(
  ctx: ExtensionContext, method: str, path: str, endpoint: str, redovisare: str, redovisningsperiod: str, body: Any = None
) -> httpx.Response:
  """One call on the declaration API with the user's own token, audited under `endpoint`."""
  audit = SkvAuditTarget(endpoint, ctx.company_id, ctx.user_id, ag_registrerad_id=redovisare, redovisningsperiod=redovisningsperiod)
  return await skv_request_with_auth(ctx.session, SkvAuth("user", ctx.user_id, ctx.company_id), method, path, audit, body)


async def store_submission(
  ctx: ExtensionContext, status: Literal["draft_saved", "draft_locked"], redovisare: str, redovisningsperiod: str, period: VatPeriodInput | None, **rest: Any
) -> None:
  """The period's submission state, kept at once: Skatteverket already holds what it describes. periodType, year and period let
  the kvittens cron complete the moms deadline without reading redovisningsperiod backwards."""
  cadence = {} if period is None else {"periodType": period.period_type, "year": period.year, "period": period.period}
  state = {"status": status, "redovisare": redovisare, "redovisningsperiod": redovisningsperiod, **cadence, **rest, "updatedAt": iso_now()}
  await ctx.settings.set(f"submission_{redovisningsperiod}", js_stringify({key: value for key, value in state.items() if value is not None}))
  await keep_written(ctx.session)


def _failure(stage: VatSubmitStage, http_status: int, error: str, *, kontrollresultat: Any = None, draft_saved: bool = False, **rest: Any) -> dict[str, Any]:
  return {
    "ok": False,
    "stage": stage,
    "httpStatus": http_status,
    "error": error,
    "kontrollresultat": kontrollresultat,
    "draftSaved": draft_saved,
    **rest,
  }


def vat_declaration_incomplete_failure(checks: list[Mapping[str, Any]]) -> dict[str, Any]:
  """What every filing path answers when vat_filing_verdict blocks: the registry's sentence, with the findings."""
  entry = get_error_entry("VAT_DECLARATION_INCOMPLETE")
  if entry is None:
    raise RuntimeError("VAT_DECLARATION_INCOMPLETE is missing from the structured-errors registry")
  return _failure("completeness", 422, entry.message_sv, completenessChecks=vat_close_check.to_completeness_findings(checks))


async def prepare_vat_filing(ctx: ExtensionContext, period: VatPeriodInput) -> tuple[VatDeclarationPrep, dict[str, Any]]:
  """The figures and their completeness verdict, read under one ledger lease released before any external write: a late
  Skatteverket answer cannot turn a filing into a failure because the lease expired."""

  async def read() -> tuple[VatDeclarationPrep, dict[str, Any]]:
    prep = await build_momsuppgift(ctx.session, ctx.company_id, period)
    verdict = await vat_close_check.vat_filing_verdict(ctx.session, ctx.company_id, prep.declaration, fiscal_period_id=period.fiscal_period_id)
    return prep, verdict

  return await sie_service.with_sie_period_read(ctx.session, ctx.company_id, "vat_submission", read)


async def submit_vat_declaration_chain(ctx: ExtensionContext, period: VatPeriodInput, *, validate: bool = False) -> dict[str, Any]:
  """{ok: True, signingUrl, redovisare, redovisningsperiod, kontrollresultat}, or {ok: False, stage, httpStatus, error,
  kontrollresultat, draftSaved, completenessChecks?, skv?}. `skv` is Skatteverket's own refusal in fields."""
  prep, verdict = await prepare_vat_filing(ctx, period)
  if verdict["blocked"]:
    return vat_declaration_incomplete_failure(verdict["checks"])
  redovisare, redovisningsperiod = prep.redovisare, prep.redovisningsperiod
  target = f"{redovisare}/{redovisningsperiod}"

  async def call(method: str, action: str, endpoint: str, body: Any = None) -> httpx.Response:
    return await skv_user_request(ctx, method, f"/{action}/{target}", endpoint, redovisare, redovisningsperiod, body)

  def refused(stage: VatSubmitStage, refusal: VatRefusal) -> dict[str, Any]:
    return _failure(stage, refusal.status, refusal.message, skv=refusal.details)

  # Skatteverket checks the arithmetic without saving anything: ERROR findings stop the chain before any state exists there.
  if validate:
    answer = await call("POST", "kontrollera", "declaration/validate", prep.momsuppgift)
    if not answer.is_success:
      return refused("validation", read_vat_refusal(answer, "validate"))
    findings = answer.json().get("kontrollResultat")
    errors = len(kontroll_errors(findings))
    if errors:
      return _failure("validation", 422, f"Skatteverket hittade {errors} valideringsfel i deklarationen.", kontrollresultat=findings)

  # Overwrites any prior draft for the period, so a retry after a failure mid-chain is safe.
  draft = await call("POST", "utkast", "declaration/draft", prep.momsuppgift)
  if not draft.is_success:
    return refused("draft", read_vat_refusal(draft, "draft"))
  findings = draft.json().get("kontrollResultat")
  await store_submission(ctx, "draft_saved", redovisare, redovisningsperiod, period, kontrollresultat=findings)

  lock = await call("PUT", "las", "declaration/lock")
  if not lock.is_success:
    refusal = read_vat_refusal(lock, "lock", kontrollresultat=findings)
    message = f"Utkastet är sparat hos Skatteverket. {refusal.message}"
    return _failure("lock", refusal.status, message, kontrollresultat=findings, draft_saved=True, skv=refusal.details)
  signing_url = lock.json().get("signeringsLank")
  if not signing_url:
    message = "Skatteverket låste deklarationen men returnerade ingen signeringslänk."
    return _failure("lock", 502, message, kontrollresultat=findings, draft_saved=True)
  await store_submission(ctx, "draft_locked", redovisare, redovisningsperiod, period, signeringsLank=signing_url)

  return {"ok": True, "signingUrl": signing_url, "redovisare": redovisare, "redovisningsperiod": redovisningsperiod, "kontrollresultat": findings}
