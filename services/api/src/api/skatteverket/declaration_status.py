# ruff: noqa: E501 (the Swedish messages stay on one line, verbatim from the TS)
"""The read service for filed momsdeklarationer (src/extensions/general/skatteverket/lib/declaration-status.ts, issue #1663):
Skatteverket's /inlamnat and /beslutat views of one period. Read-only at Skatteverket; locally it writes the audit rows and, for a
declaration this app locked for signing that Skatteverket now has on file, the period's confirmed filing record (crm#1607).

Any member's active token, or the ombud grant, will do: the declaration belongs to the company. The audit rows name the caller.
Known failures are answered as {ok: False, code, http_status, error}."""

from dataclasses import dataclass
from typing import Any, Literal, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_json import json_parse
from api.integrations.context_factory import create_extension_context
from api.integrations.types import ExtensionContext
from api.skatteverket.api_client import SkvAuditTarget, SkvAuth, skv_request_with_auth, skv_unavailable_answer, skv_unreachable
from api.skatteverket.auth_error import SkatteverketAuthError
from api.skatteverket.declaration_prep import DeclarationPrepError, VatPeriodInput, resolve_redovisare, resolve_redovisningsperiod
from api.skatteverket.enabled import is_skatteverket_enabled
from api.skatteverket.error_map import skv_auth_code_to_structured
from api.skatteverket.format import VatPeriodType
from api.skatteverket.resolve_auth import NoReadAuth, resolve_read_auth
from api.skatteverket.token_store import written
from api.vat.filing_record_store import record_vat_filing_confirmed

type DeclarationView = Literal["inlamnat", "beslutat"]


class VatDeclarationStatusInput(TypedDict, total=False):
  """periodType, year and period (1-12 monthly, 1-4 quarterly, 1 yearly); `state` defaults to 'both'."""

  periodType: VatPeriodType
  year: int
  period: int
  state: Literal["submitted", "decided", "both"]


@dataclass(frozen=True, slots=True)
class ViewFailure:
  code: str
  http_status: int
  error: str

  def as_result(self) -> dict[str, Any]:
    return {"ok": False, "code": self.code, "http_status": self.http_status, "error": self.error}


@dataclass(frozen=True, slots=True)
class ViewBody:
  """`body` is None when nothing is on file for the period."""

  body: Any


async def fetch_vat_declaration_status(session: AsyncSession, user_id: str, company_id: str, input_: VatDeclarationStatusInput) -> dict[str, Any]:
  """{ok: True, redovisare, redovisningsperiod, submitted, decided}, or the failure."""
  # A direct service call bypasses the dispatcher's SKATTEVERKET_ENABLED gate.
  if not is_skatteverket_enabled():
    return ViewFailure("EXTENSION_DISABLED", 503, "Skatteverket-integrationen är inte aktiverad i denna miljö.").as_result()
  state = input_.get("state") or "both"
  ctx = create_extension_context(session, user_id, company_id, "skatteverket")
  try:
    redovisare = await resolve_redovisare(session, company_id)
  except DeclarationPrepError as e:
    return ViewFailure("VALIDATION_ERROR", 400, e.message).as_result()

  try:
    period = VatPeriodInput(input_["periodType"], input_["year"], input_["period"])
    redovisningsperiod = await resolve_redovisningsperiod(session, company_id, period)
    resolved = await resolve_read_auth(session, company_id, requires="moms_ombud", user_id=user_id)
    if isinstance(resolved, NoReadAuth):
      message = (
        "Anslutningen mot Skatteverket behöver förnyas: Skatteverkets personliga inloggning räcker i ungefär tio timmar, så detta är normalt. Be användaren ansluta igen med BankID under Inställningar → Kopplingar → Skatteverket. Bara en person kan göra det; försök inte igen förrän användaren bekräftat."
        if resolved.reason == "needs_reconsent"
        else "Inte ansluten till Skatteverket. Be användaren ansluta med BankID under Inställningar → Kopplingar → Skatteverket."
      )
      return ViewFailure("SKATTEVERKET_NOT_CONNECTED", 401, message).as_result()

    bodies: dict[DeclarationView, Any] = {"inlamnat": None, "beslutat": None}
    wanted: list[DeclarationView] = [*(["inlamnat"] if state != "decided" else []), *(["beslutat"] if state != "submitted" else [])]  # type: ignore[list-item]
    for view in wanted:
      fetched = await fetch_declaration_view(ctx, resolved.auth, view, redovisare, redovisningsperiod)
      if isinstance(fetched, ViewFailure):
        return fetched.as_result()
      bodies[view] = fetched.body
    submitted, decided = bodies["inlamnat"], bodies["beslutat"]

    if vat_declaration_on_file(submitted, decided):
      # Best effort: the answer is Skatteverket's, and the cron still reconciles a period left behind.
      try:
        await written(session, lambda: _confirm_locked_submission(ctx, redovisningsperiod))
      except Exception as err:
        ctx.log.warn("skv declaration-status: recording the confirmed filing failed", {"message": str(err)})
    return {"ok": True, "redovisare": redovisare, "redovisningsperiod": redovisningsperiod, "submitted": submitted, "decided": decided}
  except SkatteverketAuthError as err:
    mapped = skv_auth_code_to_structured(err.code)
    return ViewFailure(mapped.code, mapped.http_status, err.message).as_result()
  except Exception as err:
    if not skv_unreachable(err):
      raise
    ctx.log.warn("skv declaration-status: no answer from Skatteverket", {"cause": str(err.__cause__)})
    answer = skv_unavailable_answer()
    return ViewFailure(answer["code"], answer["httpStatus"], answer["messageSv"]).as_result()


