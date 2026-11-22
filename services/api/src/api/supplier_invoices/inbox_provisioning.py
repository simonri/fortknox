"""A company's shared inbox address (port of src/extensions/general/invoice-inbox/lib/inbox-provisioning.ts, ported
early by purchasing.api.02 for GET /inbox/address and POST /inbox/rotate; its test file stays purchasing.api.03's).
The first address is provisioned with the company by the kept auto_provision_company_inbox trigger."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.common.js_error import error_message
from api.documents import repository
from api.supplier_invoices import service as purchasing


def compose_inbox_address(local_part: str, domain: str) -> str:
  return f"{local_part}@{domain}"


async def get_active_inbox(session: AsyncSession, company_id: UUID | str) -> dict[str, Any] | None:
  fetched = await repository.fetch(
    session, "SELECT * FROM company_inboxes WHERE company_id = CAST(:c AS uuid) AND status = 'active'", {"c": str(company_id)}
  )
  if fetched.error is not None:
    raise RuntimeError(f"Failed to load inbox: {fetched.error.get('message')}")
  if len(fetched.rows) > 1:
    # .maybeSingle() on several rows is PostgREST's PGRST116 error.
    raise RuntimeError("Failed to load inbox: JSON object requested, multiple (or no) rows returned")
  return pg_row(fetched.rows[0]) if fetched.rows else None


async def rotate_company_inbox(session: AsyncSession, company_id: UUID | str) -> dict[str, Any]:
  """Retire the active address and create a new one, in one transaction (the rotate_company_inbox RPC), so the
  company is never left without an active inbox."""
  try:
    async with session.begin_nested():
      row = await purchasing.rotate_company_inbox(session, UUID(str(company_id)))
  except Exception as err:
    raise RuntimeError(f"Failed to rotate inbox: {error_message(err) or 'no data'}") from err
  if not row:
    raise RuntimeError("Failed to rotate inbox: RPC returned no row")
  return pg_row(row)
