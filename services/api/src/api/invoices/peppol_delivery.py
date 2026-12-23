"""src/lib/invoices/peppol-delivery.ts (begun early by invoicing.api.01, finished by invoicing.api.09): the Peppol
delivery records.

Accounted read peppol_deliveries with the service role (the table is not granted to authenticated) after the caller
had established membership; the request session reads it here, with the company filter explicit. The lifecycle RPCs
(stage_peppol_delivery*, record_peppol_delivery_event, record_peppol_delivery_evidence,
list_peppol_delivery_summaries) are the peppol module's (api.peppol.service).
"""

import hashlib
import re
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message, pg_row
from api.common.port_stub import PortStub
from api.invoices.peppol_bis_billing import PEPPOL_BIS_BILLING_CUSTOMIZATION_ID, PEPPOL_BIS_BILLING_PROFILE_ID, is_peppol_preview_xml
from api.invoices.peppol_transport import PeppolDeliveryEvidence, PeppolParticipant, PeppolVerifiedEvent
from api.peppol import service as peppol_service

DELIVERY_SUMMARY_COLUMNS = """id, idempotency_key, recipient_scheme, recipient_identifier, xml_sha256, provider, provider_submission_id,
  status, status_at, status_detail, submitted_at, terminal_at, evidence_retrieved_at, created_at"""


def describe_error(err: object) -> str:
  """Error text for a peppol_* row's failure column: message or str(err), capped at 500 chars."""
  message = getattr(err, "message", None)
  return (message if isinstance(message, str) else str(err))[:500]


def sha256_hex(value: str | bytes) -> str:
  return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


_FISCAL_PERIOD_RETENTION = re.compile(r"fiscal period retention basis", re.IGNORECASE)


def is_fiscal_period_missing_error(err: object) -> bool:
  """stage_peppol_delivery raises P0002 with this text when no fiscal period covers the invoice date: the delivery
  row carries the period's retention basis (BFL 7 kap.) and cannot exist without one."""
  code = getattr(err, "code", None)
  message = getattr(err, "message", None)
  return code == "P0002" and isinstance(message, str) and _FISCAL_PERIOD_RETENTION.search(message) is not None


def _refuse_preview_document(document: Mapping[str, Any]) -> None:
  """A draft preview (accounted#44) carries a placeholder invoice number and OCR: it is for reading, never for a delivery
  row, and so never for the network (every send stages first). Checked on the flag and on the XML itself."""
  if document.get("preview") or is_peppol_preview_xml(document["xml"]):
    raise RuntimeError("A Peppol draft preview cannot be staged for delivery")


async def stage_peppol_delivery_as_actor(
  session: AsyncSession, company_id: UUID | str, invoice_id: str, actor_id: UUID | str | None, document: Mapping[str, Any]
) -> dict[str, Any]:
  """Stage the generated document (stage_peppol_delivery_as_actor: the named actor must be a non-viewer member). The
  dashboard's stage_peppol_delivery is the same call with the request's user as the actor (auth.uid())."""
  _refuse_preview_document(document)
  staged = await peppol_service.stage_peppol_delivery_as_actor(
    session,
    actor_id=actor_id,
    company_id=company_id,
    invoice_id=invoice_id,
    recipient_scheme=document["recipient"]["scheme"],
    recipient_identifier=document["recipient"]["identifier"],
    customization_id=PEPPOL_BIS_BILLING_CUSTOMIZATION_ID,
    profile_id=PEPPOL_BIS_BILLING_PROFILE_ID,
    filename=document["filename"],
    xml_payload=document["xml"],
    xml_sha256=sha256_hex(document["xml"]),
  )
  if not staged:
    raise RuntimeError("Failed to stage Peppol delivery: no data returned")
  return staged


async def list_peppol_deliveries_for_invoice(session: AsyncSession, company_id: UUID | str, invoice_id: str) -> list[dict[str, Any]]:
  """The deliveries of one invoice, newest first. Same columns as list_peppol_delivery_summaries: never the XML."""
  try:
    rows = await session.execute(
      text(f"""
        SELECT {DELIVERY_SUMMARY_COLUMNS} FROM peppol_deliveries
        WHERE company_id = CAST(:c AS uuid) AND invoice_id = CAST(:i AS uuid) ORDER BY created_at DESC
      """),
      {"c": str(company_id), "i": invoice_id},
    )
  except Exception as e:
    raise RuntimeError(f"Failed to list Peppol deliveries: {e}") from e
  return [pg_row(r) for r in rows.mappings().all()]


async def stage_peppol_delivery(
  session: AsyncSession, company_id: UUID | str, invoice_id: str, user_id: UUID | str, document: Mapping[str, Any]
) -> dict[str, Any]:
  """stagePeppolDelivery: the dashboard's stage_peppol_delivery RPC, which is stage_peppol_delivery_as_actor with the
  signed-in user (auth.uid()) as the actor."""
  return await stage_peppol_delivery_as_actor(session, company_id, invoice_id, user_id, document)


