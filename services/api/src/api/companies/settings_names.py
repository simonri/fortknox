"""The display names of companies (port of src/lib/company/settings-names.ts, tenancy.api.06), ported early by
tenancy.api.05 for the byrå tasks (api.teams.tasks.load)."""

from collections.abc import Iterable
from typing import TypedDict
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

# Ids per `.in()` filter: they travel in the query string (same bound as lib/portfolio and lib/clients).
IN_CLAUSE_CHUNK = 150


class CompanySettingsName(TypedDict):
  company_id: str
  company_name: str | None


async def fetch_company_settings_names(session: AsyncSession, company_ids: Iterable[str | UUID], *, as_user: bool = True) -> list[CompanySettingsName]:
  """The display names (company_settings.company_name) of the given companies.

  With `as_user` the read keeps company_settings' SELECT policies (the caller's own memberships, invoicer ones
  included); without it it reads as the service role did. A failed read contributes no names (the caller falls back
  to companies.name), as the TS did."""
  ids = list(dict.fromkeys(str(i) for i in company_ids))
  if not ids:
    return []
  # company_settings_select (user_company_ids()) and company_settings_select_invoicer (invoicer_company_ids()): together
  # every live company the caller is a member of, in any role.
  rls = (
    """ AND company_id IN (
      SELECT cm.company_id FROM company_members cm JOIN companies c ON c.id = cm.company_id
      WHERE cm.user_id = app.current_user_id() AND c.archived_at IS NULL
    )"""
    if as_user
    else ""
  )
  statement = text(f"SELECT company_id::text AS company_id, company_name FROM company_settings WHERE company_id = ANY(:ids){rls}").bindparams(
    bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=False)))
  )
  names: list[CompanySettingsName] = []
  for start in range(0, len(ids), IN_CLAUSE_CHUNK):
    try:
      async with session.begin_nested():
        rows = (await session.execute(statement, {"ids": ids[start : start + IN_CLAUSE_CHUNK]})).all()
    except SQLAlchemyError:
      continue
    names.extend({"company_id": r.company_id, "company_name": r.company_name} for r in rows)
  return names
