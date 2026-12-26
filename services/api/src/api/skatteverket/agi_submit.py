"""The AGI "skicka för signering" chain (src/extensions/general/skatteverket/lib/agi-submit.ts): POST /underlag -> poll
kontrollresultat -> skapaGranskningsunderlag -> the Mina Sidor signing link. Two steps, so the one-click route, the MCP approval
and the panel's recovery buttons run the same code; every status flip names the salary run, since a correction run shares the period.

Nothing here files the AGI: that is the user's BankID signature after the lock. SkatteverketAuthError propagates."""

import asyncio
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text

from api.common.js_json import js_stringify
from api.integrations.types import ExtensionContext
from api.skatteverket.agi_client import AgiError, AgiScope, agi_get_kontrollresultat, agi_post_underlag, agi_skapa_granskningsunderlag
from api.skatteverket.agi_kontrollrapport import first_agi_kontroll_message, summarize_agi_kontrollrapport
from api.skatteverket.api_client import SkvAuth
from api.skatteverket.declaration_prep import AgiRefreshFailure, AgiUnderlagPrep, build_agi_underlag, refresh_agi_underlag
from api.skatteverket.token_store import written
from api.skatteverket.vat_submit import iso_now


@dataclass(frozen=True, slots=True)
class AgiStepFailure:
  """`recoverable`: nothing is wrong with the declaration, try again shortly. `skv_kod` is Skatteverket's felkod, for the log."""

  code: str
  http_status: int
  recoverable: bool
  error: str
  details: dict[str, Any] | None = None
  skv_kod: Any = None


@dataclass(frozen=True, slots=True)
class AgiUnderlagPosted:
  """`underlag_regenerated`: the stored XML was replaced before the POST, so the figures differ from the underlag last seen."""

  target: AgiUnderlagPrep
  inlamning_id: int
  kontrollrapport: dict[str, Any] | None
  underlag_regenerated: bool


@dataclass(frozen=True, slots=True)
class AgiSigningLink:
  signing_url: str
  tillstand: str


@dataclass(frozen=True, slots=True)
class AgiSentForSigning:
  posted: AgiUnderlagPosted
  link: AgiSigningLink


@dataclass(frozen=True, slots=True)
class PollPatience:
  """Kontrollresultat reads after the first one; Skatteverket is usually sub-second."""

  extra_polls: int = 2
  interval_seconds: float = 0.75


def _refused(refusal: AgiError) -> AgiStepFailure:
  kod = refusal.body.get("kod") if isinstance(refusal.body, dict) else None
  return AgiStepFailure("SKATTEVERKET_SUBMIT_REJECTED", refusal.status, False, refusal.error, skv_kod=kod)


async def _store_state(ctx: ExtensionContext, target: AgiUnderlagPrep, status: str, **rest: Any) -> None:
  state = {"status": status, "arbetsgivare": target.arbetsgivare, "period": target.period, **rest, "updatedAt": iso_now()}
  await written(ctx.session, lambda: ctx.settings.set(f"agi_submission_{target.period}", js_stringify(state)))


async def _flip_run_declaration(ctx: ExtensionContext, target: AgiUnderlagPrep, status: str, from_statuses: Sequence[str]) -> None:
  """Flip the run's own declaration, only out of the given statuses."""

  async def flip() -> None:
    await ctx.session.execute(
      text("""
        UPDATE agi_declarations SET status = :status
        WHERE company_id = :c AND salary_run_id = :run AND period_year = :y AND period_month = :m AND status = ANY(CAST(:from AS text[]))
      """),
      {
        "status": status,
        "c": ctx.company_id,
        "run": target.salary_run_id,
        "y": target.period_year,
        "m": target.period_month,
        "from": list(from_statuses),
      },
    )

  await written(ctx.session, flip)


