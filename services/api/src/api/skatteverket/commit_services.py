# ruff: noqa: E501 (the Swedish messages stay on one line, verbatim from the TS)
"""What runs when a staged submit_vat_declaration or submit_agi operation is approved (src/extensions/general/skatteverket/index.ts),
reached by the pending-operations dispatcher through the extension's `services`.

"Commit" runs the Skatteverket chain up to the BankID signing link and returns it: the user's signature is the filing act. A direct
service call bypasses the dispatcher's SKATTEVERKET_ENABLED gate, so each one checks it. The answer is a SkvSubmitResult
(src/lib/pending-operations/skatteverket-commit.ts): {ok: True, signing_url, ...} or {ok: False, code, http_status, recoverable,
error, details?}. `recoverable` releases the operation to be approved again; otherwise it is consumed and staged anew."""

from collections.abc import Mapping
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.integrations.context_factory import create_extension_context
from api.skatteverket.agi_submit import AgiStepFailure, submit_agi_chain
from api.skatteverket.api_client import skv_unavailable_answer, skv_unreachable
from api.skatteverket.auth_error import SkatteverketAuthError
from api.skatteverket.declaration_prep import VatPeriodInput
from api.skatteverket.enabled import is_skatteverket_enabled
from api.skatteverket.error_map import skv_auth_code_to_structured
from api.skatteverket.route_support import SERVICE_DOWN_STATUSES, skv_unexpected_failure_message
from api.skatteverket.skattekonto_booking import bokfor_skattekonto_transactions_batch
from api.skatteverket.skattekonto_link import error_text
from api.skatteverket.skattekonto_routes import MAX_BATCH_ROWS, is_voucher_series
from api.skatteverket.token_store import usable_again
from api.skatteverket.vat_refusal import SKV_SERVICE_FAILING_SV
from api.skatteverket.vat_submit import submit_vat_declaration_chain

log = create_logger("skatteverket")


def failure(code: str, http_status: int, error: str, *, recoverable: bool = False, details: dict[str, Any] | None = None) -> dict[str, Any]:
  return {
    "ok": False,
    "code": code,
    "http_status": http_status,
    "recoverable": recoverable,
    "error": error,
    **({"details": details} if details else {}),
  }


def extension_disabled() -> dict[str, Any]:
  return failure("EXTENSION_DISABLED", 503, "Skatteverket-integrationen är inte aktiverad i denna miljö.", recoverable=True)


def _unavailable(error: str | None = None, details: dict[str, Any] | None = None) -> dict[str, Any]:
  """No answer from Skatteverket, or its own 502, 503 or 504: no verdict on the declaration, so the same approval can be given
  again."""
  answer = skv_unavailable_answer()
  return failure(answer["code"], answer["httpStatus"], error or answer["messageSv"], recoverable=answer["retryable"], details=details)


def _service_error(err: Exception, company_id: str, declaration: Literal["momsdeklaration", "AGI"]) -> dict[str, Any]:
  """A thrown failure. A connection, scope or quota refusal and no answer at all are recoverable: nothing is filed before the
  BankID signature, so approving again runs the calls a new operation would run. Anything else consumes the operation."""
  if isinstance(err, SkatteverketAuthError):
    mapped = skv_auth_code_to_structured(err.code)
    return failure(mapped.code, mapped.http_status, err.message, recoverable=True)
  if skv_unreachable(err):
    log.warn(f"skatteverket did not answer the {declaration} submit", {"companyId": company_id, "cause": str(err.__cause__)})
    return _unavailable()
  # The thrown text is for the log, and this is its only record: the approver reads a sentence.
  log.error("commit service failed", err)
  return failure("SKATTEVERKET_INTERNAL_ERROR", 500, skv_unexpected_failure_message(err))


