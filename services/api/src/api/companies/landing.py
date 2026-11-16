"""Post-login landing decision (port of src/lib/company/landing-server.ts and the landing rules of
src/lib/company/home-domain.ts, ported early by tenancy.api.01).

Byrå owners/admins land in the cockpit ('/clients') when the host is their byrå's home domain: the byrå's brand
domain, or the canonical domain for a byrå without white label. Plain byrå members and everyone else get '/'.
"""

from typing import Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.companies.branding import resolve_brand_by_host, resolve_brands_for_teams

log = create_logger("landing-server")

type LandingPath = Literal["/clients", "/"]


def is_cockpit_landing_role(role: str) -> bool:
  """Only byrå owners and admins land in the cockpit; plain members keep the company dashboard."""
  return role in ("owner", "admin")


def resolve_landing_path(*, host_brand_team_id: str | None, byra_teams: list[tuple[str, bool]]) -> LandingPath:
  """`byra_teams` is (team id, has brand) per byrå team of the caller with a cockpit landing role. On a brand
  domain the cockpit is home only for that brand's team; on the canonical domain only for a brandless byrå."""
  if host_brand_team_id is not None:
    return "/clients" if any(team_id == host_brand_team_id for team_id, _ in byra_teams) else "/"
  return "/clients" if any(not has_brand for _, has_brand in byra_teams) else "/"


async def resolve_landing_destination(session: AsyncSession, user_id: UUID, host: str) -> LandingPath:
  """Where the user lands after login on `host`. Callers degrade to '/' on any raised error."""
  host_brand = await resolve_brand_by_host(host, session=session) if host else None

  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text("""
            SELECT tm.team_id::text AS team_id, tm.role
            FROM team_members tm JOIN teams t ON t.id = tm.team_id
            WHERE tm.user_id = :u AND t.kind = 'byra'
            ORDER BY tm.team_id
          """),
          {"u": user_id},
        )
      ).all()
  except Exception as e:
    # Degrading to '/' is safe but must not be silent: a persistent failure would look like "no byrå membership".
    log.error("[landing-server] byra membership query failed", e)  # noqa: TRY400 - logged as console.error did
    return "/"

  byra_team_ids = [row.team_id for row in rows if is_cockpit_landing_role(row.role)]
  if not byra_team_ids:
    return "/"

  brand_by_team = await resolve_brands_for_teams(byra_team_ids, session=session)
  return resolve_landing_path(
    host_brand_team_id=host_brand.team_id if host_brand is not None else None,
    byra_teams=[(team_id, team_id in brand_by_team) for team_id in byra_team_ids],
  )
