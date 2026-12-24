"""src/lib/invoices/peppol-settings-service.ts (invoicing.api.10): the company side of Peppol, its receiving
registration (a participant id published at the access point) and its request for Peppol access.

One implementation behind the dashboard routes (GET/POST /settings/peppol, POST /settings/peppol/access, the
companies package) and the operations peppol.get-registration, peppol.register and peppol.request-access. The
registration rules themselves (stale pending rows, the receiving cap, the transport verdicts) stay in
api.invoices.peppol_registration; this module adds the gates in front of them in the order the dashboard has always
applied. Dry runs read and never touch the network: no pending row, no call to the access point, no mail.

The configured transport is resolved through api.invoices.service.resolve_peppol_transport (the seam the settings
routes and their tests use); Accounted's service-role client is the request session.
"""

from typing import Annotated, Any

from pydantic import Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from api.agent import service as agent_service
from api.bookkeeping.rows import pg_error_message
from api.common.port_stub import PortStub
from api.common.zod import OMIT, ZBool, ZodModel, ZString, js_trim, max_len, trim
from api.invoices import peppol_access, peppol_plan_rule, peppol_registration
from api.invoices.peppol_transport import PeppolTransport, get_peppol_transport_availability
from api.invoices.rows import select_one
from api.invoices.service import OperationOutcome, PeppolOperationContext
from api.mailer import brand_sender
from api.mailer import peppol_plan_required_templates as templates
from api.mailer import service as mailer_service
from api.notifications import service as notifications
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


async def _plan_required(ctx: PeppolOperationContext, access: dict[str, Any]) -> bool:
  """Whether a company without Peppol must start paying before it can have it."""
  if access["status"] not in ("none", "requested"):
    return False
  return not await peppol_plan_rule.peppol_company_pays(ctx.session, ctx.company_id)


async def get_peppol_registration_status(ctx: PeppolOperationContext) -> OperationOutcome:
  """Receiving status for the company. Success data: {transport, receiving_supported, access, plan_required,
  participant, registration (the full row or None)}. `plan_required`: the company has no Peppol yet (`none` or
  `requested`) and does not pay; it is switched on by itself once it does (api.invoices.peppol_plan_rule)."""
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
        "plan_required": await _plan_required(ctx, access),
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

  # Receiving comes with access (a paid plan): whether to use it is the company's own choice, recorded below when it
  # switches receiving on.
  access = await peppol_access.get_peppol_access(ctx.session, ctx.company_id)
  if not access or access.get("status") != "enabled":
    return OperationOutcome(ok=False, code="PEPPOL_ACCESS_REQUIRED")

  try:
    settings = await _read_participant_settings(ctx)
  except RuntimeError:
    settings = None
  if not settings:
    return OperationOutcome(ok=False, code="INVOICE_SEND_COMPANY_SETTINGS_MISSING")

  try:
    if dry_run:
      return await _preview_registration(ctx, transport, settings)

    # Paused since it was read: nothing is published without access.
    if not access.get("receive_enabled") and not await _record_receiving_choice(ctx):
      return OperationOutcome(ok=False, code="PEPPOL_ACCESS_REQUIRED")

    result = await peppol_registration.register_company_for_peppol_receiving(ctx.session, ctx.company_id, ctx.user_id, transport, settings)
    if not result.ok:
      if result.reason is not None:
        # A transport verdict: the hosted detail and code travel in details.
        return OperationOutcome(ok=False, code=result.code, details={"reason": result.detail, "code": result.reason})
      return OperationOutcome(ok=False, code=result.code)
    return OperationOutcome(ok=True, created=True, data={"registration": result.registration})
  except Exception as err:
    return OperationOutcome(ok=False, code="INTERNAL_ERROR", error=err)


async def _record_receiving_choice(ctx: PeppolOperationContext) -> bool:
  """The choice is kept on the access row, where the inbound cron reads it: a plan that ends withdraws the identifier, and
  one that comes back keeps the choice. Guarded on `enabled` so a pause in between wins; False when it did."""
  try:
    async with ctx.session.begin_nested():
      recorded = await ctx.session.execute(
        text("UPDATE peppol_access SET receive_enabled = true WHERE company_id = CAST(:c AS uuid) AND status = 'enabled' RETURNING company_id"),
        {"c": str(ctx.company_id)},
      )
      return recorded.first() is not None
  except DBAPIError as e:
    raise RuntimeError(f"Failed to record the receiving choice: {pg_error_message(e)}") from e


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

  note: Annotated[ZString, trim(), max_len(1800)] = Field(OMIT, description="Free text kept with the request (what the company needs Peppol for).")
  # The company also wants to receive: published as soon as access is on.
  wants_receiving: ZBool = Field(OMIT, description="True when the company also wants to receive e-invoices via Peppol (opt-in; can also be switched on later).")


