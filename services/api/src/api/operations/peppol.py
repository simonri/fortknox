# ruff: noqa: E501 (the operations' prose, verbatim)
"""Peppol e-invoicing operations: check whether a customer invoice can go over Peppol, send it through the contracted access point, read its
deliveries, and the company side (receiving registration, access request) (port of src/lib/operations/peppol.ts).

The rules live in api.invoices.peppol_send_service and api.invoices.peppol_settings_service, shared with the dashboard's routes. Every
network call (the recipient lookup, the submission, publishing a participant id) happens on commit only: a dry run, and so the MCP staging
preview, validates with reads.

What only sells Accounted's paid plans is left out of the prose (RULINGS 17); `plan_required` stays in the answers.
"""

from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import BeforeValidator, Field

from api.common.zod import OMIT, ZBool, ZInt, ZodModel, ZString, ZTrue, parse, uuid
from api.invoices import peppol_send_service as sending
from api.invoices import peppol_settings_service as company_side
from api.invoices.peppol_attention import peppol_outcome_unreported
from api.invoices.peppol_registration import can_retry_peppol_registration, is_stale_peppol_pending
from api.invoices.peppol_settings_service import PeppolAccessRequestSchema
from api.invoices.service import PeppolOperationContext
from api.operations.types import (
  Fields,
  NoInput,
  Operation,
  OperationContext,
  OperationDocs,
  OperationHttpBinding,
  OperationMcpBinding,
  OperationOutcome,
  OperationStage,
  fixed_title,
)

type _Uuid = Annotated[ZString, uuid()]
type _False = Annotated[Literal[False], BeforeValidator(lambda v: v if isinstance(v, bool) else None)]


class InvoiceInput(ZodModel):
  invoice_id: _Uuid = Field(description="The customer invoice id, from GET /invoices.")


class ParticipantOutput(ZodModel):
  scheme: ZString = Field(description="Peppol identifier scheme; 0007 is the Swedish organisation number.")
  identifier: ZString = Field(description="The organisation number, digits only.")


class AccessOutput(ZodModel):
  status: Literal["none", "requested", "enabled", "disabled"]
  send_enabled: ZBool
  receive_enabled: ZBool = OMIT
  max_sends: ZInt | None = Field(description="Cap on sends per calendar month (Europe/Stockholm); null means no cap.")
  sent_count: ZInt = Field(description="Sends this calendar month.")
  remaining_sends: ZInt | None = Field(description="Sends left this calendar month; the cap resets on the 1st.")


class TransportOutput(ZodModel):
  available: ZBool
  provider: ZString | None
  reason: ZString | None = Field(description="Why sending is off in this environment, when it is.")


class DeliveryOutput(ZodModel):
  delivery_id: _Uuid
  idempotency_key: ZString
  recipient_scheme: ZString
  recipient_identifier: ZString
  xml_sha256: ZString = Field(description="SHA-256 of the exact UBL document staged for the network.")
  provider: ZString | None
  provider_submission_id: ZString | None = Field(description="Set once the access point accepted the document.")
  status: ZString = Field(
    description="staged, recipient_verified, submitting, retryable_failure, submission_accepted, transport_succeeded, recipient_acknowledged, business_accepted, business_rejected, no_route or failed."
  )
  status_at: ZString
  status_detail: ZString | None
  submitted_at: ZString | None
  terminal_at: ZString | None
  outcome_unreported: ZTrue = Field(OMIT, description="Only when submission_accepted for over 24 h: the access point reports no outcome. Not a failure.")
  outcome_hint: ZString = Field(OMIT, description="Set with outcome_unreported: what it means and what to do.")


class BlockerOutput(ZodModel):
  code: ZString = Field(description="Registry code of the gate, or the BIS preflight rule (e.g. BUYER_REFERENCE_REQUIRED).")
  field: ZString | None
  message_sv: ZString
  message_en: ZString


class ReadinessOutput(ZodModel):
  invoice_id: _Uuid
  invoice_number: ZString | None
  invoice_status: ZString
  ready: ZBool
  will_issue_invoice: ZBool = Field(description="True for a draft: a successful send numbers, issues and books it.")
  sender: ParticipantOutput | None
  recipient: ParticipantOutput | None = Field(description="The participant the invoice would be addressed to; null when the document does not build.")
  transport: TransportOutput
  access: AccessOutput
  blockers: list[BlockerOutput]


