"""Active-company resolution (port of src/lib/company/active-company.ts and the resolve_active_company /
resolve_active_company_gated RPCs, ported early by tenancy.api.01).

Resolution order: user_preferences.active_company_id (authoritative), validated against a current membership of a
non-archived company, else the first such membership by created_at. With the multi-user seat gate enforced
(companies.entitlements), non-owner memberships in companies frozen by the paywall are skipped.

Accounted called the RPC through the user's client and fell back to the query path for service-role clients; here
the user is always explicit, so one query does both.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, TypeGuard
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.shared_types import CompanyRole
from api.companies.entitlements import MULTI_USER_GRACE_DAYS, get_multi_user_state, is_membership_dormant, is_multi_user_enforced


class CompanyContextError(Exception):
  """Tells a permissions problem ('not_member') apart from a failed write ('persist_failed'), a failed resolution
  ('resolution_failed': the active company is unknown right now, not "no companies") and a frozen membership
  ('company_locked')."""

  def __init__(self, message: str, code: Literal["not_member", "persist_failed", "resolution_failed", "company_locked"]) -> None:
    super().__init__(message)
    self.code = code


# company_multi_user_ok(cm.company_id, :grace) for the user :user_id, inline.
_SEAT_OK = """
  (cm.role = 'owner' OR EXISTS (
    SELECT 1 FROM capability_grants cg
    WHERE cg.capability_key = 'multi_user'
      AND (cg.company_id = cm.company_id OR cg.team_id = c.team_id)
      AND (cg.expires_at IS NULL OR cg.expires_at > now() - make_interval(days => :grace))
  ))
"""


def _resolution_sql(gated: bool) -> str:
  gate = f"AND {_SEAT_OK}" if gated else ""
  return f"""
    WITH pref AS (
      SELECT up.active_company_id, up.locale FROM user_preferences up WHERE up.user_id = :user_id
    ),
    validated AS (
      SELECT cm.company_id, cm.role
      FROM pref p
      JOIN company_members cm ON cm.user_id = :user_id AND cm.company_id = p.active_company_id
      JOIN companies c ON c.id = cm.company_id AND c.archived_at IS NULL
      WHERE true {gate}
      LIMIT 1
    ),
    fallback AS (
      SELECT cm.company_id, cm.role
      FROM company_members cm
      JOIN companies c ON c.id = cm.company_id AND c.archived_at IS NULL
      WHERE cm.user_id = :user_id {gate}
      ORDER BY cm.created_at ASC
      LIMIT 1
    )
    SELECT
      COALESCE((SELECT v.company_id FROM validated v), (SELECT f.company_id FROM fallback f)) AS company_id,
      (SELECT p.locale FROM pref p) AS locale,
      ((SELECT v.company_id FROM validated v) IS NULL) AS used_fallback,
      CASE
        WHEN NOT :gated OR COALESCE((SELECT v.company_id FROM validated v), (SELECT f.company_id FROM fallback f)) IS NOT NULL
          THEN false
        ELSE EXISTS (
          SELECT 1 FROM company_members cm
          JOIN companies c ON c.id = cm.company_id AND c.archived_at IS NULL
          WHERE cm.user_id = :user_id AND cm.role <> 'owner' AND NOT {_SEAT_OK}
        )
      END AS has_locked_membership,
      COALESCE((SELECT v.role FROM validated v), (SELECT f.role FROM fallback f)) AS role
  """


@dataclass(frozen=True, slots=True)
class GatedActiveCompany:
  """A `resolve_active_company_gated` row."""

  company_id: UUID | None
  locale: str | None
  used_fallback: bool
  has_locked_membership: bool
  # The caller's role in the resolved company (Accounted migration 20261012101000, appended last to both RPCs).
  role: str | None = None


@dataclass(slots=True)
class ActiveCompanyFacts:
  """What active-company resolution learned beyond the company id. Filled only when the resolver answered with it
  (the role column of resolve_active_company, Accounted migration 20261012101000); a caller treats an absent field as
  "not known", never as "none"."""

  # The caller's role in the resolved company (same membership row).
  role: CompanyRole | None = None


COMPANY_ROLES: tuple[CompanyRole, ...] = ("owner", "admin", "member", "viewer", "invoicer")


def _is_company_role(value: object) -> TypeGuard[CompanyRole]:
  return isinstance(value, str) and value in COMPANY_ROLES


async def _resolve(session: AsyncSession, user_id: UUID, *, gated: bool, grace_days: int) -> GatedActiveCompany:
  row = (
    await session.execute(
      text(_resolution_sql(gated)),
      {"user_id": user_id, "gated": gated, "grace": min(max(grace_days, 0), 20)},
    )
  ).one()
  return GatedActiveCompany(row.company_id, row.locale, bool(row.used_fallback), bool(row.has_locked_membership), row.role)


async def resolve_active_company(session: AsyncSession) -> GatedActiveCompany | None:
  """`resolve_active_company()` for the session user (app.current_user_id()): the validated preference, else the
  earliest non-archived membership, with the stored locale and whether the fallback was used (has_locked_membership is
  always False, the ungated arm). No row (None) without a user, as `WHERE auth.uid() IS NOT NULL` gave."""
  user_id = (await session.execute(text("SELECT app.current_user_id()"))).scalar_one()
  if user_id is None:
    return None
  return await _resolve(session, user_id, gated=False, grace_days=0)


async def resolve_active_company_gated(session: AsyncSession, grace_days: int) -> GatedActiveCompany | None:
  """`resolve_active_company_gated(p_grace_days)` for the session user (app.current_user_id()); no row (None)
  without a user, as `WHERE auth.uid() IS NOT NULL` gave."""
  user_id = (await session.execute(text("SELECT app.current_user_id()"))).scalar_one()
  if user_id is None:
    return None
  return await _resolve(session, user_id, gated=True, grace_days=grace_days)


async def get_active_company_id(session: AsyncSession, user_id: UUID, facts: ActiveCompanyFacts | None = None) -> UUID | None:
  """The user's active company, or None when they positively have no (accessible) non-archived company. A failed
  query raises CompanyContextError('resolution_failed'): a transient failure must never read as "no companies".
  `facts`, when passed, receives what the resolution learned beyond the id (ActiveCompanyFacts), so a caller does not
  read it again."""
  try:
    resolved = await _resolve(session, user_id, gated=is_multi_user_enforced(), grace_days=MULTI_USER_GRACE_DAYS)
  except SQLAlchemyError as e:
    raise CompanyContextError(f"Active company resolution failed: {e}", "resolution_failed") from e
  # A resolution without the role column leaves facts.role unset and the caller reads it.
  if facts is not None and resolved.company_id and _is_company_role(resolved.role):
    facts.role = resolved.role
  return resolved.company_id


async def resolve_dormant_company_ids(session: AsyncSession, memberships: Sequence[Mapping[str, Any]]) -> set[str]:
  """The companies of these memberships that are dormant FOR THE MEMBER ROLE (owner rows are exempt): companies whose
  multi_user grants are all lapsed past the grace window, per get_multi_user_state (fail-open: a read failure is
  'entitled'). Each membership is a mapping with `company_id` and `role`. Used by the switcher's locked state."""
  non_owner = [m for m in memberships if m["role"] != "owner"]
  if not non_owner or not is_multi_user_enforced():
    return set()
  company_ids = list(dict.fromkeys(str(m["company_id"]) for m in non_owner))
  dormant: set[str] = set()
  for company_id in company_ids:
    state = await get_multi_user_state(session, company_id)
    if is_membership_dormant("member", state.state):
      dormant.add(company_id)
  return dormant
