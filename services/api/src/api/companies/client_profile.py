"""The profile a byrå picks for a client company when it invites the client (port of
src/lib/company/client-profile.ts, ported early by tenancy.delta.01).

Mandatory in invitation onboarding, stored on the client company (companies.profile_id), shown to the invited client
on /invite/[token] as "Din byrå har förberett: <profil>". A client company is one on a byrå team (companies.team_id,
teams.kind = 'byra'); the byrå is whoever is a member of that team. The client's own people inviting someone pick
nothing: the choice is the byrå's.

Every read answers None on any failure, as Accounted's did, so the invite flows then work as before, without the
choice. Each read runs in a savepoint so a failed one leaves the request's transaction usable.
"""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.companies.profiles import STANDARD_PROFILE_ID, ProfileId, get_profile, is_profile_id, latest_profile


@dataclass(frozen=True, slots=True)
class ClientProfileChoice:
  # The profile stored on the company; None when none is (Standard applies).
  current: ProfileId | None
  # What the invite form preselects: the stored profile, else the one company creation derived from the legal form,
  # else Standard.
  preselected: ProfileId

  def to_json(self) -> dict[str, Any]:
    return {"current": self.current, "preselected": self.preselected}


async def _is_byra_member_of(session: AsyncSession, team_id: UUID, user_id: UUID) -> bool:
  kind = (await session.execute(text("SELECT kind FROM teams WHERE id = :t"), {"t": team_id})).scalar_one_or_none()
  member = (await session.execute(text("SELECT role FROM team_members WHERE team_id = :t AND user_id = :u"), {"t": team_id, "u": user_id})).one_or_none()
  return kind == "byra" and member is not None


async def read_client_profile_choice(session: AsyncSession, company_id: UUID, user_id: UUID) -> ClientProfileChoice | None:
  """The byrå's profile choice for one client company, for a user who may invite: None unless the company is on a
  byrå team and the user is in that team. None on any failed read."""
  try:
    async with session.begin_nested():
      company = (await session.execute(text("SELECT team_id, profile_id, suggested_profile_id FROM companies WHERE id = :c"), {"c": company_id})).one_or_none()
      if company is None or company.team_id is None or not await _is_byra_member_of(session, company.team_id, user_id):
        return None
  except Exception:
    return None
  current = company.profile_id if is_profile_id(company.profile_id) else None
  suggested = company.suggested_profile_id if is_profile_id(company.suggested_profile_id) else None
  return ClientProfileChoice(current=current, preselected=current or suggested or STANDARD_PROFILE_ID)


async def store_client_profile(session: AsyncSession, company_id: UUID, profile_id: ProfileId) -> Exception | None:
  """Store the byrå's pick on the client company, at the profile's latest version; the error, if the write failed."""
  try:
    async with session.begin_nested():
      await session.execute(
        text("UPDATE companies SET profile_id = :p, profile_version = :v WHERE id = :c"),
        {"p": profile_id, "v": latest_profile(profile_id).version, "c": company_id},
      )
  except Exception as error:
    return error
  return None


@dataclass(frozen=True, slots=True)
class PreparedProfile:
  id: ProfileId
  name: str
  name_sv: str


async def read_prepared_profile(session: AsyncSession, company_id: UUID, invited_by: UUID | None) -> PreparedProfile | None:
  """The profile a byrå prepared for the company an invitation is for: the company's stored profile, when the
  company is on a byrå team and the invitation was sent by a member of that team. None otherwise and on any failed
  read, so the invite page never says "your byrå" about anyone else."""
  if not invited_by:
    return None
  try:
    async with session.begin_nested():
      company = (await session.execute(text("SELECT team_id, profile_id, profile_version FROM companies WHERE id = :c"), {"c": company_id})).one_or_none()
      if company is None or company.team_id is None or not company.profile_id or not company.profile_version:
        return None
      profile = get_profile(str(company.profile_id), company.profile_version)
      if profile is None:
        return None
      if not await _is_byra_member_of(session, company.team_id, invited_by):
        return None
  except Exception:
    return None
  return PreparedProfile(id=profile.id, name=profile.name, name_sv=profile.name_sv)
