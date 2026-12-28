# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""src/lib/invoices/peppol-send-service.ts (listInvoicePeppolDeliveries ported early by invoicing.api.01, the rest by
invoicing.api.10): sending a customer invoice over Peppol, and the reads around it (can this invoice go, and what
happened to the deliveries so far).

One implementation behind the dashboard routes (POST /invoices/{id}/peppol/send, GET /invoices/{id}/peppol/deliveries)
and the operations invoices.send-peppol, invoices.peppol-readiness and invoices.peppol-deliveries, so every door
applies the same gates in the same order:

  1. an access point is configured (PEPPOL_TRANSPORT_PROVIDER + adapter);
  2. never the demo company (a transmission is billed per document);
  3. the company has Peppol access and the sending cap is not used up (peppol_access), and past the month's included
     e-invoices an admin has accepted the charge (the usage gate);
  4. the invoice is a plain invoice in draft, sent or overdue: no credit note, self-billed invoice, quote, proforma
     or delivery note;
  5. a draft can be issued afterwards: its chosen payee account is usable and a payment account for the currency
     exists;
  6. the BIS Billing 3 document builds (EN 16931 + Peppol + Sweden CIUS preflight in peppol_bis_billing).

The network is touched on commit only: the recipient lookup (SMP) and the submission. A dry run runs gates 1 to 6 as
reads and writes nothing. A numberless draft is validated with a placeholder number, since the real one is allocated
on commit.

A draft is numbered before the document is built (the number is in the XML) and issued (status sent + its verifikat,
fail closed) before the network gets the document, through the same mark_invoice_sent_and_book every other issue path
runs. The mark-sent tail (PDF archived as underlag, delivery recorded, invoice.sent) follows once the network accepted
it. A send after a failed delivery is a resend: the same document stages a new delivery and replaces the failed
submission at the access point (replaces_submission_id).

Accounted's dashboard passed a service-role client for the rows the user's JWT could not reach and staged through
stage_peppol_delivery (auth.uid()); the v1 and MCP doors staged through stage_peppol_delivery_as_actor. Both are the
request session and stage_peppol_delivery_as_actor with the caller's user id here.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.billing import service as billing
from api.bookkeeping.credit_note_state import is_credit_note_document
from api.bookkeeping.service import is_bookkeeping_error
from api.common.js_regex import js_re
from api.common.port_stub import PortStub
from api.common.structured_errors import get_error_entry
from api.common.zod import js_trim
from api.invoices.invoice_attachments import list_invoice_attachments, load_invoice_email_attachments
from api.invoices.invoice_customer import invoice_lacks_customer
from api.invoices.issue_and_book import IssueResult, finish_issued_invoice, mark_invoice_sent_and_book, restore_unbooked_draft
from api.invoices.numbering import ensure_invoice_number, invoice_numbering_failure
from api.invoices.payee import snapshot_invoice_payee
from api.invoices.payment_accounts import has_required_invoice_payment_account
from api.invoices.peppol_access import check_peppol_send_permission, get_peppol_access_summary
from api.invoices.peppol_bis_billing import (
  PEPPOL_BIS_BILLING_INVOICE_DOCUMENT_TYPE_ID,
  PEPPOL_BIS_BILLING_PROFILE_ID,
  attachment_facts,
  peppol_attachment_issues,
)
from api.invoices.peppol_delivery import (
  find_replaceable_submission,
  is_fiscal_period_missing_error,
  list_peppol_deliveries_for_invoice,
  persist_verified_peppol_event,
  sha256_hex,
  stage_peppol_delivery_as_actor,
)
from api.invoices.peppol_document import (
  PEPPOL_CUSTOMER_MISSING_MESSAGE_EN,
  PEPPOL_CUSTOMER_MISSING_MESSAGE_SV,
  fetch_peppol_record_rows,
  generate_peppol_document,
  peppol_issue_details,
)
from api.invoices.peppol_transport import (
  PEPPOL_DUPLICATE_INVOICE_NUMBER_CODE,
  PeppolParticipant,
  PeppolSubmission,
  PeppolTransport,
  PeppolTransportError,
  PeppolVerifiedEvent,
  get_peppol_transport,
  get_peppol_transport_availability,
  is_peppol_transport_error,
)
from api.invoices.rows import select_invoice_columns
from api.invoices.service import OperationOutcome, PeppolOperationContext
from api.onboarding import service as onboarding_service

# Invoice states that may still be handed to the network.
SENDABLE_STATUSES = frozenset({"draft", "sent", "overdue"})

