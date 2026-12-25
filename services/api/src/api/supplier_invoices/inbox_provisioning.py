"""A company's shared inbox address (port of src/extensions/general/invoice-inbox/lib/inbox-provisioning.ts).
The first address is provisioned with the company by the kept auto_provision_company_inbox trigger."""

from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.common.js_error import database_error_fields, error_message
from api.documents import repository
from api.supplier_invoices import service as purchasing


def compose_inbox_address(local_part: str, domain: str) -> str:
  return f"{local_part}@{domain}"


async def get_active_inbox(session: AsyncSession, company_id: UUID | str) -> dict[str, Any] | None:
  fetched = await repository.fetch(session, "SELECT * FROM company_inboxes WHERE company_id = CAST(:c AS uuid) AND status = 'active'", {"c": str(company_id)})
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


def inbox_receives_mail(status: str | None) -> bool:
  """The statuses the inbound webhook files mail for: the company's address and the earlier addresses a rename kept
  (rename_company_inbox). A deprecated or blocked address answers 410."""
  return status in ("active", "previous")


async def list_previous_inboxes(session: AsyncSession, company_id: UUID | str) -> list[str]:
  """The earlier addresses a rename kept, which still receive. Oldest first."""
  fetched = await repository.fetch(
    session,
    "SELECT local_part FROM company_inboxes WHERE company_id = CAST(:c AS uuid) AND status = 'previous' ORDER BY created_at ASC",
    {"c": str(company_id)},
  )
  if fetched.error is not None:
    raise RuntimeError(f"Failed to load previous inboxes: {fetched.error.get('message')}")
  return [str(row["local_part"]) for row in fetched.rows]


async def stop_previous_inbox(session: AsyncSession, company_id: UUID | str, local_part: str) -> bool:
  """Stop one earlier address a rename kept (crm#1209): it becomes 'deprecated', the status rotation leaves behind, so
  the inbound webhook answers 410 from then on and the address leaves the list. What already came in through it stays.
  Only a 'previous' row of this company matches: the active address is never stopped here (rotation is the tool for
  that). The row stays, so the address is never handed to another company. False when no such address."""
  fetched = await repository.fetch(
    session,
    """
      UPDATE company_inboxes SET status = 'deprecated', deprecated_at = now()
       WHERE company_id = CAST(:c AS uuid) AND status = 'previous' AND local_part = :l RETURNING id
    """,
    {"c": str(company_id), "l": local_part},
  )
  if fetched.error is not None:
    raise RuntimeError(f"Failed to stop inbox address: {fetched.error.get('message')}")
  return len(fetched.rows) > 0


class InboxRenameRefused(Exception):
  """Why rename_company_inbox refused: the address already carries the company's name (PT409), or there is no active
  address to rename (P0002)."""

  def __init__(self, reason: Literal["unchanged", "no_active_inbox"], message: str) -> None:
    super().__init__(message)
    self.reason = reason
    self.message = message
    self.name = "InboxRenameRefused"


async def rename_company_inbox(session: AsyncSession, company_id: UUID | str) -> dict[str, Any]:
  """A new address with the company's current name, while the old one keeps receiving as 'previous' (crm#1334). One
  transaction in the rename_company_inbox RPC, gated to owner/admin like rotation."""
  try:
    async with session.begin_nested():
      row = await purchasing.rename_company_inbox(session, UUID(str(company_id)))
  except Exception as err:
    code = (database_error_fields(err) or {}).get("code")
    if code == "PT409":
      raise InboxRenameRefused("unchanged", error_message(err)) from err
    if code == "P0002":
      raise InboxRenameRefused("no_active_inbox", error_message(err)) from err
    raise RuntimeError(f"Failed to rename inbox: {error_message(err) or 'no data'}") from err
  return pg_row(row)
