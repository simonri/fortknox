"""Byrå-team agreement coverage (port of src/lib/entitlements/team-agreement.ts).

WL-10 billing honesty: a company attached to a byrå team whose team holds an active manual (partner-agreement) grant
is covered by the byrå's agreement, and the billing surface shows "Ingår i <byråns namn>s avtal" instead of the
upgrade pitch. The v1 partner deal is manual team-scoped grant rows (source 'manual', team_id set, expires_at the
contract end or NULL); any unexpired such row on the company's team counts.

Accounted had to call this with the service client because RLS hid the team and its grants from end clients (who are
never byrå team members). Fortknox has no RLS: the reads below are plain SQL. The caller must have authorized
company_id (the request context's company) before passing it here.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class TeamAgreement:
  team_name: str


async def get_team_agreement(session: AsyncSession, company_id: UUID | str) -> TeamAgreement | None:
  """The byrå team agreement covering the company, or None (no team, not a byrå team, no active manual grant, or a
  failed grants read: no fabricated agreement state)."""
  # Accounted's reads returned data: null on any error (a non-UUID companyId's 22P02 included), hence null.
  try:
    async with session.begin_nested():
      team_id = (await session.execute(text("SELECT team_id FROM companies WHERE id = CAST(:c AS uuid)"), {"c": str(company_id)})).scalar_one_or_none()
      team = None if not team_id else (await session.execute(text("SELECT name, kind FROM teams WHERE id = :t"), {"t": team_id})).first()
  except SQLAlchemyError:
    return None
  if team is None or team.kind != "byra":
    return None

  try:
    async with session.begin_nested():
      expiries = (
        await session.execute(
          # A seat grant alone is not an agreement (same rule as get_company_entitlements).
          text("SELECT expires_at FROM capability_grants WHERE team_id = :t AND source = 'manual' AND capability_key <> 'multi_user'"),
          {"t": team_id},
        )
      ).scalars()
      rows = list(expiries)
  except SQLAlchemyError:
    return None

  now = datetime.now(UTC)
  active = any(expires_at is None or expires_at > now for expires_at in rows)
  return TeamAgreement(team.name) if active else None