async def request_peppol_access_for_company(
  ctx: PeppolOperationContext, body: PeppolAccessRequestSchema, *, dry_run: bool = False, require_admin_for_receiving: bool = False
) -> OperationOutcome:
  """The company asks for Peppol. The request row is written (nobody can grant themselves anything) and the plan rule
  decides at once (api.invoices.peppol_plan_rule): a paying company has Peppol when this returns; one that does not pay
  keeps its request, the answer says a paid plan is needed, and the person who asked is mailed the same. No operator is
  mailed: the daily Peppol report lists what happened.

  Sending and receiving both identify the company by its 0007 participant id, so a company that cannot be one (a
  personnummer, no org number, no name) is refused with the eligibility code instead of a request nobody could grant.
  Success data: {access, created, plan_required}; `plan_required` when the company does not pay: Peppol is switched on by
  itself once it does."""
  wants_receiving = body.wants_receiving is True
  note = (js_trim(body.note) if body.note is not None else "") or None

  # Receiving publishes the company in the Peppol directory once access is on, so a door that reserves registering for
  # owners and admins (peppol.register) reserves choosing it here too.
  if wants_receiving and require_admin_for_receiving:
    denied = await agent_service.require_company_admin(
      ctx.session, ctx.user_id, ctx.company_id, "Bara ägare och administratörer kan välja Peppol-mottagning för bolaget."
    )
    if denied:
      return denied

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
      pays = await peppol_plan_rule.peppol_company_pays(ctx.session, ctx.company_id)
      return OperationOutcome(
        ok=True,
        dry_run=True,
        preview={
          "current_status": status or "none",
          "would_create_request": status != "requested",
          "wants_receiving": wants_receiving,
          "note": note,
          # A paying company has Peppol on commit; one that does not pay keeps the request and is told a paid plan is
          # needed.
          "switches_on_now": pays,
          "plan_required": not pays,
        },
      )

    result = await peppol_access.request_peppol_access(ctx.session, ctx.company_id, ctx.user_id, note, wants_receiving=wants_receiving)
    if not result["ok"]:
      return OperationOutcome(ok=False, code=result["code"])

    rule = await peppol_plan_rule.apply_peppol_plan_rule(ctx.session, company_ids=[ctx.company_id])
    # Not the caller's failure: the request is recorded, and the inbound cron applies the rule again within ten minutes.
    if rule.failed:
      ctx.log.error("peppol plan rule failed after a request", companyId=str(ctx.company_id), failed=rule.failed)

    summary = await peppol_access.get_peppol_access_summary(ctx.session, ctx.company_id)
    plan_required = await _plan_required(ctx, summary)
    if plan_required and result["created"]:
      await _mail_plan_required(ctx, company)
    return OperationOutcome(ok=True, created=result["created"], data={"access": summary, "created": result["created"], "plan_required": plan_required})
  except PortStub:
    raise
  except Exception as err:
    return OperationOutcome(ok=False, code="INTERNAL_ERROR", error=err)


async def _mail_plan_required(ctx: PeppolOperationContext, company: dict[str, Any]) -> None:
  """Tells the person who asked, at once, that Peppol needs a paid plan, and where to get one. Best-effort: the answer to
  the request and the settings page say the same, so a mail that fails is logged and nothing else."""
  try:
    email = mailer_service.get_email_service()
    if not email.is_configured():
      return
    address = await notifications.resolve_member_email(ctx.session, ctx.company_id, ctx.user_id)
    if not address:
      return
    sender = await brand_sender.get_sender_for_company(ctx.company_id)
    data = templates.PeppolPlanRequiredEmailData(
      company_name=js_trim(company.get("company_name") or "") or "bolaget",
      billing_url=f"{brand_sender.get_base_url_for_brand(sender.brand)}/settings/billing",
      app_name=sender.brand.app_name if sender.brand else None,
    )
    sent = await email.send_email(
      mailer_service.SendEmailOptions(
        to=address,
        subject=templates.generate_peppol_plan_required_email_subject(),
        html=templates.generate_peppol_plan_required_email_html(data),
        text=templates.generate_peppol_plan_required_email_text(data),
        from_name=sender.from_name,
        from_address=sender.from_address,
        reply_to=sender.reply_to,
        idempotency_key=f"{templates.PEPPOL_PLAN_REQUIRED_TEMPLATE}:{ctx.company_id}:{ctx.user_id}",
      )
    )
    # The address is the recipient's: not logged.
    failure = None if sent.success else sent.error
    failed = not sent.success
  except PortStub:
    raise
  except Exception as err:
    failure, failed = str(err), True
  if failed:
    ctx.log.warning("peppol plan-required mail failed", companyId=str(ctx.company_id), template=templates.PEPPOL_PLAN_REQUIRED_TEMPLATE, reason=failure)