# Stands in for the number a numberless draft gets on commit, so the dry run and the readiness check can run the
# full BIS preflight. Digits only: the OCR reference is derived from it.
PLACEHOLDER_INVOICE_NUMBER = "1"

PEPPOL_SANDBOX_SEND_MESSAGE_SV = "Peppol-sändning är inte tillgänglig i demobolaget. Skapa ett riktigt konto för att skicka e-fakturor."
PEPPOL_SANDBOX_SEND_MESSAGE_EN = "Peppol sending is not available in the demo company. Create a real account to send e-invoices."

_PRECONDITION_PREFIX_SV = "Fakturan kunde inte skickas via Peppol ännu: "
_PRECONDITION_PREFIX_EN = "The invoice could not be sent via Peppol yet: "


def peppol_precondition_messages(code: str | None) -> dict[str, str]:
  """The hosted text behind the precondition prefix when the registry knows the code ({messageSv, messageEn});
  nothing otherwise, so the registry's generic pointer to the settings stands."""
  entry = get_error_entry(code) if code else None
  if entry is None:
    return {}
  return {"messageSv": _PRECONDITION_PREFIX_SV + entry.message_sv, "messageEn": _PRECONDITION_PREFIX_EN + entry.message_en}


def peppol_send_failure_message_en(outcome: OperationOutcome) -> str | None:
  """The English sentence that goes with a send failure's Swedish override, for the dashboard's bilingual envelope
  (the operation outcome carries Swedish only; the v1 and MCP doors answer the registry's English)."""
  details = outcome.details if isinstance(outcome.details, dict) else None
  if outcome.code == "PEPPOL_SANDBOX_NOT_ALLOWED":
    return PEPPOL_SANDBOX_SEND_MESSAGE_EN
  if outcome.code == "PEPPOL_SEND_PRECONDITION_FAILED":
    return peppol_precondition_messages(details.get("code") if details else None).get("messageEn")
  if outcome.code == "VALIDATION_ERROR":
    if details and details.get("field") == "invoice.customer":
      return PEPPOL_CUSTOMER_MISSING_MESSAGE_EN
    issues = details.get("issues") if details else None
    return issues[0].get("message_en") if issues else None
  after_issue = peppol_after_issue_messages(outcome.code or "", details)
  return after_issue["messageEn"] if after_issue else None


_REJECTED_AFTER_ISSUE = "PEPPOL_SUBMISSION_REJECTED_AFTER_ISSUE"
_FAILED_AFTER_ISSUE = "PEPPOL_SUBMISSION_FAILED_AFTER_ISSUE"
_WHITESPACE_RUN = js_re(r"\s+")
_TRAILING_PUNCTUATION = js_re(r"[\s.!?:;,]+$")


def peppol_after_issue_messages(code: str, details: dict[str, Any] | None) -> dict[str, str] | None:
  """What a submission that failed after the invoice was issued answers, in both languages ({messageSv, messageEn}),
  from the failure's details: the invoice stays issued (and booked, when its verifikat exists), and a refusal carries
  the access point's own reason. None for any other code."""
  if code not in (_REJECTED_AFTER_ISSUE, _FAILED_AFTER_ISSUE):
    return None
  journal_entry_id = details.get("journal_entry_id") if details else None
  booked = isinstance(journal_entry_id, str) and journal_entry_id != ""
  issued_sv = "Fakturan är utfärdad och bokförd" if booked else "Fakturan är utfärdad"
  issued_en = "The invoice is issued and booked" if booked else "The invoice is issued"
  if code == _FAILED_AFTER_ISSUE:
    return {
      "messageSv": f"{issued_sv}, men kunde inte skickas via Peppol just nu. Försök igen om en stund, eller skicka PDF:en via e-post.",
      "messageEn": f"{issued_en}, but could not be sent via Peppol right now. Try again shortly, or send the PDF by email.",
    }
  raw = details.get("reason") if details else None
  reason = _TRAILING_PUNCTUATION.sub("", js_trim(_WHITESPACE_RUN.sub(" ", raw if isinstance(raw, str) else "")), count=1)
  because = f": {reason}" if reason else ""
  return {
    "messageSv": f"{issued_sv}, men Peppol-operatören tog inte emot den{because}. Rätta och skicka igen, eller skicka PDF:en via e-post.",
    "messageEn": f"{issued_en}, but the Peppol access point did not accept it{because}. Correct it and send again, or send the PDF by email.",
  }


