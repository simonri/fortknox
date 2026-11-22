"""Peppol services. Stubs for the parts other modules need before peppol is ported (PLAN 4.10)."""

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
