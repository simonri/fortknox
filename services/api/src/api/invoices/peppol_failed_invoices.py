"""src/lib/invoices/peppol-failed-invoices.ts (ported early by invoicing.api.01) and the `peppol_failed_invoice_ids`
RPC (db_objects: invoicing, python_service), its SQL body run as one statement.

Invoices whose latest Peppol delivery failed. The Att göra row "Peppol-leveranser som misslyckades" and the invoice
list's "Peppol misslyckades" chip read this one definition, so the count and the chips cannot disagree. An invoice
counts while its newest delivery is 'failed' or 'no_route' and it is still sent or overdue.

The function returned nothing unless the caller is a member of the company (user_company_ids(), kept in SQL and
reading app.current_user_id()): a session without an acting user gets nothing, as the service role did.
"""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.parties.rpc import RpcError

# At most this many ids per call (the function caps at 500).
PEPPOL_FAILED_INVOICE_LIMIT = 200


async def peppol_failed_invoice_ids(session: AsyncSession, company_id: UUID | str, limit: int | None = 200) -> list[UUID]:
  try:
    async with session.begin_nested():
      rows = await session.execute(
        text("""
          SELECT latest.invoice_id
          FROM (
            SELECT DISTINCT ON (delivery.invoice_id) delivery.invoice_id, delivery.status, delivery.created_at
            FROM public.peppol_deliveries AS delivery
            WHERE delivery.company_id = CAST(:c AS uuid)
              AND CAST(:c AS uuid) IN (SELECT public.user_company_ids())
            ORDER BY delivery.invoice_id, delivery.created_at DESC
          ) AS latest
          JOIN public.invoices AS invoice ON invoice.id = latest.invoice_id AND invoice.company_id = CAST(:c AS uuid)
          WHERE latest.status IN ('failed', 'no_route') AND invoice.status IN ('sent', 'overdue')
          ORDER BY latest.created_at DESC, latest.invoice_id
          LIMIT least(greatest(coalesce(CAST(:l AS integer), 200), 1), 500)
        """),
        {"c": str(company_id), "l": limit},
      )
      return list(rows.scalars().all())
  except DBAPIError as e:
    raise RpcError(pg_error_message(e), pg_error_code(e) or "P0001") from e


async def list_peppol_failed_invoice_ids(session: AsyncSession, company_id: UUID | str) -> list[str]:
  try:
    ids = await peppol_failed_invoice_ids(session, company_id, PEPPOL_FAILED_INVOICE_LIMIT)
  except RpcError as e:
    raise RuntimeError(f"Failed to list invoices with a failed Peppol delivery: {e.message}") from e
  return [str(i) for i in ids]