def _classify_submit_failure(err: BaseException) -> tuple[str, str | None]:
  """How a failed submission is classified ('rejected' | 'precondition' | 'failed', and the transport code). A verdict
  on the document arrives only as the access point's own answer: the direct adapter raises a non-retryable error
  without a code, the connector wraps the access point's refusal as a non-retryable CONNECTOR_UPSTREAM_ERROR, and an
  invoice number the access point already holds for the receiver is its non-retryable
  PEPPOL_DUPLICATE_INVOICE_NUMBER. A verdict ends the delivery; every other coded answer is about the sender, the key,
  the route or the service: transient ones are a plain failure, permanent ones a precondition. Neither is terminal."""
  if not isinstance(err, PeppolTransportError):
    return "failed", None
  if err.retryable:
    return "failed", err.code
  document_verdict = err.code is None or err.code == "CONNECTOR_UPSTREAM_ERROR" or err.code == PEPPOL_DUPLICATE_INVOICE_NUMBER_CODE
  return ("rejected" if document_verdict else "precondition"), err.code


# Connect's refusal of a resend whose replaced submission has not failed at the access point.
RESEND_NOT_FAILED_CODE = "CONNECTOR_PEPPOL_RESEND_NOT_FAILED"


def _iso_now() -> str:
  """`new Date().toISOString()`."""
  return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _send_event(
  *,
  provider: str,
  tenant_id: str,
  idempotency_key: str,
  provider_submission_id: str | None,
  code: str,
  status: str,
  terminal: bool,
  status_detail: str | None,
  occurred_at: str,
  payload: dict[str, Any] | None = None,
) -> PeppolVerifiedEvent:
  """Provider-source lifecycle events written by the send."""
  return PeppolVerifiedEvent(
    provider=provider,
    provider_tenant_id=tenant_id,
    provider_submission_id=provider_submission_id,
    provider_event_id=None,
    idempotency_key=idempotency_key,
    event_code=code,
    normalized_status=status,  # type: ignore[arg-type]
    is_terminal=terminal,
    detail=status_detail,
    occurred_at=occurred_at,
    raw_payload={"source": "invoice.peppol.send", **(payload or {})},
    event_sha256=sha256_hex(f"{provider}|{idempotency_key}|{code}|{status}|{occurred_at}|{status_detail or ''}"),
    verification_method="accounted_route",
  )


async def _record_event(session: AsyncSession, company_id: Any, event: PeppolVerifiedEvent) -> dict[str, Any]:
  """persist_verified_peppol_event in a savepoint: Accounted's lifecycle writes were separate requests, so a refused
  one failed alone and the issuance before it stayed. In one transaction it must not abort the rest."""
  async with session.begin_nested():
    return await persist_verified_peppol_event(session, company_id, event)


def _resolve_transport() -> tuple[dict[str, Any], PeppolTransport | None]:
  availability = get_peppol_transport_availability()
  transport = get_peppol_transport(availability["provider"]) if availability["available"] else None
  return availability, transport


def _is_real_invoice(invoice: dict[str, Any]) -> bool:
  return not invoice.get("document_type") or invoice.get("document_type") == "invoice"


def _is_sendable_invoice(invoice: dict[str, Any]) -> bool:
  return _is_real_invoice(invoice) and not is_credit_note_document(invoice) and not invoice.get("is_self_billed") and invoice.get("status") in SENDABLE_STATUSES


def _participant(value: dict[str, Any]) -> PeppolParticipant:
  return PeppolParticipant(scheme=value["scheme"], identifier=value["identifier"])


def _failure(code: str, *, details: Any = None, message_sv: str | None = None, error: BaseException | None = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, details=details, message_sv=message_sv, error=error)


# ── Send ───────────────────────────────────────────────────────────────────────────────────────────────────────────


async def _invoice_handed_to_peppol(session: AsyncSession, company_id: UUID | str, invoice_id: str) -> bool:
  """Whether a delivery of the invoice already reached the access point."""
  row = await session.execute(
    text("""
      SELECT 1 FROM peppol_deliveries
       WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) AND submitted_at IS NOT NULL LIMIT 1
    """),
    {"c": str(company_id), "i": str(invoice_id)},
  )
  return row.first() is not None


