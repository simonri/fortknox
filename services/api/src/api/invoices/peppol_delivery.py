"""src/lib/invoices/peppol-delivery.ts (partly ported early by invoicing.api.01): the Peppol delivery records.

Accounted read peppol_deliveries with the service role (the table is not granted to authenticated) after the caller
had established membership; the request session reads it here, with the company filter explicit.
"""

import hashlib
import re
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.invoices.peppol_bis_billing import PEPPOL_BIS_BILLING_CUSTOMIZATION_ID, PEPPOL_BIS_BILLING_PROFILE_ID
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


async def stage_peppol_delivery_as_actor(
  session: AsyncSession, company_id: UUID | str, invoice_id: str, actor_id: UUID | str | None, document: Mapping[str, Any]
) -> dict[str, Any]:
  """Stage the generated document (stage_peppol_delivery_as_actor: the named actor must be a non-viewer member). The
  dashboard's stage_peppol_delivery is the same call with the request's user as the actor (auth.uid())."""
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
