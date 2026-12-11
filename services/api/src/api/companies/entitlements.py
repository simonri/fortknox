"""The multi-user seat gate (port of src/lib/entitlements/multi-user-state.ts and multi-user.ts, and of the RPCs
company_multi_user_ok and company_multi_user_state; ported early by tenancy.api.01).

The `multi_user` capability gates people, not a feature surface, so its lapse is softened by a grace window:

  entitled : an active multi_user grant. Everyone in the company works normally.
  grace    : the newest grant expired less than MULTI_USER_GRACE_DAYS ago. Everyone still works.
  frozen   : expired at least MULTI_USER_GRACE_DAYS ago, or never granted. Only owner memberships resolve; every
             other membership is dormant (rows untouched), and new invites are blocked.

The gate is OFF by default (Accounted's product decision 2026-09-10): FORTKNOX_MULTI_USER_SEAT_GATE=true re-arms it
on a hosted instance; a self-hosted one is never seat-gated. Reads fail open: a broken grants read must never lock
people out of their books.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.invariants.uuid import is_uuid
from api.common.public_flags import flag_enabled, is_self_hosted

MULTI_USER_GRACE_DAYS = 20

_GRACE = timedelta(days=MULTI_USER_GRACE_DAYS)

type MultiUserStateName = Literal["entitled", "grace", "frozen"]


@dataclass(frozen=True, slots=True)
class MultiUserAccess:
  state: MultiUserStateName
  # End of the post-lapse grace window (ISO); set only while state == 'grace'.
  grace_ends_at: str | None = None


def _js_iso(value: datetime) -> str:
  """Date.prototype.toISOString: UTC with milliseconds and a Z."""
  return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def compute_multi_user_state(rows: list[datetime | None], now: datetime) -> MultiUserAccess:
  """Derive the access state from the company's multi_user grant expiries (None = never expires)."""
  newest: datetime | None = None
  for expires_at in rows:
    if expires_at is None or expires_at > now:
      return MultiUserAccess("entitled")
    if newest is None or expires_at > newest:
      newest = expires_at
  if newest is not None and newest + _GRACE > now:
    return MultiUserAccess("grace", _js_iso(newest + _GRACE))
  return MultiUserAccess("frozen")


def is_membership_dormant(role: str, state: MultiUserStateName) -> bool:
  """Owners always keep access; everyone else needs the company entitled or in grace."""
  return state == "frozen" and role != "owner"


def is_multi_user_enforced() -> bool:
  """Whether the owner-only dormancy rule is enforced at all here (multi-user.ts isMultiUserEnforced)."""
  if is_self_hosted():
    return False
  from api.settings import settings

  return flag_enabled(settings.MULTI_USER_SEAT_GATE)


# ── The SECURITY DEFINER RPCs, as service functions. The caller is the session user (app.current_user_id()); with
# no user (a trusted server path) the membership guard passes, as auth.uid() IS NULL did. ─────────────────────────

_ALLOWED = """
  (app.current_user_id() IS NULL OR EXISTS (
    SELECT 1 FROM company_members cm WHERE cm.company_id = :company_id AND cm.user_id = app.current_user_id()
  ))
"""

_GRANTS = """
  SELECT cg.expires_at FROM capability_grants cg
  WHERE cg.capability_key = 'multi_user'
    AND (cg.company_id = :company_id OR cg.team_id = (SELECT c.team_id FROM companies c WHERE c.id = :company_id))
"""


def _grace_days(grace_days: int) -> int:
  return min(max(grace_days, 0), 20)


async def company_multi_user_ok(session: AsyncSession, company_id: UUID, grace_days: int) -> bool:
  """`company_multi_user_ok(p_company_id, p_grace_days)`: true while a company- or team-scoped multi_user grant is
  active or lapsed less than the grace window (clamped to 0..20 days) ago; false for a non-member caller."""
  row = await session.execute(
    text(f"""
      SELECT {_ALLOWED} AND EXISTS (
        SELECT 1 FROM ({_GRANTS}) g
        WHERE g.expires_at IS NULL OR g.expires_at > now() - make_interval(days => :grace)
      )
    """),
    {"company_id": company_id, "grace": _grace_days(grace_days)},
  )
  return bool(row.scalar_one())


@dataclass(frozen=True, slots=True)
class MultiUserState:
  """A `company_multi_user_state` row: state is 'entitled' | 'grace' | 'frozen', or None for a non-member caller."""

  state: MultiUserStateName | None
  grace_ends_at: datetime | None


async def company_multi_user_state(session: AsyncSession, company_id: UUID, grace_days: int) -> MultiUserState:
  """`company_multi_user_state(p_company_id, p_grace_days)`: entitled while a grant is active, grace (with the
  deadline) after a lapse inside the window, frozen past it or with no grant at all; (None, None) for a non-member."""
  row = (
    await session.execute(
      text(f"""
        WITH allowed AS (SELECT {_ALLOWED} AS ok),
        agg AS (
          SELECT COALESCE(bool_or(g.expires_at IS NULL OR g.expires_at > now()), false) AS entitled,
                 max(g.expires_at) AS newest_expiry
          FROM ({_GRANTS}) g
        )
        SELECT
          CASE
            WHEN NOT al.ok THEN NULL
            WHEN a.entitled THEN 'entitled'
            WHEN a.newest_expiry IS NOT NULL AND a.newest_expiry + make_interval(days => :grace) > now() THEN 'grace'
            ELSE 'frozen'
          END,
          CASE
            WHEN al.ok AND NOT a.entitled AND a.newest_expiry IS NOT NULL
             AND a.newest_expiry + make_interval(days => :grace) > now()
            THEN a.newest_expiry + make_interval(days => :grace)
          END
        FROM agg a, allowed al
      """),
      {"company_id": company_id, "grace": _grace_days(grace_days)},
    )
  ).one()
  return MultiUserState(row[0], row[1])


async def get_multi_user_state(session: AsyncSession, company_id: UUID | str) -> MultiUserAccess:
  """A company's multi-user access state (getMultiUserState). Fail-open on any read error."""
  if not is_multi_user_enforced():
    return MultiUserAccess("entitled")
  if not is_uuid(str(company_id)):
    return MultiUserAccess("frozen")
  try:
    async with session.begin_nested():
      result = await company_multi_user_state(session, UUID(str(company_id)), MULTI_USER_GRACE_DAYS)
  except Exception:
    return MultiUserAccess("entitled")
  if result.state in ("entitled", "grace", "frozen"):
    return MultiUserAccess(result.state, _js_iso(result.grace_ends_at) if result.grace_ends_at is not None else None)
  # A non-member caller: Accounted fell through to the grants read, which RLS left empty for such a caller.
  return compute_multi_user_state([], datetime.now(UTC))


async def is_membership_active(session: AsyncSession, company_id: UUID | str, role: str) -> bool:
  """Whether this membership may enter the company right now. Owners always pass without a grants read."""
  if role == "owner":
    return True
  if not is_multi_user_enforced():
    return True
  access = await get_multi_user_state(session, company_id)
  return not is_membership_dormant(role, access.state)
