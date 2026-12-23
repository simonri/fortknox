"""The `list_invoice_delivery_summaries` RPC (db_objects: invoicing, python_service; invoicing.api.01), ported from its
plpgsql body: an invoice's deliveries with the recipients masked to their domain inside the database boundary.

The RPC refused (42501) a caller without auth.uid(), a company other than the caller's active company
(current_active_company_id(), dropped with RLS: here the active-company resolver the request context uses) and a
non-member. The acting user is the session's (api.common.db context).

`list_invoice_delivery_summaries_for_service` (20260803224000, ported by invoicing.tests.01) is its service-role
sibling for the MCP server, which acts for an API key's company on a cookieless client: it takes the acting user
explicitly and re-verifies the membership (any role, viewers included). Accounted refused a caller whose auth.role()
was not service_role; here that caller is a signed-in session (a user actor). Every other door (API key, MCP, agent,
cron, no context) ran on the service-role client, so it is served even though its context carries the key owner.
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

_MASKED = """ARRAY(
  SELECT CASE WHEN recipient.address ~ '^[^@]+@[^@]+$' THEN '***@' || split_part(recipient.address, '@', 2) ELSE '***' END
  FROM unnest(delivery.{column}) WITH ORDINALITY AS recipient(address, position)
  ORDER BY recipient.position
)"""


async def list_invoice_delivery_summaries(session: AsyncSession, company_id: UUID | str, invoice_id: UUID | str) -> list[dict[str, Any]]:
  ctx = current_db_context(session)
  user_id = ctx.user_id if ctx is not None else None
  try:
    async with session.begin_nested():
      authorized = user_id is not None and str(await get_active_company_id(session, user_id)) == str(company_id)
      if authorized:
        authorized = (
          await session.execute(
            text("SELECT 1 FROM company_members AS member WHERE member.company_id = CAST(:c AS uuid) AND member.user_id = :u"),
            {"c": str(company_id), "u": user_id},
          )
        ).first() is not None
      if not authorized:
        raise RpcError("not authorized to list invoice delivery summaries", "42501")
      return await _summaries(session, company_id, invoice_id)
  except DBAPIError as e:
    raise RpcError(pg_error_message(e), pg_error_code(e) or "P0001") from e


async def list_invoice_delivery_summaries_for_service(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str | None, invoice_id: UUID | str
) -> list[dict[str, Any]]:
  ctx = current_db_context(session)
  try:
    async with session.begin_nested():
      if ctx is not None and ctx.user_id is not None and ctx.actor_type in (None, "user"):
        raise RpcError("invoice delivery summaries require a server-controlled service role", "42501")
      member = (
        user_id is not None
        and (
          await session.execute(
            text("SELECT 1 FROM company_members AS member WHERE member.company_id = CAST(:c AS uuid) AND member.user_id = CAST(:u AS uuid)"),
            {"c": str(company_id), "u": str(user_id)},
          )
        ).first()
        is not None
      )
      if not member:
        raise RpcError("invoice delivery reader is not a company member", "42501")
      return await _summaries(session, company_id, invoice_id)
  except DBAPIError as e:
    raise RpcError(pg_error_message(e), pg_error_code(e) or "P0001") from e


async def _summaries(session: AsyncSession, company_id: UUID | str, invoice_id: UUID | str) -> list[dict[str, Any]]:
  """Both functions' RETURN QUERY: To/CC masked to ***@domain, address local parts masked in the provider reason, and
  no payload or BCC column in the shape at all. Preparing reservations stay invisible."""
  rows = await session.execute(
    text(f"""
      SELECT
        delivery.id, delivery.channel, delivery.status,
        {_MASKED.format(column="to_addresses")} AS to_addresses,
        {_MASKED.format(column="cc_addresses")} AS cc_addresses,
        delivery.provider, delivery.provider_status, delivery.provider_status_at,
        regexp_replace(delivery.provider_status_detail, '[A-Za-z0-9._%+-]+@', '***@', 'g') AS provider_status_detail,
        delivery.provider_recipient_statuses, delivery.error_code, delivery.document_attachment_id,
        delivery.attachment_filename, delivery.sent_at, delivery.failed_at, delivery.created_at
      FROM public.invoice_deliveries AS delivery
      WHERE delivery.company_id = CAST(:c AS uuid) AND delivery.invoice_id = CAST(:i AS uuid) AND delivery.status <> 'preparing'
      ORDER BY delivery.created_at DESC
    """),
    {"c": str(company_id), "i": str(invoice_id)},
  )
  return [pg_row(r) for r in rows.mappings()]