async def send_invoice_via_peppol(ctx: PeppolOperationContext, invoice_id: str, *, dry_run: bool = False) -> OperationOutcome:
  """sendInvoiceViaPeppol. Success data (PeppolSendResult): {invoice_id, invoice_number, invoice_status, delivery,
  already_submitted, recipient, journal_entry_id, issuance}; a dry run answers `preview` instead."""
  session, company_id, log = ctx.session, ctx.company_id, ctx.log

  # Every refusal before a delivery row exists leaves one structured line with the registry code: no amounts, no
  # names (#2484).
  def log_refusal(code: str, **extra: Any) -> None:
    log.info("peppol send refused", invoiceId=invoice_id, code=code, **extra)

  def refuse(code: str, *, details: Any = None, message_sv: str | None = None) -> OperationOutcome:
    log_refusal(code)
    return _failure(code, details=details, message_sv=message_sv)

  availability, transport = _resolve_transport()
  if not availability["available"] or transport is None:
    return refuse("PEPPOL_TRANSPORT_UNAVAILABLE", details={"reason": "provider_adapter_unavailable" if availability["available"] else availability["reason"]})

  if await onboarding_service.is_sandbox_company(session, company_id):
    return refuse("PEPPOL_SANDBOX_NOT_ALLOWED", message_sv=PEPPOL_SANDBOX_SEND_MESSAGE_SV)

  # Access is granted per company by the operators and capped in sends: refused before any invoice data is touched.
  permission = await check_peppol_send_permission(session, company_id)
  if not permission["ok"]:
    summary = permission["summary"]
    return refuse(permission["code"], details={"access_status": summary["status"], "max_sends": summary["max_sends"], "sent_count": summary["sent_count"]})

  # At the month's included e-invoices, a new send waits until an admin accepts the charge. Sending an invoice the network
  # already has again is no new e-invoice.
  usage_refusal = await billing.usage_gate_refusal(session, company_id, "peppol_send")
  if usage_refusal is not None and not await _invoice_handed_to_peppol(session, company_id, invoice_id):
    return refuse(usage_refusal["code"], details=usage_refusal.get("details"), message_sv=usage_refusal.get("messageSv"))

  records = await fetch_peppol_record_rows(session, company_id, invoice_id)
  if not records["ok"]:
    return refuse(records["code"])
  invoice: dict[str, Any] = records["invoice"]
  company: dict[str, Any] = records["company"]

  if not _is_sendable_invoice(invoice):
    return refuse("PEPPOL_SEND_INVALID_STATUS", details={"status": invoice.get("status"), "document_type": invoice.get("document_type") or "invoice"})

  was_draft = invoice.get("status") == "draft"
  # A draft is issued (numbered, marked sent, booked) before the network gets it. Refuse up front what issuance
  # would refuse, before any number is taken.
  if was_draft:
    # No buyer, nothing to send (customer deleted, crm#263), and no number spent on finding that out.
    if invoice_lacks_customer(invoice):
      return refuse("INVOICE_CUSTOMER_MISSING")
    payee_snapshot = await snapshot_invoice_payee(session, company_id, invoice, persist=not dry_run)
    if not payee_snapshot.ok:
      return refuse(payee_snapshot.code or "", details=payee_snapshot.details)
    invoice["payment_details"] = payee_snapshot.payee
    if not has_required_invoice_payment_account(company, invoice):
      return refuse("INVOICE_SEND_PAYMENT_ACCOUNT_MISSING", details={"currency": invoice.get("currency")})

  # The invoice's files ride inside the e-faktura (crm#1545), read from the archive and checked (PDF only, the Peppol size
  # ceiling) before a number is taken, so a file the message cannot carry stops the send while nothing irreversible has
  # happened.
  attachments = await load_invoice_email_attachments(session, company_id, invoice_id)
  if isinstance(attachments, str):
    return refuse(attachments)
  attachment_issues = peppol_attachment_issues(attachment_facts(attachments))
  if attachment_issues:
    log_refusal("VALIDATION_ERROR", issues=[i["code"] for i in attachment_issues])
    return _failure("VALIDATION_ERROR", message_sv=attachment_issues[0]["messageSv"], details={"issues": peppol_issue_details(attachment_issues)})

  number_pending = was_draft and not invoice.get("invoice_number")
  if number_pending and not dry_run:
    try:
      invoice["invoice_number"] = await ensure_invoice_number(session, company_id, invoice)
    except PortStub:
      raise
    except Exception as err:
      log.error("failed to assign invoice number before Peppol send", error=repr(err))
      failure = invoice_numbering_failure(err, "INVOICE_CREATE_NUMBER_ASSIGN_FAILED")
      return refuse(failure.code, details=failure.details, message_sv=failure.message_sv)

  generated = generate_peppol_document(
    {**invoice, "invoice_number": PLACEHOLDER_INVOICE_NUMBER} if number_pending and dry_run else invoice, company, attachments
  )
  if not generated["ok"]:
    if generated["reason"] == "customer_missing":
      return refuse("VALIDATION_ERROR", message_sv=PEPPOL_CUSTOMER_MISSING_MESSAGE_SV, details={"field": "invoice.customer"})
    issues = generated["issues"]
    # The BIS issue codes say which preflight rule stopped the send.
    log_refusal("VALIDATION_ERROR", issues=[i["code"] for i in issues[:10]])
    return _failure("VALIDATION_ERROR", message_sv=issues[0]["messageSv"] if issues else None, details={"issues": peppol_issue_details(issues)})
  document = generated

  if dry_run:
    customer = invoice.get("customer") or {}
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "invoice": {
          "invoice_id": invoice["id"],
          "invoice_number": invoice.get("invoice_number") or "(allocated atomically on commit)",
          "status": invoice.get("status"),
          "invoice_date": invoice.get("invoice_date"),
          "due_date": invoice.get("due_date"),
          "currency": invoice.get("currency"),
          "total": invoice.get("total"),
          "customer_name": customer.get("name"),
        },
        "sender": document["sender"],
        "recipient": document["recipient"],
        "transport_provider": transport.provider,
        "remaining_sends": permission["remaining"],
        "will_issue_invoice": was_draft,
        "attachments": [{"file_name": file.filename, "file_size_bytes": len(file.content)} for file in attachments],
        "network_submitted": False,
        # The SMP lookup and the submission are network calls: commit only.
        "recipient_lookup": "on_commit",
      },
    )

  return await _submit_staged_document(ctx, transport, invoice, company, document, was_draft, refuse)


