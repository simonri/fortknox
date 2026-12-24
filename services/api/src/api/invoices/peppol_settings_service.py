"""src/lib/invoices/peppol-settings-service.ts (invoicing.api.10): the company side of Peppol, its receiving
registration (a participant id published at the access point) and its request for Peppol access.

One implementation behind the dashboard routes (GET/POST /settings/peppol, POST /settings/peppol/access, the
companies package) and the operations peppol.get-registration, peppol.register and peppol.request-access. The
registration rules themselves (stale pending rows, the receiving cap, the transport verdicts) stay in
api.invoices.peppol_registration; this module adds the gates in front of them in the order the dashboard has always
applied. Dry runs read and never touch the network: no pending row, no call to the access point, no operator mail.

The configured transport is resolved through api.invoices.service.resolve_peppol_transport (the seam the settings
routes and their tests use); Accounted's service-role client is the request session.
"""

import html
from typing import Annotated, Any

from pydantic import Field
from sqlalchemy.exc import DBAPIError

from api.agent import service as agent_service
from api.bookkeeping.rows import pg_error_message
from api.common import support
from api.common.zod import OMIT, ZBool, ZodModel, ZString, js_trim, max_len, trim
from api.companies import service as companies_service
from api.invoices import peppol_access, peppol_registration
from api.invoices.peppol_transport import PeppolTransport, get_peppol_transport_availability
from api.invoices.rows import select_one
from api.invoices.service import OperationOutcome, PeppolOperationContext
from api.mailer import service as mailer_service
from api.onboarding import service as onboarding_service

_PARTICIPANT_COLUMNS = "org_number, company_name, vat_number, city, country, entity_type"


def _resolve_transport() -> PeppolTransport | None:
  from api.invoices import service as invoices_service

  return invoices_service.resolve_peppol_transport()


async def _read_participant_settings(ctx: PeppolOperationContext) -> dict[str, Any] | None:
  """The company_settings columns a participant is derived from. A failed read raises: it is a server error, never
  "no organisation number", which would hide the receiving offer from an eligible company."""
  try:
    async with ctx.session.begin_nested():
      return await select_one(
        ctx.session, f"SELECT {_PARTICIPANT_COLUMNS} FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(ctx.company_id)}
      )
  except DBAPIError as e:
    raise RuntimeError(f"Failed to read company settings: {pg_error_message(e)}") from e


def _eligibility(value: peppol_registration.PeppolParticipantEligibility) -> dict[str, Any]:
  return {"ok": value.ok, "code": value.code}


# ── Registration status ────────────────────────────────────────────────────────────────────────────────────────────


async def get_peppol_registration_status(ctx: PeppolOperationContext) -> OperationOutcome:
  """Receiving status for the company. Success data: {transport, receiving_supported, access, participant,
  registration (the full row or None)}."""
  availability = get_peppol_transport_availability()
  transport = _resolve_transport()
  try:
    registration = await peppol_registration.get_peppol_registration(ctx.session, ctx.company_id, transport.provider) if transport else None
    # Eligibility is answered up front so a company that cannot be a participant (personnummer, missing org number)
    # sees why instead of an access request it could never use.
    settings = await _read_participant_settings(ctx)
    participant = (
      _eligibility(peppol_registration.describe_peppol_participant_eligibility(settings))
      if settings
      else {"ok": False, "code": "PEPPOL_REGISTRATION_ORG_NUMBER_REQUIRED"}
    )
    access = await peppol_access.get_peppol_access_summary(ctx.session, ctx.company_id)
    return OperationOutcome(
      ok=True,
      data={
        "transport": availability,
        "receiving_supported": transport is not None and getattr(transport, "register_recipient", None) is not None,
        "access": access,
        "participant": participant,
        "registration": registration,
      },
    )
  except Exception as err:
    return OperationOutcome(ok=False, code="INTERNAL_ERROR", error=err)


# ── Register ───────────────────────────────────────────────────────────────────────────────────────────────────────


