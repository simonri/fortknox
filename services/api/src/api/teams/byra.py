"""Byrå team membership and the byrå cockpit overview (getByraMembership of src/lib/clients/fetch-client-overview.ts and
src/lib/byra/brand-access.ts, ported early by tenancy.api.01).

fetch_client_overview stays a stub until tenancy.api.02/.03 port lib/clients/aggregate.ts (with its tests) and the
rest of fetch-client-overview.ts; the /clients route is wired to it already.
"""

from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

type ByraRole = Literal["owner", "admin", "member"]


@dataclass(frozen=True, slots=True)
class ByraMembership:
  team_id: str
  team_name: str
  role: ByraRole


async def get_byra_membership(session: AsyncSession, user_id: UUID) -> ByraMembership | None:
  """The caller's byrå team membership, or None for non-byrå users (and on a failed read). With several byrå teams
  the earliest-created membership wins."""
  try:
    async with session.begin_nested():
      row = (
        await session.execute(
          text("""
            SELECT tm.team_id::text AS team_id, tm.role, t.name
            FROM team_members tm JOIN teams t ON t.id = tm.team_id
            WHERE tm.user_id = :u AND t.kind = 'byra'
            ORDER BY tm.created_at ASC
            LIMIT 1
          """),
          {"u": user_id},
        )
      ).one_or_none()
  except Exception:
    return None
  if row is None:
    return None
  role: ByraRole = row.role if row.role in ("owner", "admin") else "member"
  return ByraMembership(team_id=row.team_id, team_name=row.name or "", role=role)


@dataclass(frozen=True, slots=True)
class ByraBrandAccess:
  team_id: str
  error_response: JSONResponse | None


async def require_byra_brand_access(session: AsyncSession, user_id: UUID) -> ByraBrandAccess:
  """The caller's byrå team with an owner/admin role, or the 403 to return. brands has no write policy (rows are
  ops-managed), so this check is the authorization for every byrå brand write."""
  membership = await get_byra_membership(session, user_id)
  if membership is None:
    return ByraBrandAccess("", JSONResponse({"error": "Endast för byråteam."}, status_code=403))
  if membership.role not in ("owner", "admin"):
    return ByraBrandAccess(
      membership.team_id,
      JSONResponse({"error": "Endast ägare och administratörer kan ändra varumärket."}, status_code=403),
    )
  return ByraBrandAccess(membership.team_id, None)


@dataclass(frozen=True, slots=True)
class ClientOverview:
  team: dict[str, str]
  # The caller's role in the byrå team: gates the create action.
  role: ByraRole
  clients: list[dict[str, Any]] = field(default_factory=list)


async def fetch_client_overview(session: AsyncSession, user_id: UUID) -> ClientOverview | None:
  """The byrå cockpit aggregate: one urgency-sorted row per client company of the caller's byrå team (unbooked
  transactions, inbox documents, next deadline, last booked date); None for a non-byrå user."""
  raise PortStub("src/lib/clients/fetch-client-overview.ts:fetchClientOverview")
