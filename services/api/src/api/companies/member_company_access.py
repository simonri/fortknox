"""Which client companies a byrå team member reaches (port of src/lib/company/member-company-access.ts, ported early by
tenancy.delta.02; migration 20261028110000): every company of the team (team_members.all_companies, the default), or
only the chosen ones. Owners and admins always have every company; only a member can be limited.

set_team_member_companies (Accounted's SQL function, disposition python_service) is ported here as the one write.
"""

from collections.abc import Sequence
from typing import Annotated, Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.zod import ZString, max_len, min_len, transform, uuid

# Upper bound on one choice; a byrå's whole client list fits well inside it.
MAX_CHOSEN_COMPANIES = 1000

# Max ids per IN filter (mirrors lib/worklist IN_CLAUSE_CHUNK, the PostgREST URL bound).
IN_CLAUSE_CHUNK = 150


def _dedupe(ids: list[str]) -> list[str]:
  return list(dict.fromkeys(ids))


# ChosenCompanyIdsSchema: the chosen companies in a request body, at least one, duplicates dropped. Choosing no company
# is not a state; removing the member is.
type ChosenCompanyIds = Annotated[list[Annotated[ZString, uuid()]], min_len(1), max_len(MAX_CHOSEN_COMPANIES), transform(_dedupe)]

# The route message when a chosen company is not one of the team's clients.
COMPANIES_OUTSIDE_TEAM_MESSAGE = "Ett eller flera bolag hör inte till byrån."

# The route message when someone tries to limit an owner or admin.
MANAGERS_HAVE_ALL_COMPANIES_MESSAGE = "Ägare och administratörer når alltid alla bolag."


async def filter_team_client_company_ids(session: AsyncSession, team_id: Any, company_ids: Sequence[str]) -> list[str]:
  """filterTeamClientCompanyIds: the ids that are non-archived client companies of the team, in input order. Raises on a
  failed read."""
  found: set[str] = set()
  for start in range(0, len(company_ids), IN_CLAUSE_CHUNK):
    chunk = list(company_ids[start : start + IN_CLAUSE_CHUNK])
    rows = await session.execute(
      text("SELECT id FROM companies WHERE team_id = :t AND archived_at IS NULL AND id = ANY(CAST(:ids AS uuid[]))"),
      {"t": team_id, "ids": chunk},
    )
    found.update(str(r.id) for r in rows)
  return [i for i in company_ids if i in found]


class TeamMemberNotFoundError(Exception):
  """set_team_member_companies: team member not found (P0002)."""


class TeamMemberCompaniesRefusedError(Exception):
  """set_team_member_companies refused the choice (22023): an owner or admin, or a company that is not a client."""


async def set_team_member_companies(session: AsyncSession, team_member_id: Any, company_ids: Sequence[str] | None) -> None:
  """set_team_member_companies(p_team_member_id, p_company_ids): which client companies a member reaches. None gives
  every company again (the all_companies sync adds the missing rows); a list limits the member to exactly those team
  companies. Only team-sourced company_members rows move: a membership added directly on a company stays. No
  authorization of its own: the team routes check the caller is team owner or admin."""
  member = (await session.execute(text("SELECT id, team_id, user_id, role FROM team_members WHERE id = :id FOR UPDATE"), {"id": team_member_id})).first()
  if member is None:
    raise TeamMemberNotFoundError("set_team_member_companies: team member not found")

  if company_ids is None:
    await session.execute(text("UPDATE team_members SET all_companies = true WHERE id = :id AND NOT all_companies"), {"id": member.id})
    return

  if member.role != "member":
    raise TeamMemberCompaniesRefusedError("set_team_member_companies: owners and admins have every company")

  ids = list(company_ids)
  outside = (
    await session.execute(
      text("""
        SELECT 1 FROM unnest(CAST(:ids AS uuid[])) AS chosen(id)
        WHERE NOT EXISTS (SELECT 1 FROM companies c WHERE c.id = chosen.id AND c.team_id = :t AND c.archived_at IS NULL)
        LIMIT 1
      """),
      {"ids": ids, "t": member.team_id},
    )
  ).first()
  if outside is not None:
    raise TeamMemberCompaniesRefusedError("set_team_member_companies: company is not a client of this team")

  await session.execute(text("UPDATE team_members SET all_companies = false WHERE id = :id AND all_companies"), {"id": member.id})
  await session.execute(
    text("""
      DELETE FROM company_members cm
      WHERE cm.user_id = :u AND cm.source = 'team' AND cm.company_id <> ALL (CAST(:ids AS uuid[]))
        AND cm.company_id IN (SELECT c.id FROM companies c WHERE c.team_id = :t AND c.archived_at IS NULL)
    """),
    {"u": member.user_id, "ids": ids, "t": member.team_id},
  )
  await session.execute(
    text("""
      INSERT INTO company_members (company_id, user_id, role, source)
      SELECT DISTINCT chosen.id, CAST(:u AS uuid), 'member', 'team' FROM unnest(CAST(:ids AS uuid[])) AS chosen(id)
      ON CONFLICT (company_id, user_id) DO NOTHING
    """),
    {"u": member.user_id, "ids": ids},
  )