async def register_peppol_participant(ctx: PeppolOperationContext, *, dry_run: bool = False, require_admin: bool = False) -> OperationOutcome:
  """Publish the company's participant id (0007 + organisation number) at the access point so other parties can send
  it e-invoices. `require_admin` reserves it for owners and admins: the v1 and MCP doors set it (publishing the
  company in the Peppol directory is a company-level decision on a service-role door); the dashboard keeps its
  member-level gate for now. Success data: {registration}; a transport verdict fails with code
  PEPPOL_REGISTRATION_REJECTED | PEPPOL_REGISTRATION_FAILED and details {reason, code}."""
  if require_admin:
    denied = await agent_service.require_company_admin(
      ctx.session, ctx.user_id, ctx.company_id, "Bara ägare och administratörer kan registrera bolaget för Peppol-mottagning."
    )
    if denied:
      return denied

  transport = _resolve_transport()
  if transport is None:
    return OperationOutcome(ok=False, code="PEPPOL_TRANSPORT_UNAVAILABLE")
  if await onboarding_service.is_sandbox_company(ctx.session, ctx.company_id):
    return OperationOutcome(ok=False, code="PEPPOL_SANDBOX_NOT_ALLOWED")

  # Receiving consumes a contracted tenant slot: operators grant it per company.
  access = await peppol_access.get_peppol_access(ctx.session, ctx.company_id)
  if not access or access.get("status") != "enabled":
    return OperationOutcome(ok=False, code="PEPPOL_ACCESS_REQUIRED")
  if not access.get("receive_enabled"):
    return OperationOutcome(ok=False, code="PEPPOL_RECEIVING_NOT_ENABLED")

  try:
    settings = await _read_participant_settings(ctx)
  except RuntimeError:
    settings = None
  if not settings:
    return OperationOutcome(ok=False, code="INVOICE_SEND_COMPANY_SETTINGS_MISSING")

  try:
    if dry_run:
      return await _preview_registration(ctx, transport, settings)

    result = await peppol_registration.register_company_for_peppol_receiving(ctx.session, ctx.company_id, ctx.user_id, transport, settings)
    if not result.ok:
      if result.reason is not None:
        # A transport verdict: the hosted detail and code travel in details.
        return OperationOutcome(ok=False, code=result.code, details={"reason": result.detail, "code": result.reason})
      return OperationOutcome(ok=False, code=result.code)
    return OperationOutcome(ok=True, created=True, data={"registration": result.registration})
  except Exception as err:
    return OperationOutcome(ok=False, code="INTERNAL_ERROR", error=err)


async def _preview_registration(ctx: PeppolOperationContext, transport: PeppolTransport, settings: dict[str, Any]) -> OperationOutcome:
  """What a registration would do, as reads: the same refusals the commit answers before its network call."""
  if getattr(transport, "register_recipient", None) is None:
    return OperationOutcome(ok=False, code="PEPPOL_RECEIVING_UNSUPPORTED")
  prepared = peppol_registration.prepare_peppol_participant(settings)
  if not prepared.ok or prepared.participant is None or prepared.business_card is None:
    return OperationOutcome(ok=False, code=prepared.code)

  existing = await peppol_registration.get_peppol_registration(ctx.session, ctx.company_id, transport.provider)
  live = existing if existing and existing["status"] in ("pending", "registered") else None
  stale = live is not None and peppol_registration.is_stale_peppol_pending(live)
  if live is None or stale:
    cap = peppol_registration.get_peppol_receiving_cap()
    if cap is not None:
      live_count = await peppol_registration.count_live_peppol_registrations(ctx.session, transport.provider)
      if live_count - (1 if stale else 0) >= cap:
        return OperationOutcome(ok=False, code="PEPPOL_REGISTRATION_CAP_REACHED")
  card = prepared.business_card
  return OperationOutcome(
    ok=True,
    dry_run=True,
    preview={
      "participant": {"scheme": prepared.participant.scheme, "identifier": prepared.participant.identifier},
      "participant_id": f"{prepared.participant.scheme}:{prepared.participant.identifier}",
      "business_card": {
        "companyName": card.company_name,
        "countryCode": card.country_code,
        **({"geographicalInformation": card.geographical_information} if card.geographical_information is not None else {}),
        **({"vatNumber": card.vat_number} if card.vat_number is not None else {}),
        **({"orgNumber": card.org_number} if card.org_number is not None else {}),
      },
      "document_types": [d.document_type_id for d in peppol_registration.PEPPOL_RECEIVING_DOCUMENT_TYPES],
      "transport_provider": transport.provider,
      "existing_registration_status": existing["status"] if existing else None,
      "action": "republish" if live is not None and not stale else ("retry_stale_attempt" if stale else "register"),
      # Publishing at the access point is a network call: commit only.
      "network_call": "on_commit",
    },
  )


# ── Access request ─────────────────────────────────────────────────────────────────────────────────────────────────


class PeppolAccessRequestSchema(ZodModel):
  """The access request body, shared by the dashboard route and the operation."""

  note: Annotated[ZString, trim(), max_len(1800)] = Field(OMIT, description="Free text for the operators (what the company needs Peppol for).")
  # The company also wants to receive (one of the contracted tenant slots).
  wants_receiving: ZBool = Field(OMIT, description="True when the company also wants to receive e-invoices (a receiving slot).")


def _escape_html(value: str) -> str:
  return html.escape(value, quote=False).replace('"', "&quot;")