async def submit_agi_underlag(ctx: ExtensionContext, salary_run_id: str, patience: PollPatience | None = None) -> AgiUnderlagPosted | AgiStepFailure:
  """Step 1: bring the run's underlag up to date, POST it and poll kontrollresultat until it settles. A refusal at kontroll
  marks the run's declaration rejected and carries Skatteverket's kontrollsvar."""
  patience = patience or PollPatience()
  session, auth = ctx.session, SkvAuth("user", ctx.user_id, ctx.company_id)
  refreshed = await refresh_agi_underlag(session, ctx.company_id, ctx.user_id, salary_run_id)
  if isinstance(refreshed, AgiRefreshFailure):
    # Nothing is posted, and never the stale stored XML in its place.
    return AgiStepFailure(refreshed.code, refreshed.http_status, False, refreshed.error, refreshed.details)
  target = await build_agi_underlag(session, ctx.company_id, salary_run_id)
  scope = AgiScope(target.arbetsgivare, target.period)

  submitted = await agi_post_underlag(session, auth, target.xml, scope)
  if isinstance(submitted, AgiError):
    return _refused(submitted)
  inlamning_id = submitted.data["inlamningId"]
  await _store_state(ctx, target, "underlag_submitted", salaryRunId=salary_run_id, inlamningId=inlamning_id)

  kontroll = await agi_get_kontrollresultat(session, auth, inlamning_id, scope)
  for _ in range(patience.extra_polls):
    if isinstance(kontroll, AgiError) or kontroll.data["status"] != "PROCESSING":
      break
    await asyncio.sleep(patience.interval_seconds)
    kontroll = await agi_get_kontrollresultat(session, auth, inlamning_id, scope)
  if isinstance(kontroll, AgiError):
    return AgiStepFailure("SKATTEVERKET_SUBMIT_REJECTED", kontroll.status, False, kontroll.error)

  status = kontroll.data["status"]
  if status == "PROCESSING":
    message = "Skatteverket bearbetar fortfarande AGI-underlaget. Försök igen om en stund."
    return AgiStepFailure("SKATTEVERKET_PROCESSING", 202, True, message)
  kontrollrapport = summarize_agi_kontrollrapport(kontroll.data)
  if status in ("DONE_REJECTED", "DONE_FAILED"):
    # Nothing landed in Eget utrymme: neither the declaration nor the period record may still say the underlag was submitted.
    await _flip_run_declaration(ctx, target, "rejected", ("generated", "pending_signature", "exported"))
    first_error = first_agi_kontroll_message(kontrollrapport)
    await _store_state(ctx, target, "underlag_rejected", salaryRunId=salary_run_id, inlamningId=inlamning_id, meddelande=first_error)
    cause = f": {re.sub(r'[.\s]+$', '', first_error)}" if first_error else ""
    return AgiStepFailure(
      "AGI_KONTROLL_REJECTED",
      422,
      False,
      f"Skatteverket avvisade AGI-underlaget vid kontroll{cause}. Åtgärda felen och generera om AGI:n.",
      {"kontrollrapport": kontrollrapport or {"kontrollresultat_status": status}},
    )
  return AgiUnderlagPosted(target, inlamning_id, kontrollrapport, refreshed.outcome == "replaced")


async def create_agi_signing_link(ctx: ExtensionContext, target: AgiUnderlagPrep) -> AgiSigningLink | AgiStepFailure:
  """Step 2: the signing link with the period locked. Flips the run's declaration to pending_signature once Skatteverket holds a
  signable draft; keyed on tillstand alone, never on the HTTP status."""
  auth = SkvAuth("user", ctx.user_id, ctx.company_id)
  gransk = await agi_skapa_granskningsunderlag(ctx.session, auth, target.arbetsgivare, target.period)
  if isinstance(gransk, AgiError):
    return _refused(gransk)
  tillstand, message = gransk.data.get("tillstand"), gransk.data.get("meddelande")
  can_sign = tillstand in ("LOCKED_FOR_SIGNING", "UNLOCKED")
  link = gransk.data.get("link")
  await _store_state(ctx, target, "awaiting_signing" if can_sign else "underlag_rejected", signeringslank=link, tillstand=tillstand, meddelande=message)
  if tillstand == "INCORRECT_DATA":
    error = message or "Skatteverket avvisade granskningsunderlaget. Åtgärda felen och generera om AGI:n."
    return AgiStepFailure("AGI_GRANSKNING_INCORRECT", 422, False, error)
  if not can_sign:
    error = message or "Skatteverket bearbetar fortfarande underlaget. Försök igen om en stund."
    return AgiStepFailure("SKATTEVERKET_PROCESSING", 202, True, error)
  await _flip_run_declaration(ctx, target, "pending_signature", ("generated", "rejected"))
  return AgiSigningLink(link, tillstand)


async def submit_agi_chain(ctx: ExtensionContext, salary_run_id: str, patience: PollPatience | None = None) -> AgiSentForSigning | AgiStepFailure:
  """Both steps in order: what "Skicka för signering" and an MCP approval run."""
  posted = await submit_agi_underlag(ctx, salary_run_id, patience)
  if isinstance(posted, AgiStepFailure):
    return posted
  link = await create_agi_signing_link(ctx, posted.target)
  return link if isinstance(link, AgiStepFailure) else AgiSentForSigning(posted, link)
