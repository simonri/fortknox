"""A user's membership in a company that is still live (port of src/lib/company/company-access.ts).

The one answer for the doors that do not run under the request's company scope: the v1 company gate, MCP routing,
/api/events, the calendar feed and the attest mail's link. Nothing else keeps an archived company out of reach there;
a session gets the same rule from user_company_ids().

Archived includes the retained source of a migration reset. Nothing here touches it: its write freeze is in the
database, and its statutory archive is read by the replacement company's owner through
/api/company/{id}/migration-reset/archive, which does not come through here. The other sanctioned reader of an archived
company is the 18-month export window of a deleted one (api.companies.deleted_company_export, terms 9.3): read only,
owners and admins, session routes only.
"""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class LiveMembership:
  role: str
  # company_settings.company_name, else companies.name; None when neither holds a name.
  company_name: str | None


def _display_name(settings_name: object, company_name: object) -> str | None:
  if isinstance(settings_name, str) and settings_name.strip():
    return settings_name
  if isinstance(company_name, str) and company_name.strip():
    return company_name
  return None


async def read_live_membership(session: AsyncSession, user_id: UUID | str, company_id: UUID | str) -> LiveMembership | None:
  """The user's membership in a company that is not archived. None when the user is not a member or the company is
  archived: the two read alike, so a door tells an outsider nothing about a deleted company. Raises when the read
  failed: "could not check" is not "no"."""
  # One query: the membership, the archived flag and both name sources (company_settings is one-to-one on company_id).
  async with session.begin_nested():
    row = (
      await session.execute(
        text("""
          SELECT cm.role, c.name, cs.company_name
          FROM company_members cm
          JOIN companies c ON c.id = cm.company_id
          LEFT JOIN company_settings cs ON cs.company_id = c.id
          WHERE cm.user_id = CAST(:u AS uuid) AND cm.company_id = CAST(:c AS uuid) AND c.archived_at IS NULL
        """),
        {"u": str(user_id), "c": str(company_id)},
      )
    ).one_or_none()
  if row is None:
    return None
  return LiveMembership(role=row.role, company_name=_display_name(row.company_name, row.name))