class IssuedOutput(ZodModel):
  ok: ZTrue
  partial_failures: list[Any]


class IssueFailedOutput(ZodModel):
  ok: _False
  error_code: ZString


class SentOutput(ZodModel):
  invoice_id: _Uuid
  invoice_number: ZString | None
  invoice_status: ZString
  network_submitted: ZTrue
  already_submitted: ZBool = Field(
    description="True when this exact document was already handed to the network and its delivery is live: nothing was transmitted again."
  )
  delivery: DeliveryOutput
  recipient: ParticipantOutput | None
  journal_entry_id: _Uuid | None
  issuance: IssuedOutput | IssueFailedOutput | None = Field(description="Null unless a draft was issued after the network accepted it.")


class DeliveriesOutput(ZodModel):
  invoice_id: _Uuid
  deliveries: list[DeliveryOutput]
  transport: TransportOutput
  access: AccessOutput


class RegistrationOutput(ZodModel):
  registration_id: _Uuid
  provider: ZString
  participant_scheme: ZString
  participant_identifier: ZString
  status: Literal["pending", "registered", "failed", "deregistered"]
  registered_at: ZString | None
  deregistered_at: ZString | None
  last_error_code: ZString | None = Field(description="Registry code of the last failure; translate it, never retry a permanent one.")
  stale_pending: ZBool = Field(description="A pending attempt that never finished; registering again retires it.")
  can_retry: ZBool = Field(description="Whether registering again can change the outcome.")
  updated_at: ZString


class EligibilityOutput(ZodModel):
  ok: ZBool
  code: ZString | None


class RegistrationStatusOutput(ZodModel):
  transport: TransportOutput
  receiving_supported: ZBool
  access: AccessOutput
  plan_required: ZBool = Field(description="True when something must be bought before the company can have Peppol; false while Fortknox is free.")
  participant: EligibilityOutput
  registration: RegistrationOutput | None


class RegisteredOutput(ZodModel):
  registration: RegistrationOutput


class AccessRequestedOutput(ZodModel):
  access: AccessOutput
  created: ZBool = Field(description="False when an open request already existed.")
  plan_required: ZBool = Field(description="True when something must be bought first and only the request was recorded; false while Fortknox is free.")


def _peppol_context(ctx: OperationContext) -> PeppolOperationContext:
  return PeppolOperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user_id, log=ctx.log)


def _access(summary: Mapping[str, Any]) -> Fields:
  return {key: summary[key] for key in ("status", "send_enabled", "receive_enabled", "max_sends", "sent_count", "remaining_sends")}


def _transport(availability: Mapping[str, Any]) -> Fields:
  available = availability["available"]
  return {
    "available": available,
    "provider": availability["provider"] if available else None,
    "reason": None if available else availability["reason"],
  }


_DELIVERY_FIELDS = (
  "idempotency_key",
  "recipient_scheme",
  "recipient_identifier",
  "xml_sha256",
  "provider",
  "provider_submission_id",
  "status",
  "status_at",
  "status_detail",
  "submitted_at",
  "terminal_at",
)


def _delivery(row: Mapping[str, Any]) -> Fields:
  # The invoice page's rule, so an agent reads the same state the user sees.
  unreported = peppol_outcome_unreported(row, datetime.now(UTC)) or {}
  return {"delivery_id": row["id"], **{key: row[key] for key in _DELIVERY_FIELDS}, **unreported}


_REGISTRATION_FIELDS = ("provider", "participant_scheme", "participant_identifier", "status", "registered_at", "deregistered_at", "last_error_code")


def _registration(row: Mapping[str, Any] | None) -> Fields | None:
  if not row:
    return None
  return {
    "registration_id": row["id"],
    **{key: row[key] for key in _REGISTRATION_FIELDS},
    "stale_pending": is_stale_peppol_pending(row),
    "can_retry": can_retry_peppol_registration(row),
    "updated_at": row["updated_at"],
  }


