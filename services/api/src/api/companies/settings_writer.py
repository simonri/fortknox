"""The one write of company_settings columns a door makes on behalf of a person or a key, outside the settings save
itself (port of src/lib/company/settings-writer.ts; ported early by tenancy.delta.02 for the logo and invoice-font
routes).

company_settings is an owner's or admin's table. Accounted's RLS refused a member's UPDATE without a word (zero rows,
no error), and its service-role doors did not check at all. Here the role is asked on every door, and a write that
matched no row answers as a failure.
"""

from typing import Any
from uuid import UUID

from sqlalchemy import column, table, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import service as operations
from api.companies.settings_service import SettingsOutcome, read_settings_row

ADMIN_MESSAGE = "Bara företagets ägare eller en administratör kan ändra företagsinställningarna."


async def require_settings_admin(session: AsyncSession, user_id: UUID, company_id: UUID) -> SettingsOutcome | None:
  """requireSettingsAdmin: None for an owner or admin, else the refusal a member gets at every door."""
  denied = await operations.require_company_admin(session, user_id, company_id, ADMIN_MESSAGE)
  if denied is None:
    return None

  def field(name: str) -> Any:
    return denied.get(name) if isinstance(denied, dict) else getattr(denied, name, None)

  return SettingsOutcome(ok=False, code=field("code"), message_sv=field("messageSv") or field("message_sv"), details=field("details"))


async def write_company_settings(session: AsyncSession, user_id: UUID, company_id: UUID, columns: dict[str, Any]) -> SettingsOutcome:
  """writeCompanySettings: write these columns on the company's settings row and answer the row as it now stands
  (`data`). A None value clears its column."""
  denied = await require_settings_admin(session, user_id, company_id)
  if denied is not None:
    return denied

  settings = table("company_settings", column("company_id"), *(column(name) for name in columns))
  try:
    async with session.begin_nested():
      updated = (await session.execute(update(settings).where(settings.c.company_id == company_id).values(**columns).returning(settings.c.company_id))).first()
      row = await read_settings_row(session, company_id) if updated is not None else None
  except SQLAlchemyError as e:
    return SettingsOutcome(ok=False, code="UNKNOWN_ERROR", error=e)
  if row is None:
    return SettingsOutcome(ok=False, code="NOT_FOUND", message_sv="Inställningarna hittades inte.", details={"resource": "company_settings"})
  return SettingsOutcome(ok=True, data=row)