def vat_declaration_on_file(submitted: Any, decided: Any) -> bool:
  """Whether Skatteverket has a declaration on file: one of the views answered a body. The TS truth of a JSON value, so an
  empty object counts."""
  return any(body not in (None, False, "", 0) for body in (submitted, decided))


async def _confirm_locked_submission(ctx: ExtensionContext, redovisningsperiod: str) -> None:
  """Record the filing of a declaration this app locked for signing, as the kvittens cron would up to two hours later.

  The cadence comes from the stored state, never from the caller: monthly 3, quarterly 1 and yearly can share a period and a
  confirmed record cannot be unmarked. A period filed outside this app has no locked state and is left alone. The state's flip
  to 'signed' and the mail stay with the cron."""
  raw = await ctx.settings.get(f"submission_{redovisningsperiod}")
  state = json_parse(raw) if isinstance(raw, str) else raw
  if not isinstance(state, dict) or state.get("status") != "draft_locked":
    return
  period_type = state.get("periodType")
  if period_type not in ("monthly", "quarterly", "yearly"):
    return
  try:
    year = int(state.get("year") or 0)
    period = 1 if period_type == "yearly" else int(state.get("period") or 0)
  except (TypeError, ValueError):
    return
  if year and period:
    await record_vat_filing_confirmed(ctx.session, ctx.company_id, {"periodType": period_type, "year": year, "period": period})


async def fetch_declaration_view(
  ctx: ExtensionContext, auth: SkvAuth, view: DeclarationView, redovisare: str, redovisningsperiod: str
) -> ViewBody | ViewFailure:
  """One view of a filed declaration, for the read service and the dashboard's routes alike. A 404 is a normal answer. The
  upstream body is only logged: forwarding it would leak Skatteverket system details."""
  audit = SkvAuditTarget(
    view, ctx.company_id, auth.user_id, ag_registrerad_id=redovisare, redovisningsperiod=redovisningsperiod, ok_statuses=(404,), expect_json=True
  )
  response = await skv_request_with_auth(ctx.session, auth, "GET", f"/{view}/{redovisare}/{redovisningsperiod}", audit)
  if response.status_code == 404:
    return ViewBody(None)
  text = response.text
  error = f"Skatteverket svarade med {response.status_code}."
  if response.is_success:
    try:
      return ViewBody(json_parse(response.content))
    except ValueError:
      text, error = "<2xx body was not valid JSON>", "Skatteverket svarade med ett svar som inte kunde tolkas."
  ctx.log.warn("skv declaration-status upstream error", {"view": view, "status": response.status_code, "body": text[:500]})
  return ViewFailure("SKATTEVERKET_API_ERROR", 502, error)
