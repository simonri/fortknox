"""The team a company attaches to when it is created without a cookie session (port of
src/lib/company/default-team.ts).

POST /api/v1/companies and the MCP tools gnubok_create_company and gnubok_formation, when the caller names no team: the
owner's PERSONAL team. Never a byrå team (WL-08): picking the first membership regardless of kind attached a
consultant's private company to their byrå team, exposing their books to the whole byrå and suppressing the trial.
Cockpit flows pass the byrå team explicitly, and create_company_for_user authorizes an explicit team in the database.

It is the team ensure_user_team (api.teams.service) picks for a cookie session: kind 'personal', the earliest
teams.created_at, then the lowest teams.id, but never created here.
"""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import database_error_fields
from api.common.refusal import coded_refusal


async def default_team_for_new_company(session: AsyncSession, owner_id: UUID | str) -> UUID | None:
  """The owner's personal team, or None when the owner has none: create_company_for_user then leaves team_id NULL.

  A failed read raises COMPANY_CREATE_FAILED: it is not an answer that the owner has no personal team, and a company
  created on it loses its team without a word, so the door refuses before the company is created and a retry is
  safe."""
  try:
    async with session.begin_nested():
      return (
        await session.execute(
          text("""
            SELECT tm.team_id FROM team_members tm JOIN teams t ON t.id = tm.team_id
            WHERE tm.user_id = CAST(:u AS uuid) AND t.kind = 'personal'
            ORDER BY t.created_at ASC, t.id ASC
            LIMIT 1
          """),
          {"u": str(owner_id)},
        )
      ).scalar_one_or_none()
  except SQLAlchemyError as e:
    # The database's own sentence stays in the message: whether a retry can help (a timeout, a dropped connection)
    # is read from it.
    fields = database_error_fields(e)
    message = fields["message"] if fields is not None else str(e)
    raise coded_refusal("COMPANY_CREATE_FAILED", f"The owner's personal team could not be read, so no company was created ({message}).") from e