async def _submit_staged_document(
  ctx: PeppolOperationContext,
  transport: PeppolTransport,
  invoice: dict[str, Any],
  company: dict[str, Any],
  document: dict[str, Any],
  was_draft: bool,
  refuse: Any,
) -> OperationOutcome:
  session, company_id, user_id, log = ctx.session, ctx.company_id, ctx.user_id, ctx.log
  invoice_id = str(invoice["id"])
  provider = transport.provider
  # The transport's own label: the first event writes it on the row for good, and the lifecycle RPC refuses a later
  # event (a poll, a webhook) that carries another one.
  tenant_id = transport.tenant_id
  recipient = _participant(document["recipient"])

  def result(delivery: dict[str, Any], **rest: Any) -> dict[str, Any]:
    return {
      "invoice_id": invoice_id,
      "invoice_number": invoice.get("invoice_number"),
      "invoice_status": invoice.get("status"),
      "delivery": delivery,
      "already_submitted": False,
      "recipient": None,
      "journal_entry_id": None,
      "issuance": None,
      **rest,
    }

  try:
    try:
      delivery = await stage_peppol_delivery_as_actor(session, company_id, invoice_id, user_id, document)
    except PortStub:
      raise
    except Exception as err:
      if is_fiscal_period_missing_error(err):
        return refuse("PEPPOL_FISCAL_PERIOD_MISSING", details={"invoice_date": invoice.get("invoice_date")})
      raise

    # The stage RPC answers the live delivery of this exact document, or a new one after a failed or no_route
    # delivery (those are history). A live delivery is terminal only as the buyer's business response, read before
    # "already submitted": a refused invoice is never sent again, an accepted one is delivered. A failed or no_route
    # row comes back only from a database without 20260930100000; it is refused, never sent over.
    if delivery.get("terminal_at") and delivery.get("status") != "business_accepted":
      return _failure(
        "PEPPOL_BUSINESS_REJECTED" if delivery.get("status") == "business_rejected" else "PEPPOL_SUBMISSION_REJECTED",
        details={"status": delivery.get("status"), "detail": delivery.get("status_detail")},
      )
    if delivery.get("provider_submission_id"):
      # Exact XML already handed to the network: idempotent replay, never a second transmission.
      return OperationOutcome(ok=True, data=result(delivery, already_submitted=True))

    # A resend after a failed delivery replaces that submission at the access point, which would otherwise refuse the
    # same invoice number for the same receiver as a duplicate. Read before anything is issued or sent.
    replaces_submission_id = await find_replaceable_submission(session, company_id, invoice_id, provider, recipient)

    # A lookup that cannot be performed is not a lookup that answered "not registered" and never a verdict on the
    # document: the delivery stays staged, nothing terminal is recorded, and the answer is always 502 retryable.
    try:
      lookup = await transport.lookup_recipient(recipient)
    except PeppolTransportError as err:
      log.error("Peppol recipient lookup failed", error=repr(err), invoiceId=invoice_id, retryable=err.retryable, transportCode=err.code)
      return _failure("PEPPOL_LOOKUP_FAILED", details={"reason": err.detail, "code": err.code})
    if not lookup.reachable:
      return _failure("PEPPOL_RECIPIENT_NOT_REACHABLE", details={"scheme": recipient.scheme, "identifier": recipient.identifier, "reason": lookup.reason_code})
    supports_invoice = len(lookup.capabilities) == 0 or any(c.document_type_id == PEPPOL_BIS_BILLING_INVOICE_DOCUMENT_TYPE_ID for c in lookup.capabilities)
    if not supports_invoice:
      return _failure(
        "PEPPOL_RECIPIENT_NOT_REACHABLE",
        details={"scheme": recipient.scheme, "identifier": recipient.identifier, "reason": "document_type_not_supported"},
      )

    # Issue a draft BEFORE the network gets it: status sent + the verifikat, fail closed. A refused verifikat submits
    # nothing and leaves the draft, so the buyer never holds an invoice the ledger does not have.
    issued: IssueResult | None = None
    if was_draft:
      issue = await mark_invoice_sent_and_book(session, company_id=company_id, user_id=user_id, invoice=invoice, settings=company, log=log)
      if not issue.ok:
        if is_bookkeeping_error(issue.booking_error):
          return _failure(getattr(issue.booking_error, "code", None) or "", error=issue.booking_error)
        return _failure(issue.error_code or "", details={"reason": issue.reason} if issue.reason else None)
      issued = issue

    async def settle_issue_after_failed_submit() -> dict[str, Any]:
      """The network did not take the document after the draft was issued. Nothing booked: the draft is put back.
      A posted verifikat is never undone: the invoice stays issued, finished like mark-sent minus the delivery
      record. An invoice issued before this send stays as it was."""
      if issued is None:
        return {"invoice_status": invoice.get("status"), "journal_entry_id": invoice.get("journal_entry_id")}
      if not issued.journal_entry_id and await restore_unbooked_draft(session, company_id, invoice_id, log):
        return {}
      await finish_issued_invoice(
        session,
        company_id=company_id,
        user_id=user_id,
        invoice=invoice,
        settings=company,
        log=log,
        journal_entry_id=issued.journal_entry_id,
        record_delivery=False,
      )
      return {"invoice_status": "sent", "journal_entry_id": issued.journal_entry_id}

    delivery = await _record_event(
      session,
      company_id,
      _send_event(
        provider=provider,
        tenant_id=tenant_id,
        idempotency_key=delivery["idempotency_key"],
        provider_submission_id=None,
        code="recipient_lookup",
        status="recipient_verified",
        terminal=False,
        status_detail=f"{lookup.participant.scheme}:{lookup.participant.identifier}",
        occurred_at=lookup.checked_at,
        payload={"capabilities": len(lookup.capabilities)},
      ),
    )
    delivery = await _record_event(
      session,
      company_id,
      _send_event(
        provider=provider,
        tenant_id=tenant_id,
        idempotency_key=delivery["idempotency_key"],
        provider_submission_id=None,
        code="submit_attempt",
        status="submitting",
        terminal=False,
        status_detail=None,
        occurred_at=_iso_now(),
        payload={"replaces_submission_id": replaces_submission_id} if replaces_submission_id else None,
      ),
    )

    try:
      receipt = await transport.submit(
        PeppolSubmission(
          idempotency_key=delivery["idempotency_key"],
          tenant_reference=str(company_id),
          sender=_participant(document["sender"]),
          recipient=recipient,
          document_type_id=PEPPOL_BIS_BILLING_INVOICE_DOCUMENT_TYPE_ID,
          process_id=PEPPOL_BIS_BILLING_PROFILE_ID,
          filename=document["filename"],
          content_type="application/xml",
          document=document["xml"],
          document_sha256=delivery["xml_sha256"],
          replaces_submission_id=replaces_submission_id or None,
        )
      )
      provider_submission_id = receipt.provider_submission_id
      accepted_at = receipt.accepted_at
    except PortStub:
      raise
    except Exception as err:
      verdict, transport_code = _classify_submit_failure(err)
      # Only the access point's own verdict (a refusal, a duplicate invoice number) is terminal; a precondition or a
      # transient failure leaves the delivery resendable.
      retryable = verdict != "rejected"
      # The provider's own explanation is the delivery's status_detail, which the invoice page shows as the reason.
      # The adapter's error message stays in the event's raw payload and never reaches the response.
      provider_reason = err.detail[:500] if is_peppol_transport_error(err) and getattr(err, "detail", None) else None
      adapter_message = (err.message if isinstance(err, PeppolTransportError) else str(err))[:500]
      log.error("Peppol submission failed", error=repr(err), invoiceId=invoice_id, retryable=retryable, verdict=verdict, transportCode=transport_code)
      await _record_event(
        session,
        company_id,
        _send_event(
          provider=provider,
          tenant_id=tenant_id,
          idempotency_key=delivery["idempotency_key"],
          provider_submission_id=None,
          code="submit_failed" if retryable else "submit_rejected",
          status="retryable_failure" if retryable else "failed",
          terminal=not retryable,
          status_detail=provider_reason,
          occurred_at=_iso_now(),
          payload={"error": adapter_message, "code": transport_code},
        ),
      )
      issue_state = await settle_issue_after_failed_submit()
      details = {"reason": provider_reason, "code": transport_code, **issue_state}
      # The connector refused a resend because the access point has not reported the replaced delivery as failed: its
      # own code, so no client is told to check its Peppol settings.
      if transport_code == RESEND_NOT_FAILED_CODE:
        return _failure(RESEND_NOT_FAILED_CODE, details=details)
      if verdict == "precondition" and transport_code is not None:
        return _failure("PEPPOL_SEND_PRECONDITION_FAILED", message_sv=peppol_precondition_messages(transport_code).get("messageSv"), details=details)
      if transport_code == PEPPOL_DUPLICATE_INVOICE_NUMBER_CODE:
        return _failure("PEPPOL_DUPLICATE_INVOICE_NUMBER", details=details)
      # The old codes say the invoice was not sent, which holds only when the draft was put back; an invoice that
      # stays issued is told so.
      still_issued = "invoice_status" in issue_state
      if verdict == "failed":
        code = _FAILED_AFTER_ISSUE if still_issued else "PEPPOL_SUBMISSION_FAILED"
      else:
        code = _REJECTED_AFTER_ISSUE if still_issued else "PEPPOL_SUBMISSION_REJECTED"
      after_issue = peppol_after_issue_messages(code, details)
      return _failure(code, message_sv=after_issue["messageSv"] if after_issue else None, details=details)

    delivery = await _record_event(
      session,
      company_id,
      _send_event(
        provider=provider,
        tenant_id=tenant_id,
        idempotency_key=delivery["idempotency_key"],
        provider_submission_id=provider_submission_id,
        code="submit_accepted",
        status="submission_accepted",
        terminal=False,
        status_detail=None,
        occurred_at=accepted_at,
        payload={"provider_submission_id": provider_submission_id},
      ),
    )

    # The network has the document. The draft was issued before it left; finish it with the mark-sent tail (PDF
    # archived as underlag, delivery recorded, invoice.sent).
    partial_failures: list[Any] = []
    if issued is not None:
      partial_failures = [
        *issued.partial_failures,
        *await finish_issued_invoice(
          session,
          company_id=company_id,
          user_id=user_id,
          invoice=invoice,
          settings=company,
          log=log,
          journal_entry_id=issued.journal_entry_id,
          record_delivery=True,
        ),
      ]

    return OperationOutcome(
      ok=True,
      created=True,
      data=result(
        delivery,
        invoice_status="sent" if issued is not None else invoice.get("status"),
        recipient={"scheme": lookup.participant.scheme, "identifier": lookup.participant.identifier},
        journal_entry_id=issued.journal_entry_id if issued is not None else None,
        issuance={"ok": True, "partial_failures": partial_failures} if issued is not None else None,
      ),
    )
  except PortStub:
    raise
  except Exception as err:
    return _failure("INTERNAL_ERROR", error=err)


