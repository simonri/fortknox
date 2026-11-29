"""Peppol services. Stubs for the parts other modules need before peppol is ported (PLAN 4.10)."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def stage_peppol_delivery_as_actor(
  session: AsyncSession,
  *,
  actor_id: UUID | str | None,
  company_id: UUID | str,
  invoice_id: str,
  recipient_scheme: str,
  recipient_identifier: str,
  customization_id: str,
  profile_id: str,
  filename: str,
  xml_payload: str,
  xml_sha256: str,
) -> dict[str, Any]:
  """The `stage_peppol_delivery_as_actor` RPC (db_objects: peppol, python_service; `stage_peppol_delivery` is the same
  with auth.uid() as the actor), called by src/lib/invoices/peppol-delivery.ts. Stages the exact UBL as a
  peppol_deliveries row (as PostgREST JSON) plus its local 'staged' event, or returns the live delivery already staged
  for the same invoice and xml_sha256 (lower-cased). Raises RpcError 42501 'not authorized to stage Peppol delivery'
  unless the actor is a non-viewer member of the company, P0002 'invoice not found or not eligible for Peppol
  staging' for an unnumbered, cancelled or foreign invoice, and P0002 'Peppol delivery requires a fiscal period
  retention basis' when no fiscal period covers the invoice date. Stub (PLAN 4.10), needed by invoicing.api.01."""
  raise PortStub("function:stage_peppol_delivery_as_actor")


async def record_peppol_delivery_event(
  session: AsyncSession,
  *,
  company_id: UUID | str,
  idempotency_key: str,
  provider: str,
  provider_tenant_id: str | None,
  provider_submission_id: str | None,
  provider_event_id: str | None,
  provider_event_code: str,
  normalized_status: str,
  is_terminal: bool,
  detail: str | None,
  raw_payload: Mapping[str, Any],
  event_sha256: str,
  verification_method: str,
  occurred_at: str,
) -> dict[str, Any]:
  """The `record_peppol_delivery_event` RPC (db_objects: peppol, python_service, with its helper
  peppol_delivery_status_rank), called by src/lib/invoices/peppol-delivery.ts persistVerifiedPeppolEvent. Appends one
  provider event to the delivery the idempotency key names (deduplicated on the provider event and the event hash),
  moves the delivery's status forward by rank, and returns the delivery summary (list_peppol_delivery_summaries'
  columns) as PostgREST JSON. Stub (PLAN 4.10), needed by invoicing.api.09."""
  raise PortStub("function:record_peppol_delivery_event")


async def record_peppol_delivery_evidence(
  session: AsyncSession,
  *,
  company_id: UUID | str,
  idempotency_key: str,
  provider: str,
  evidence_type: str,
  evidence_payload: Mapping[str, Any],
  document_payload: str | None,
  document_sha256: str | None,
  evidence_sha256: str,
  retrieved_at: str,
) -> str:
  """The `record_peppol_delivery_evidence` RPC (db_objects: peppol, python_service), called by
  src/lib/invoices/peppol-delivery.ts persistPeppolEvidence. Appends one evidence item to the delivery the idempotency
  key names (deduplicated on the evidence hash), stamps the delivery's evidence_retrieved_at and returns the evidence
  row's id. Stub (PLAN 4.10), needed by invoicing.api.09."""
  raise PortStub("function:record_peppol_delivery_evidence")


async def list_peppol_delivery_summaries(session: AsyncSession, *, company_id: UUID | str, invoice_id: str) -> list[dict[str, Any]]:
  """The `list_peppol_delivery_summaries` RPC (db_objects: peppol, python_service), called by
  src/lib/invoices/peppol-delivery.ts listPeppolDeliverySummaries: one invoice's deliveries for a member of the
  company, newest first, without the XML payload. Stub (PLAN 4.10), needed by invoicing.api.09."""
  raise PortStub("function:list_peppol_delivery_summaries")
