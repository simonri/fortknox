"""The statutory evidence export and the retention redaction of invoice deliveries (db_objects: invoicing), ported from
their plpgsql bodies by invoicing.api.06:

- `export_invoice_delivery_evidence` (python_service, 20260723003000): the company's exact delivery rows, payload
  included, for owner/admin audit exports. The RPC let the service role through and refused (42501) a caller without
  auth.uid(), a company other than the caller's active company (current_active_company_id(), dropped with RLS: here the
  active-company resolver the request context uses) and a member below admin. The service role is the user-less server
  path (api.common.db context without a user, DECISIONS platform.tests.02).
- `redact_expired_invoice_delivery_pii` (python_job, 20260803224000, the pg_cron job `15 3 * * *`): clears the
  recipient, message and provider PII of terminal email deliveries whose retention has expired, keeping the aggregate
  outcome. The enforce_invoice_delivery_immutability trigger allows exactly this transition (pii_redacted_at set once).
"""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code, pg_error_message, pg_row
from api.common.db import current_db_context
from api.companies.active_company import get_active_company_id
from api.parties.rpc import RpcError


async def export_invoice_delivery_evidence(session: AsyncSession, company_id: UUID | str) -> list[dict[str, Any]]:
  ctx = current_db_context(session)
  user_id = ctx.user_id if ctx is not None else None
  try:
    async with session.begin_nested():
      if user_id is not None:
        authorized = str(await get_active_company_id(session, user_id)) == str(company_id)
        if authorized:
          authorized = (
            await session.execute(
              text("""
                SELECT 1 FROM company_members AS cm
                WHERE cm.company_id = CAST(:c AS uuid) AND cm.user_id = :u AND cm.role IN ('owner', 'admin')
              """),
              {"c": str(company_id), "u": user_id},
            )
          ).first() is not None
        if not authorized:
          raise RpcError("owner or admin role required to export invoice delivery evidence", "42501")
      rows = await session.execute(text("SELECT d.* FROM public.invoice_deliveries d WHERE d.company_id = CAST(:c AS uuid)"), {"c": str(company_id)})
      return [pg_row(r) for r in rows.mappings()]
  except DBAPIError as e:
    raise RpcError(pg_error_message(e), pg_error_code(e) or "P0001") from e


async def redact_expired_invoice_delivery_pii(session: AsyncSession) -> int:
  """The number of deliveries redacted."""
  result = await session.execute(
    text("""
      UPDATE public.invoice_deliveries
      SET to_addresses = '{}',
          cc_addresses = '{}',
          bcc_addresses = '{}',
          reply_to = NULL,
          from_name = NULL,
          subject = NULL,
          body_text = NULL,
          body_html = NULL,
          provider_message_id = NULL,
          provider_status_detail = NULL,
          provider_recipient_statuses = '{}'::jsonb,
          attachment_filename = NULL,
          attachment_sha256 = NULL,
          pii_redacted_at = now()
      WHERE channel = 'email'
        AND status IN ('sent', 'failed')
        AND pii_redacted_at IS NULL
        AND retention_expires_at <= CURRENT_DATE
    """)
  )
  return result.rowcount  # type: ignore[attr-defined]