# ── Readiness ──────────────────────────────────────────────────────────────────────────────────────────────────────


def _blocker(code: str, *, field: str | None = None, message_sv: str | None = None, message_en: str | None = None) -> dict[str, Any]:
  entry = get_error_entry(code)
  return {
    "code": code,
    "field": field,
    "message_sv": message_sv or (entry.message_sv if entry else code),
    "message_en": message_en or (entry.message_en if entry else code),
  }


def _issue_blocker(issue: dict[str, Any]) -> dict[str, Any]:
  return {"code": issue["code"], "field": issue["field"], "message_sv": issue["messageSv"], "message_en": issue["messageEn"]}


async def get_invoice_peppol_readiness(ctx: PeppolOperationContext, invoice_id: str) -> OperationOutcome:
  """getInvoicePeppolReadiness: can this invoice go over Peppol, to which participant, and what is in the way. Every
  gate the send applies is evaluated and every failing one listed (the send stops at the first). Reads only; the
  recipient's registration in the Peppol network is NOT looked up (a network call the send makes on commit), so
  `ready` means "nothing on our side stops it". Success data: {invoice_id, invoice_number, invoice_status, ready,
  will_issue_invoice, sender, recipient, transport, access, blockers}."""
  session, company_id = ctx.session, ctx.company_id

  records = await fetch_peppol_record_rows(session, company_id, invoice_id)
  if not records["ok"]:
    return _failure(records["code"])
  invoice: dict[str, Any] = records["invoice"]
  company: dict[str, Any] = records["company"]
  blockers: list[dict[str, Any]] = []

  availability, _transport = _resolve_transport()
  if not availability["available"]:
    blockers.append(_blocker("PEPPOL_TRANSPORT_UNAVAILABLE", field=availability["reason"]))
  if await onboarding_service.is_sandbox_company(session, company_id):
    blockers.append(_blocker("PEPPOL_SANDBOX_NOT_ALLOWED", message_sv=PEPPOL_SANDBOX_SEND_MESSAGE_SV, message_en=PEPPOL_SANDBOX_SEND_MESSAGE_EN))
  access = await get_peppol_access_summary(session, company_id)
  if not access["send_enabled"]:
    blockers.append(_blocker("PEPPOL_ACCESS_REQUIRED"))
  elif access["remaining_sends"] == 0:
    blockers.append(_blocker("PEPPOL_SEND_LIMIT_REACHED"))

  sendable = _is_sendable_invoice(invoice)
  if not sendable:
    blockers.append(_blocker("PEPPOL_SEND_INVALID_STATUS", field="invoice.status"))

  was_draft = invoice.get("status") == "draft"
  if sendable and was_draft:
    payee_snapshot = await snapshot_invoice_payee(session, company_id, invoice, persist=False)
    if not payee_snapshot.ok:
      blockers.append(_blocker(payee_snapshot.code or "", field="invoice.payment_cash_account_id"))
    else:
      invoice["payment_details"] = payee_snapshot.payee
      if not has_required_invoice_payment_account(company, invoice):
        blockers.append(_blocker("INVOICE_SEND_PAYMENT_ACCOUNT_MISSING", field="company.payment_accounts"))

  # The files the e-faktura would carry (crm#1545), checked on the stored metadata; the send checks the bytes it reads.
  attachment_rows = await list_invoice_attachments(session, company_id, invoice_id)
  blockers.extend(
    _issue_blocker(issue) for issue in peppol_attachment_issues([(row["file_name"], row["mime_type"], row["file_size_bytes"] or 0) for row in attachment_rows])
  )

  sender: dict[str, str] | None = None
  recipient: dict[str, str] | None = None
  generated = generate_peppol_document(
    {**invoice, "invoice_number": PLACEHOLDER_INVOICE_NUMBER} if was_draft and not invoice.get("invoice_number") else invoice, company
  )
  if generated["ok"]:
    sender = generated["sender"]
    recipient = generated["recipient"]
  elif generated["reason"] == "customer_missing":
    blockers.append(
      _blocker("VALIDATION_ERROR", field="invoice.customer", message_sv=PEPPOL_CUSTOMER_MISSING_MESSAGE_SV, message_en=PEPPOL_CUSTOMER_MISSING_MESSAGE_EN)
    )
  else:
    blockers.extend(_issue_blocker(issue) for issue in generated["issues"])

  return OperationOutcome(
    ok=True,
    data={
      "invoice_id": invoice["id"],
      "invoice_number": invoice.get("invoice_number"),
      "invoice_status": invoice.get("status"),
      "ready": len(blockers) == 0,
      "will_issue_invoice": was_draft,
      "sender": sender,
      "recipient": recipient,
      "transport": {
        "available": availability["available"],
        "provider": availability["provider"] if availability["available"] else None,
        "reason": None if availability["available"] else availability["reason"],
      },
      "access": {
        "status": access["status"],
        "send_enabled": access["send_enabled"],
        "max_sends": access["max_sends"],
        "sent_count": access["sent_count"],
        "remaining_sends": access["remaining_sends"],
      },
      "blockers": blockers,
    },
  )


# ── Deliveries ─────────────────────────────────────────────────────────────────────────────────────────────────────


async def list_invoice_peppol_deliveries(session: AsyncSession, company_id: UUID | str, invoice_id: str) -> OperationOutcome:
  """listInvoicePeppolDeliveries: {deliveries, transport, access}, or INVOICE_NOT_FOUND / INTERNAL_ERROR."""
  try:
    async with session.begin_nested():
      invoice = await select_invoice_columns(session, invoice_id, company_id, "i.id")
  except DBAPIError:
    invoice = None
  if invoice is None:
    return OperationOutcome(ok=False, code="INVOICE_NOT_FOUND")

  try:
    deliveries = await list_peppol_deliveries_for_invoice(session, company_id, invoice_id)
    access = await get_peppol_access_summary(session, company_id)
  except Exception as e:
    return OperationOutcome(ok=False, code="INTERNAL_ERROR", error=e)
  return OperationOutcome(ok=True, data={"deliveries": deliveries, "transport": get_peppol_transport_availability(), "access": access})
