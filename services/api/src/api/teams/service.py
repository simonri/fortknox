"""Team services ported from SQL RPCs (db_objects python_service)."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class NotAuthenticated(PermissionError):
  """ensure_user_team's `Not authenticated` (no caller)."""

  def __init__(self) -> None:
    super().__init__("Not authenticated")


async def ensure_user_team(session: AsyncSession, user_id: UUID | None) -> UUID:
  """ensure_user_team: the user's personal team (deterministic: earliest created, then id), created with the user as
  owner when there is none. The onboarding and /companies/new pages called it to bind a new company to a team."""
  if user_id is None:
    raise NotAuthenticated
  team_id = (
    await session.execute(
      text("""
        SELECT tm.team_id FROM team_members tm JOIN teams t ON t.id = tm.team_id
        WHERE tm.user_id = :u AND t.kind = 'personal'
        ORDER BY t.created_at, t.id
        LIMIT 1
      """),
      {"u": user_id},
    )
  ).scalar_one_or_none()
  if team_id is not None:
    return team_id
  team_id = (
    await session.execute(text("INSERT INTO teams (name, created_by, kind) VALUES ('Personal', :u, 'personal') RETURNING id"), {"u": user_id})
  ).scalar_one()
  await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'owner')"), {"t": team_id, "u": user_id})
  return team_id