async def commit_submit_vat_declaration(session: AsyncSession, user_id: str, company_id: str, params: Mapping[str, Any]) -> dict[str, Any]:
  """Save and lock the momsdeklaration, computed again from the ledger. The staged figures were already reviewed, so there is no
  kontrollera step; the completeness verdict still judges the books as they are now."""
  if not is_skatteverket_enabled():
    return extension_disabled()
  ctx = create_extension_context(session, user_id, company_id, "skatteverket")
  try:
    period = VatPeriodInput(params["period_type"], params["year"], params["period"], params.get("fiscal_period_id"))
    result = await submit_vat_declaration_chain(ctx, period)
  except Exception as err:
    await usable_again(session)
    return _service_error(err, company_id, "momsdeklaration")
  if result["ok"]:
    fields = {key: result[key] for key in ("redovisningsperiod", "redovisare", "kontrollresultat")}
    return {"ok": True, "signing_url": result["signingUrl"], **fields}
  if result["stage"] == "completeness":
    # The reviewed figures no longer pass: the user fixes the findings and stages anew.
    details = {"completeness_checks": result.get("completenessChecks") or []}
    return failure("VAT_DECLARATION_INCOMPLETE", result["httpStatus"], result["error"], details=details)
  skv = result.get("skv") or {}
  findings = {"kontrollresultat": result["kontrollresultat"]} if result["kontrollresultat"] else {}
  details = {"stage": result["stage"], "draft_saved": result["draftSaved"], **skv, **findings}
  if skv.get("skv_status") in SERVICE_DOWN_STATUSES:
    return _unavailable(result["error"], details)
  return failure("SKATTEVERKET_SUBMIT_REJECTED", result["httpStatus"], result["error"], details=details)


_AGI_UNDERLAG_REGENERATED_NOTE = "The AGI underlag was regenerated from current data before it was posted, so it differs from the one last generated or downloaded. Ask the user to review it in Mina sidor before signing."


async def commit_submit_agi(session: AsyncSession, user_id: str, company_id: str, params: Mapping[str, Any]) -> dict[str, Any]:
  """The chain the AGI panel's one-click route runs, for an approved operation."""
  if not is_skatteverket_enabled():
    return extension_disabled()
  ctx = create_extension_context(session, user_id, company_id, "skatteverket")
  try:
    result = await submit_agi_chain(ctx, params["salary_run_id"])
  except Exception as err:
    await usable_again(session)
    return _service_error(err, company_id, "AGI")
  if isinstance(result, AgiStepFailure):
    if result.code == "SKATTEVERKET_SUBMIT_REJECTED" and result.http_status in SERVICE_DOWN_STATUSES:
      # What a gateway answers then is its own page or JSON: the approver reads our sentence, the answer goes to the log.
      fields = {"companyId": company_id, "status": result.http_status, "answer": result.error}
      log.warn("skatteverket's service was down for the AGI submit", fields)
      return _unavailable(SKV_SERVICE_FAILING_SV)
    return failure(result.code, result.http_status, result.error, recoverable=result.recoverable, details=result.details)
  target = result.posted.target
  regenerated = {"underlag_regenerated": True, "note": _AGI_UNDERLAG_REGENERATED_NOTE} if result.posted.underlag_regenerated else {}
  return {
    "ok": True,
    "signing_url": result.link.signing_url,
    "arbetsgivare": target.arbetsgivare,
    "period": target.period,
    "inlamning_id": result.posted.inlamning_id,
    "tillstand": result.link.tillstand,
    **regenerated,
  }


def _strings(value: Any) -> list[str]:
  return list(dict.fromkeys(item for item in value if isinstance(item, str) and item)) if isinstance(value, list) else []


async def commit_book_skattekonto_rows(session: AsyncSession, user_id: str, company_id: str, params: Mapping[str, Any]) -> dict[str, Any]:
  """Book the rows of an approved book_skattekonto_row(s) operation: {ok: True, results, summary}. It calls nothing at Skatteverket, but
  must not book where the web app, behind the extension's switch, could not. `allow_duplicate_ids` are the rows the reviewer approved
  booking over a guard, for the reason the operation was staged with; without one the guard stays on."""
  if not is_skatteverket_enabled():
    return extension_disabled()
  ids = _strings(params.get("ids"))
  if not 1 <= len(ids) <= MAX_BATCH_ROWS:
    return failure("INVALID_PARAMS", 400, f"ids måste vara en lista med 1-{MAX_BATCH_ROWS} transaktions-id.")
  series = params.get("voucher_series")
  try:
    async with session.begin_nested():
      result = await bokfor_skattekonto_transactions_batch(
        session,
        company_id,
        user_id,
        ids,
        allow_duplicate_ids=[row_id for row_id in _strings(params.get("allow_duplicate_ids")) if row_id in ids],
        duplicate_reason=params.get("duplicate_reason"),
        voucher_series=series if is_voucher_series(series) else None,
      )
  except Exception as err:
    # Each row answers for itself, so this is the batch: the rules or the ledger could not be read.
    log.error("commitBookSkattekontoRows failed", {"companyId": company_id, "rowCount": len(ids), "error": error_text(err)})  # noqa: TRY400 - the TS log.error
    message = "Skattekonto-raderna kunde inte bokföras. Försök igen eller kontakta support."
    return failure("SKATTEKONTO_BOOKING_FAILED", 500, message)
  return {"ok": True, **result}