async def _readiness(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await sending.get_invoice_peppol_readiness(_peppol_context(ctx), input_["invoice_id"])


async def _send(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await sending.send_invoice_via_peppol(_peppol_context(ctx), input_["invoice_id"], dry_run=dry_run)
  if not outcome.ok or outcome.dry_run:
    return outcome
  sent = outcome.data
  return replace(
    outcome,
    data={
      "invoice_id": sent["invoice_id"],
      "invoice_number": sent["invoice_number"],
      "invoice_status": sent["invoice_status"],
      "network_submitted": True,
      "already_submitted": sent["already_submitted"],
      "delivery": _delivery(sent["delivery"]),
      "recipient": sent["recipient"],
      "journal_entry_id": sent["journal_entry_id"],
      "issuance": sent["issuance"],
    },
  )


async def _deliveries(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await sending.list_invoice_peppol_deliveries(ctx.session, ctx.company_id, input_["invoice_id"])
  if not outcome.ok or outcome.dry_run:
    return outcome
  return OperationOutcome(
    ok=True,
    data={
      "invoice_id": input_["invoice_id"],
      "deliveries": [_delivery(row) for row in outcome.data["deliveries"]],
      "transport": _transport(outcome.data["transport"]),
      "access": _access(outcome.data["access"]),
    },
  )


async def _get_registration(ctx: OperationContext, _input: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await company_side.get_peppol_registration_status(_peppol_context(ctx))
  if not outcome.ok or outcome.dry_run:
    return outcome
  status = outcome.data
  return OperationOutcome(
    ok=True,
    data={
      "transport": _transport(status["transport"]),
      "receiving_supported": status["receiving_supported"],
      "access": _access(status["access"]),
      "plan_required": status["plan_required"],
      "participant": {"ok": status["participant"]["ok"], "code": status["participant"]["code"]},
      "registration": _registration(status["registration"]),
    },
  )


async def _register(ctx: OperationContext, _input: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await company_side.register_peppol_participant(_peppol_context(ctx), dry_run=dry_run, require_admin=True)
  if not outcome.ok or outcome.dry_run:
    return outcome
  registration = _registration(outcome.data["registration"])
  if registration is None:
    return OperationOutcome(ok=False, code="INTERNAL_ERROR")
  return replace(outcome, data={"registration": registration})


async def _request_access(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await company_side.request_peppol_access_for_company(
    _peppol_context(ctx), parse(PeppolAccessRequestSchema, input_), dry_run=dry_run, require_admin_for_receiving=True
  )
  if not outcome.ok or outcome.dry_run:
    return outcome
  data = outcome.data
  return replace(outcome, data={"access": _access(data["access"]), "created": data["created"], "plan_required": data["plan_required"]})


_META: Fields = {"api_version": "2026-05-12", "request_id": "req_…"}
_SCOPE_PITFALL = "Peppol here is BIS Billing 3: senders whose org number is not a personnummer (every legal form except enskild firma), standard invoices only (no credit notes, quotes, proformas or self-billing), Swedish org-number buyers whose org number is not a personnummer, SEK with taxable Swedish VAT at 6/12/25 %, no ROT/RUT deductions. Anything else is listed as a blocker."
_EXAMPLE_REGISTRATION: Fields = {
  "can_retry": False,
  "deregistered_at": None,
  "last_error_code": None,
  "participant_identifier": "5595386219",
  "participant_scheme": "0007",
  "provider": "qvalia",
  "registered_at": "2026-09-26T10:00:00Z",
  "registration_id": "4c2d…",
  "stale_pending": False,
  "status": "registered",
  "updated_at": "2026-09-26T10:00:00Z",
}
_REGISTRATION_PATH = "/api/v1/companies/:companyId/peppol/registration"

INVOICES_PEPPOL_READINESS = Operation(
  id="invoices.peppol-readiness",
  kind="read",
  scope="invoices:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Check whether a customer invoice can be sent over Peppol, to which participant, and what is missing.",
    description="Runs every gate the Peppol send applies, as reads, and lists each failing one: the access point is configured, the company is not the demo company, the company has Peppol access and sends remain, the invoice is a plain invoice in draft/sent/overdue, a draft can be issued (payee account), and the BIS Billing 3 document builds (EN 16931 + Sweden CIUS preflight). Answers the sender and recipient participant ids (0007 + org number). The recipient's registration in the Peppol network is not looked up here: the send does that on commit.",
    use_when="Before POST /invoices/{id}/send-peppol, to fix what is missing (a buyer reference, a Bankgiro, the org number) instead of learning it from a refused send.",
    do_not_use_for="Downloading the UBL XML (the dashboard export) or reading past transmissions (GET /invoices/{id}/peppol/deliveries).",
    pitfalls=(
      "ready=true means nothing on Fortknox's side stops the send; the buyer can still be unregistered in Peppol, which the send answers as 422 PEPPOL_RECIPIENT_NOT_REACHABLE.",
      "A draft without a number is validated with a placeholder number: the real F-series number is allocated only when the send commits.",
      "PEPPOL_ACCESS_REQUIRED means the company has not been granted Peppol: request it with POST /peppol/access-request.",
      _SCOPE_PITFALL,
    ),
    example={
      "response": {
        "data": {
          "access": {"max_sends": 50, "remaining_sends": 47, "send_enabled": True, "sent_count": 3, "status": "enabled"},
          "blockers": [
            {
              "code": "BUYER_REFERENCE_REQUIRED",
              "field": "invoice.your_reference",
              "message_en": "A marking or buyer reference is required for Peppol when no purchase order reference is available.",
              "message_sv": "Märkning eller Er referens krävs för Peppol när inköpsordernummer saknas.",
            }
          ],
          "invoice_id": "7d1e…",
          "invoice_number": "F-1042",
          "invoice_status": "sent",
          "ready": False,
          "recipient": {"identifier": "5566778899", "scheme": "0007"},
          "sender": {"identifier": "5560160680", "scheme": "0007"},
          "transport": {"available": True, "provider": "qvalia", "reason": None},
          "will_issue_invoice": False,
        },
        "meta": _META,
      }
    },
  ),
  input=InvoiceInput,
  output=ReadinessOutput,
  error_codes=(
    "INVOICE_NOT_FOUND",
    "INVOICE_SEND_COMPANY_SETTINGS_MISSING",
  ),
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/invoices/:id/peppol", path_params={"id": "invoice_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_get_invoice_peppol_readiness",
    title="Get Invoice Peppol Readiness",
    description="Check whether a customer invoice can be sent as a Peppol e-invoice: lists every blocker (access grant, invoice state, BIS Billing 3 rules such as buyer reference or Bankgiro) and the recipient participant id. Call before gnubok_send_invoice_peppol.",
    keywords=(
      "peppol",
      "e-faktura",
      "efaktura",
      "kan fakturan skickas",
      "bis billing",
      "mottagare peppol",
    ),
  ),
  run=_readiness,
)

INVOICES_SEND_PEPPOL = Operation(
  id="invoices.send-peppol",
  kind="write",
  scope="invoices:write",
  risk="high",
  reversible=False,
  docs=OperationDocs(
    summary="Send a customer invoice as a Peppol e-invoice (BIS Billing 3) through the access point.",
    description="Builds the BIS Billing 3 UBL document, stages it as a delivery (retained with the invoice's fiscal year), looks the buyer up in the Peppol network and submits it. A draft is numbered first (the number is in the document) and issued before the network gets it (status sent, verifikat under faktureringsmetoden); once the network accepted it the PDF is archived as underlag, as :mark-sent does. Resending the exact same document while its delivery is live replays the first submission instead of transmitting twice; after a failed delivery it is sent again as a new delivery that replaces the failed submission at the access point, and counts as a send. The dry run validates everything as reads and contacts no network.",
    use_when="The buyer receives e-invoices over Peppol (typically public sector, where Lag 2018:1277 requires it, or a company that asks for it) and GET /invoices/{id}/peppol shows no blockers.",
    do_not_use_for="Emailing the invoice (POST /invoices/{id}/send), recording one delivered another way (:mark-sent), credit notes, quotes or proformas.",
    pitfalls=(
      "Needs the company's Peppol access: 403 PEPPOL_ACCESS_REQUIRED until it is switched on (POST /peppol/access-request), 409 PEPPOL_SEND_LIMIT_REACHED once the monthly sending cap is used.",
      "A buyer not registered in Peppol answers 422 PEPPOL_RECIPIENT_NOT_REACHABLE and nothing is transmitted; a failed lookup answers 502 PEPPOL_LOOKUP_FAILED and is safe to retry.",
      "422 PEPPOL_SUBMISSION_REJECTED is the access point's verdict on the document and ends the delivery (failed): fix what the reason names and send again, which stages a new delivery; once issued, a correction of the invoice itself is a credit note plus a new invoice.",
      "502 PEPPOL_SUBMISSION_FAILED and 409 PEPPOL_SEND_PRECONDITION_FAILED leave the delivery resendable: retry later or fix the Peppol settings.",
      "When the invoice stays issued after the failure (issued before this send, or a draft booked on issue) the codes are 422 PEPPOL_SUBMISSION_REJECTED_AFTER_ISSUE and 502 PEPPOL_SUBMISSION_FAILED_AFTER_ISSUE, with details.invoice_status and details.journal_entry_id: the invoice is issued, so resend it or deliver the PDF another way.",
      "409 PEPPOL_DUPLICATE_INVOICE_NUMBER: the access point already holds an invoice with this number for this recipient (ends the delivery). 409 PEPPOL_BUSINESS_REJECTED: the buyer refused the invoice via Peppol; it is not sent again, credit it and create a new invoice. 409 CONNECTOR_PEPPOL_RESEND_NOT_FAILED: a resend was refused because the access point has not reported the earlier delivery as failed (nothing is sent).",
      "A draft whose verifikat the engine refuses (400 MANDATORY_DIMENSION_MISSING or DIMENSION_VALIDATION_FAILED, a locked period, ...) is not transmitted: the engine's error comes back and the invoice stays in draft. If the network then fails to take a draft that was booked on issue, the invoice stays issued (details.invoice_status sent) and can be resent.",
      "An invoice date outside every fiscal year answers 422 PEPPOL_FISCAL_PERIOD_MISSING (the delivery needs its retention basis).",
      "Files attached to the invoice in Fortknox travel inside the e-faktura as embedded PDFs (AdditionalDocumentReference; the dry run lists them under preview.attachments). A file that is not a PDF, or more than 5 MB together, answers 400 VALIDATION_ERROR naming it (details.issues: PEPPOL_ATTACHMENT_NOT_PDF, PEPPOL_ATTACHMENTS_TOO_LARGE) before anything is issued or sent.",
      _SCOPE_PITFALL,
    ),
    example={
      "response": {
        "data": {
          "already_submitted": False,
          "delivery": {
            "delivery_id": "2b9c…",
            "idempotency_key": "5e3f…",
            "provider": "qvalia",
            "provider_submission_id": "int-1",
            "recipient_identifier": "5566778899",
            "recipient_scheme": "0007",
            "status": "submission_accepted",
            "status_at": "2026-09-26T10:00:02Z",
            "status_detail": None,
            "submitted_at": "2026-09-26T10:00:02Z",
            "terminal_at": None,
            "xml_sha256": "a3f1…",
          },
          "invoice_id": "7d1e…",
          "invoice_number": "F-1042",
          "invoice_status": "sent",
          "issuance": {"ok": True, "partial_failures": []},
          "journal_entry_id": "9a0b…",
          "network_submitted": True,
          "recipient": {"identifier": "5566778899", "scheme": "0007"},
        },
        "meta": _META,
      }
    },
  ),
  input=InvoiceInput,
  output=SentOutput,
  error_codes=(
    "PEPPOL_TRANSPORT_UNAVAILABLE",
    "PEPPOL_SANDBOX_NOT_ALLOWED",
    "PEPPOL_ACCESS_REQUIRED",
    "PEPPOL_SEND_LIMIT_REACHED",
    "INVOICE_NOT_FOUND",
    "INVOICE_SEND_COMPANY_SETTINGS_MISSING",
    "PEPPOL_SEND_INVALID_STATUS",
    "INVOICE_SEND_PAYMENT_ACCOUNT_INVALID",
    "INVOICE_SEND_PAYMENT_ACCOUNT_MISSING",
    "INVOICE_CREATE_NUMBER_ASSIGN_FAILED",
    "INVOICE_NUMBER_SERIES_BEHIND",
    "VALIDATION_ERROR",
    "PEPPOL_FISCAL_PERIOD_MISSING",
    "PEPPOL_LOOKUP_FAILED",
    "PEPPOL_RECIPIENT_NOT_REACHABLE",
    "PEPPOL_SUBMISSION_REJECTED",
    "PEPPOL_SUBMISSION_FAILED",
    "PEPPOL_SUBMISSION_REJECTED_AFTER_ISSUE",
    "PEPPOL_SUBMISSION_FAILED_AFTER_ISSUE",
    "PEPPOL_DUPLICATE_INVOICE_NUMBER",
    "PEPPOL_BUSINESS_REJECTED",
    "CONNECTOR_PEPPOL_RESEND_NOT_FAILED",
    "PEPPOL_SEND_PRECONDITION_FAILED",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/invoices/:id/send-peppol", path_params={"id": "invoice_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_send_invoice_peppol",
    title="Send Invoice via Peppol",
    description="Stage sending a customer invoice as a Peppol e-invoice through the access point; a draft is numbered, issued and booked once the network accepts it. The preview validates the BIS document without contacting the network. Check gnubok_get_invoice_peppol_readiness first.",
    keywords=(
      "peppol",
      "skicka e-faktura",
      "e-faktura",
      "efaktura",
      "skicka via peppol",
      "offentlig sektor",
      "bis billing",
    ),
    stage=OperationStage(pending_type="send_invoice_peppol", title=fixed_title("Skicka kundfaktura via Peppol")),
  ),
  run=_send,
)

INVOICES_PEPPOL_DELIVERIES = Operation(
  id="invoices.peppol-deliveries",
  kind="read",
  scope="invoices:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="List an invoice's Peppol deliveries and their network status.",
    description="Every document staged for the Peppol network for this invoice, newest first, with its lifecycle status (staged through submission_accepted, transport_succeeded and the buyer's business response), the access point's submission id and the SHA-256 of the exact XML. Also answers whether sending is available in this environment and the company's access grant. Status updates arrive asynchronously from the access point.",
    use_when="After a send, to follow the delivery, or before resending, to see whether the invoice already went out.",
    do_not_use_for="Checking whether an invoice can be sent (GET /invoices/{id}/peppol) or email deliveries.",
    pitfalls=(
      "submission_accepted means the access point took the document, not that the buyer received it; transport_succeeded and business_accepted come later.",
      "outcome_unreported=true (submission_accepted for over 24 hours) means the access point has not reported an outcome back. It is not a failed delivery: do not resend, and ask the buyer when certainty is needed.",
      "A delivery in retryable_failure, failed or no_route can be resent with POST /invoices/{id}/send-peppol (a failed one as a new delivery that replaces its submission); a business_rejected one cannot: the buyer refused the invoice.",
    ),
    example={
      "response": {
        "data": {
          "access": {"max_sends": 50, "receive_enabled": False, "remaining_sends": 47, "send_enabled": True, "sent_count": 3, "status": "enabled"},
          "deliveries": [
            {
              "delivery_id": "2b9c…",
              "idempotency_key": "5e3f…",
              "provider": "qvalia",
              "provider_submission_id": "int-1",
              "recipient_identifier": "5566778899",
              "recipient_scheme": "0007",
              "status": "transport_succeeded",
              "status_at": "2026-09-26T10:01:00Z",
              "status_detail": None,
              "submitted_at": "2026-09-26T10:00:02Z",
              "terminal_at": None,
              "xml_sha256": "a3f1…",
            }
          ],
          "invoice_id": "7d1e…",
          "transport": {"available": True, "provider": "qvalia", "reason": None},
        },
        "meta": _META,
      }
    },
  ),
  input=InvoiceInput,
  output=DeliveriesOutput,
  error_codes=("INVOICE_NOT_FOUND",),
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/invoices/:id/peppol/deliveries", path_params={"id": "invoice_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_list_invoice_peppol_deliveries",
    title="List Invoice Peppol Deliveries",
    description="List the Peppol deliveries of a customer invoice with their network status (accepted by the access point, delivered, accepted or rejected by the buyer). Use after gnubok_send_invoice_peppol or before resending.",
    keywords=(
      "peppol status",
      "e-faktura status",
      "leverans peppol",
      "skickad via peppol",
    ),
  ),
  run=_deliveries,
)

PEPPOL_GET_REGISTRATION = Operation(
  id="peppol.get-registration",
  kind="read",
  scope="companies:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Read the company's Peppol receiving status: access grant, eligibility and registration.",
    description="Whether this environment has an access point and whether it supports receiving, the company's Peppol access (sending cap, whether receiving is chosen), whether the company can be registered at all (a 10-digit organisation number that is not a personnummer, a company name), and the registration of its participant id (0007 + org number) with its status and last error.",
    use_when="Before POST /peppol/registration, or to explain why the company does not receive e-invoices.",
    do_not_use_for="Sending (GET /invoices/{id}/peppol checks an invoice) or reading received e-invoices (they arrive in the invoice inbox).",
    pitfalls=(
      "participant.ok=false with PEPPOL_REGISTRATION_PERSONAL_NUMBER means a sole trader identified by personnummer: it cannot be published in the Peppol directory.",
      "registration.can_retry says whether registering again can help; a permanent verdict (e.g. CONNECTOR_PEPPOL_PARTICIPANT_TAKEN) needs support.",
    ),
    example={
      "response": {
        "data": {
          "access": {"max_sends": 10, "receive_enabled": True, "remaining_sends": 7, "send_enabled": True, "sent_count": 3, "status": "enabled"},
          "participant": {"code": None, "ok": True},
          "plan_required": False,
          "receiving_supported": True,
          "registration": _EXAMPLE_REGISTRATION,
          "transport": {"available": True, "provider": "qvalia", "reason": None},
        },
        "meta": _META,
      }
    },
  ),
  input=NoInput,
  output=RegistrationStatusOutput,
  http=OperationHttpBinding(method="GET", path=_REGISTRATION_PATH),
  mcp=OperationMcpBinding(
    name="gnubok_get_peppol_registration",
    title="Get Peppol Registration",
    description="Read whether the company can send and receive Peppol e-invoices: its access, whether its org number can be registered, and the registration of its participant id with status and last error.",
    keywords=(
      "peppol",
      "ta emot e-faktura",
      "peppol-id",
      "peppol registrering",
      "mottagning",
    ),
  ),
  run=_get_registration,
)

PEPPOL_REGISTER = Operation(
  id="peppol.register",
  kind="write",
  scope="companies:write",
  risk="high",
  reversible=False,
  docs=OperationDocs(
    summary="Register the company as a Peppol participant so it can receive e-invoices.",
    description="Publishes the company's participant id (scheme 0007 + organisation number) with a business card (name, country, city, VAT number) at the access point, for BIS Billing 3 invoices and credit notes. Received e-invoices then arrive in the invoice inbox. Needs Peppol access; receiving is the company's own choice and this records it. A pending attempt older than five minutes is retired and retried. Owner/admin only. The dry run checks everything as reads and contacts no network.",
    use_when="The company wants suppliers to send it e-invoices over Peppol and GET /peppol/registration shows access.status=enabled.",
    do_not_use_for="Sending e-invoices (that needs no registration of the buyer side here) or asking for access (POST /peppol/access-request).",
    pitfalls=(
      "Without Peppol access: 403 PEPPOL_ACCESS_REQUIRED (POST /peppol/access-request first).",
      "A personnummer-based sole trader answers 422 PEPPOL_REGISTRATION_PERSONAL_NUMBER: it would publish personal data in the directory.",
      "502 PEPPOL_REGISTRATION_FAILED is operational and retryable; 422 PEPPOL_REGISTRATION_REJECTED is a verdict on the identifier (details.code says which), do not retry it.",
      "409 PEPPOL_REGISTRATION_CAP_REACHED: every contracted receiving slot is taken; sending still works.",
      "Owner or admin only: a member key gets 403 FORBIDDEN.",
    ),
    example={"response": {"data": {"registration": _EXAMPLE_REGISTRATION}, "meta": _META}},
  ),
  input=NoInput,
  output=RegisteredOutput,
  error_codes=(
    "FORBIDDEN",
    "PEPPOL_TRANSPORT_UNAVAILABLE",
    "PEPPOL_SANDBOX_NOT_ALLOWED",
    "PEPPOL_ACCESS_REQUIRED",
    "INVOICE_SEND_COMPANY_SETTINGS_MISSING",
    "PEPPOL_RECEIVING_UNSUPPORTED",
    "PEPPOL_REGISTRATION_ORG_NUMBER_REQUIRED",
    "PEPPOL_REGISTRATION_PERSONAL_NUMBER",
    "PEPPOL_REGISTRATION_COMPANY_NAME_REQUIRED",
    "PEPPOL_REGISTRATION_CAP_REACHED",
    "PEPPOL_REGISTRATION_FAILED",
    "PEPPOL_REGISTRATION_REJECTED",
  ),
  http=OperationHttpBinding(method="POST", path=_REGISTRATION_PATH),
  mcp=OperationMcpBinding(
    name="gnubok_register_peppol_participant",
    title="Register Peppol Participant",
    description="Stage publishing the company's Peppol participant id (0007 + org number) at the access point so it can receive e-invoices. Needs Peppol access; owner/admin only. The preview checks everything without contacting the network.",
    keywords=(
      "peppol",
      "ta emot e-faktura",
      "registrera peppol",
      "peppol-id",
      "mottagning e-faktura",
    ),
    stage=OperationStage(pending_type="register_peppol_participant", title=fixed_title("Registrera bolaget för Peppol-mottagning")),
  ),
  run=_register,
)

PEPPOL_REQUEST_ACCESS = Operation(
  id="peppol.request-access",
  kind="write",
  scope="companies:write",
  risk="medium",
  reversible=False,
  docs=OperationDocs(
    summary="Switch on Peppol for the company (sending, and receiving when chosen).",
    description="This switches Peppol on at once: sending, capped per calendar month, and receiving when wants_receiving is true. Idempotent: a second request keeps the first. Dry-runnable.",
    use_when="GET /invoices/{id}/peppol or GET /peppol/registration reports PEPPOL_ACCESS_REQUIRED and the user wants Peppol.",
    do_not_use_for="Registering the participant id once access is granted (POST /peppol/registration).",
    pitfalls=(
      "A company that already has access answers 409 PEPPOL_ACCESS_ALREADY_ENABLED; receiving is switched on with POST /peppol/registration, a higher cap through support.",
      "A company whose Peppol the operators switched off answers 403 PEPPOL_ACCESS_DISABLED: getting it back goes through support.",
      "wants_receiving=true is for owners and admins (it publishes the company in the Peppol directory): a member key gets 403 FORBIDDEN.",
      "A company that cannot be a Peppol participant answers 422 with the code GET /peppol/registration reports in participant.code (PEPPOL_REGISTRATION_PERSONAL_NUMBER for a sole trader identified by personnummer); nothing is recorded.",
    ),
    example={
      "request": {"note": "Vi fakturerar kommuner.", "wants_receiving": True},
      "response": {
        "data": {
          "access": {"max_sends": 10, "receive_enabled": True, "remaining_sends": 10, "send_enabled": True, "sent_count": 0, "status": "enabled"},
          "created": True,
          "plan_required": False,
        },
        "meta": _META,
      },
    },
  ),
  input=PeppolAccessRequestSchema,
  output=AccessRequestedOutput,
  error_codes=(
    "FORBIDDEN",
    "PEPPOL_SANDBOX_NOT_ALLOWED",
    "PEPPOL_ACCESS_ALREADY_ENABLED",
    "PEPPOL_ACCESS_DISABLED",
    "PEPPOL_REGISTRATION_PERSONAL_NUMBER",
    "PEPPOL_REGISTRATION_ORG_NUMBER_REQUIRED",
    "PEPPOL_REGISTRATION_COMPANY_NAME_REQUIRED",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/peppol/access-request"),
  mcp=OperationMcpBinding(
    name="gnubok_request_peppol_access",
    title="Request Peppol Access",
    description="Stage switching on Peppol e-invoicing for the company (sending, and receiving when wants_receiving is true). On approval the company has Peppol at once.",
    keywords=(
      "peppol",
      "aktivera peppol",
      "e-faktura",
      "begär åtkomst",
      "slå på peppol",
    ),
    stage=OperationStage(pending_type="request_peppol_access", title=fixed_title("Slå på Peppol")),
  ),
  run=_request_access,
)

PEPPOL_OPERATIONS = (
  INVOICES_PEPPOL_READINESS,
  INVOICES_SEND_PEPPOL,
  INVOICES_PEPPOL_DELIVERIES,
  PEPPOL_GET_REGISTRATION,
  PEPPOL_REGISTER,
  PEPPOL_REQUEST_ACCESS,
)