async def request_peppol_access_for_company(
  ctx: PeppolOperationContext, body: PeppolAccessRequestSchema, *, requester_email: str | None = None, dry_run: bool = False
) -> OperationOutcome:
  """The company asks the operators for Peppol access: writes the request row (nobody can grant themselves anything)
  and tells the operators by e-mail. The e-mail is best-effort: the row is the source of truth and the operators'
  script lists open requests. `requester_email` is the reply-to address when the door knows it.

  Sending and receiving both identify the company by its 0007 participant id, so a company that cannot be one (a
  personnummer, no org number, no name) is refused with the eligibility code instead of a request nobody could grant.
  Success data: {access, created}."""
  wants_receiving = body.wants_receiving is True
  user_note = (js_trim(body.note) if body.note is not None else "") or None
  # The receiving wish travels in the request note so the operators see it in `access.ts list` and in the mail, and
  # grant it with --receive.
  note = " ".join(part for part in ("[vill ta emot e-fakturor]" if wants_receiving else None, user_note) if part) or None

  if await onboarding_service.is_sandbox_company(ctx.session, ctx.company_id):
    return OperationOutcome(ok=False, code="PEPPOL_SANDBOX_NOT_ALLOWED")

  try:
    company = await _read_participant_settings(ctx)
    if not company:
      return OperationOutcome(ok=False, code="PEPPOL_REGISTRATION_ORG_NUMBER_REQUIRED")
    eligibility = peppol_registration.describe_peppol_participant_eligibility(company)
    if not eligibility.ok:
      return OperationOutcome(ok=False, code=eligibility.code)

    if dry_run:
      existing = await peppol_access.get_peppol_access(ctx.session, ctx.company_id)
      status = existing.get("status") if existing else None
      if status == "enabled":
        return OperationOutcome(ok=False, code="PEPPOL_ACCESS_ALREADY_ENABLED")
      if status == "disabled":
        return OperationOutcome(ok=False, code="PEPPOL_ACCESS_DISABLED")
      return OperationOutcome(
        ok=True,
        dry_run=True,
        preview={
          "current_status": status or "none",
          "would_create_request": status != "requested",
          "wants_receiving": wants_receiving,
          "note": note,
          # The operators are told by e-mail on commit, and only for a new request.
          "notifies_operators": status != "requested",
        },
      )

    result = await peppol_access.request_peppol_access(ctx.session, ctx.company_id, ctx.user_id, note, wants_receiving=wants_receiving)
    if not result["ok"]:
      return OperationOutcome(ok=False, code=result["code"])
    if result["created"]:
      await _notify_operators(ctx, company=company, note=note, wants_receiving=wants_receiving, requester_email=requester_email)

    summary = await peppol_access.get_peppol_access_summary(ctx.session, ctx.company_id)
    return OperationOutcome(ok=True, created=result["created"], data={"access": summary, "created": result["created"]})
  except Exception as err:
    return OperationOutcome(ok=False, code="INTERNAL_ERROR", error=err)


async def _notify_operators(
  ctx: PeppolOperationContext, *, company: dict[str, Any], note: str | None, wants_receiving: bool, requester_email: str | None
) -> None:
  company_id, user_id, log = ctx.company_id, ctx.user_id, ctx.log
  email_service = mailer_service.get_email_service()
  if not email_service.is_configured():
    log.warning("peppol access request: e-mail service not configured, request recorded only", companyId=str(company_id))
    return
  company_name = company.get("company_name") or "okänt bolag"
  org_number = company.get("org_number") or "saknas"
  requester = requester_email or ""
  receive = " --receive" if wants_receiving else ""
  enable_command = f"npx tsx --env-file=.env.local scripts/peppol/access.ts enable {company_id} --max-sends 10{receive}"
  html_body = "\n".join(
    [
      f"<p><strong>Bolag:</strong> {_escape_html(company_name)} ({_escape_html(org_number)})</p>",
      f"<p><strong>Company ID:</strong> {company_id}</p>",
      f"<p><strong>Begärd av:</strong> {_escape_html(requester)} ({user_id})</p>",
      f"<hr /><p>{_escape_html(note).replace(chr(10), '<br />')}</p>" if note else "",
      f"<hr /><p>Aktivera: <code>{enable_command}</code></p>",
    ]
  )
  sent = await email_service.send_email(
    mailer_service.SendEmailOptions(
      to=support.get_support_recipient_email(),
      subject=f"[{companies_service.get_branding().app_name.lower()} peppol] Åtkomstbegäran{' (+ mottagning)' if wants_receiving else ''}: {company_name}",
      reply_to=requester_email or None,
      html=html_body,
      text=f"Bolag: {company_name} ({org_number})\nCompany ID: {company_id}\nBegärd av: {requester} ({user_id})\n\n{note or ''}\n\nAktivera: {enable_command}",
    )
  )
  if not sent.success:
    log.warning("peppol access request e-mail failed", companyId=str(company_id), reason=sent.error)