# Delivery states that are history: the same document stages a new delivery (the live-row index of 20260930100000)
# and a resend replaces the submission they hold at the access point.
SUPERSEDED_DELIVERY_STATUSES = frozenset({"failed", "no_route"})


async def find_replaceable_submission(
  session: AsyncSession, company_id: UUID | str, invoice_id: str, provider: str, recipient: PeppolParticipant
) -> str | None:
  """The submission a resend replaces (PeppolSubmission.replaces_submission_id): the latest submission this provider
  accepted for the invoice and this recipient, when its delivery then failed or had no route. None when nothing was
  submitted to this recipient, and when the latest submission is still live: a document the network is delivering is
  never overwritten. A submission id means something only to the provider that issued it, for the receiver it was
  addressed to."""
  try:
    latest = (
      (
        await session.execute(
          text("""
            SELECT provider_submission_id, status FROM peppol_deliveries
            WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND invoice_id = CAST(CAST(:i AS text) AS uuid) AND provider = :p
              AND recipient_scheme = :scheme AND recipient_identifier = :identifier AND provider_submission_id IS NOT NULL
            ORDER BY submitted_at DESC NULLS LAST, created_at DESC
            LIMIT 1
          """),
          {"c": str(company_id), "i": str(invoice_id), "p": provider, "scheme": recipient.scheme, "identifier": recipient.identifier},
        )
      )
      .mappings()
      .first()
    )
  except DBAPIError as e:
    raise RuntimeError(f"Failed to read the previous Peppol submission: {pg_error_message(e)}") from e
  if latest is not None and latest["provider_submission_id"] and latest["status"] in SUPERSEDED_DELIVERY_STATUSES:
    return latest["provider_submission_id"]
  return None


def _rpc_error_message(err: Exception) -> str:
  """error.message of a refused RPC: the database's own message, or the ported function's RAISE text."""
  if isinstance(err, DBAPIError):
    return pg_error_message(err)
  message = getattr(err, "message", None)
  return message if isinstance(message, str) else str(err)


async def list_peppol_delivery_summaries(session: AsyncSession, company_id: UUID | str, invoice_id: str) -> list[dict[str, Any]]:
  """listPeppolDeliverySummaries: the list_peppol_delivery_summaries RPC (a member's read of one invoice's
  deliveries, never the XML)."""
  try:
    data = await peppol_service.list_peppol_delivery_summaries(session, company_id=company_id, invoice_id=invoice_id)
  except PortStub:
    raise
  except Exception as e:
    raise RuntimeError(f"Failed to list Peppol deliveries: {_rpc_error_message(e)}") from e
  return list(data or [])


async def persist_verified_peppol_event(session: AsyncSession, company_id: UUID | str, event: PeppolVerifiedEvent) -> dict[str, Any]:
  """Record one verified provider event on its delivery through the append-only, deduplicated lifecycle RPC
  (record_peppol_delivery_event); the delivery summary after it."""
  if not event.idempotency_key:
    raise RuntimeError("Peppol event idempotency key must be resolved before it is recorded")
  try:
    data = await peppol_service.record_peppol_delivery_event(
      session,
      company_id=company_id,
      idempotency_key=event.idempotency_key,
      provider=event.provider,
      provider_tenant_id=event.provider_tenant_id,
      provider_submission_id=event.provider_submission_id,
      provider_event_id=event.provider_event_id,
      provider_event_code=event.event_code,
      normalized_status=event.normalized_status,
      is_terminal=event.is_terminal,
      detail=event.detail,
      raw_payload=event.raw_payload,
      event_sha256=event.event_sha256,
      verification_method=event.verification_method,
      occurred_at=event.occurred_at,
    )
  except PortStub:
    raise
  except Exception as e:
    raise RuntimeError(f"Failed to record Peppol event: {_rpc_error_message(e)}") from e
  if not data:
    raise RuntimeError("Failed to record Peppol event: unknown error")
  return data


async def persist_peppol_evidence(session: AsyncSession, company_id: UUID | str, idempotency_key: str, evidence: PeppolDeliveryEvidence) -> str:
  """Record one evidence item on its delivery (record_peppol_delivery_evidence); the evidence row's id."""
  try:
    data = await peppol_service.record_peppol_delivery_evidence(
      session,
      company_id=company_id,
      idempotency_key=idempotency_key,
      provider=evidence.provider,
      evidence_type=evidence.evidence_type,
      evidence_payload=evidence.payload,
      document_payload=evidence.exact_document,
      document_sha256=evidence.exact_document_sha256,
      evidence_sha256=evidence.evidence_sha256,
      retrieved_at=evidence.retrieved_at,
    )
  except PortStub:
    raise
  except Exception as e:
    raise RuntimeError(f"Failed to record Peppol evidence: {_rpc_error_message(e)}") from e
  if not data:
    raise RuntimeError("Failed to record Peppol evidence: unknown error")
  return data
