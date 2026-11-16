"""Port of tests/pg/company-settings-admin-gate.pg.test.ts (20260422120000_fix_rls_role_gates_on_membership_tables,
policy company_settings_update = user_is_company_admin(company_id)).

PATCH /api/onboarding/state was gated with requireWrite (any non-viewer) while the row was writable by owner/admin
only: a member passed the route gate, read the row, and the UPDATE matched zero rows without raising, which the route
turned into a 500. The test pins the route's predicate and the write to each other, for every role.

In Fortknox the predicate is still public.user_is_company_admin (kept SQL, 0003_reviewed_functions), and the
company_settings_update policy is the predicate the routes carry on the UPDATE itself
(`AND public.user_is_company_admin(company_id)`, as api.companies.settings_endpoints and tic_refresh do). So each role
case runs the predicate and that write as the user.

- needs_stub: the read half (company_settings_select, RLS on membership) is the CompanyScoped hook
  (api.companies.scoping.company_scope), and the route's gate is auth's is_company_admin (api.auth.service, stub);
  one parametrized test per role asserts both agree with the predicate.
- dropped (1 case): "the predicate stays callable by the authenticated role" asserted an EXECUTE grant; Fortknox has
  no client database role (PLAN 4.1 step 4, DECISIONS platform.tests.01).
"""

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

import pytest
from api.auth import service as auth_service
from api.companies.scoping import company_scope
from api.models.tenancy import CompanySettings
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

Role = Literal["owner", "admin", "member", "viewer"]


@dataclass(frozen=True, slots=True)
class Seeded:
  user_id: UUID
  company_id: UUID


async def _seed_with_role(session: AsyncSession, role: Role) -> Seeded:
  s = await seed_company(session)
  await session.execute(
    text("INSERT INTO company_settings (user_id, company_id) VALUES (:u, :c) ON CONFLICT DO NOTHING"),
    {"u": s.user_id, "c": s.company_id},
  )
  if role == "owner":
    return Seeded(s.user_id, s.company_id)
  user_id = await insert_user(session)
  await insert_company_member(session, s.company_id, user_id, role)
  return Seeded(user_id, s.company_id)


async def _probe(session: AsyncSession, user_id: UUID, company_id: UUID) -> dict[str, object]:
  """The predicate the route asks and the write the policy allowed, as the user. The write runs in a savepoint rolled
  back afterwards, as Accounted's withUserContext rolled back."""
  async with as_user(session, user_id):
    is_admin = (await session.execute(text("SELECT public.user_is_company_admin(:c)"), {"c": company_id})).scalar_one()
    savepoint = await session.begin_nested()
    written = (
      await session.execute(
        text("""
          UPDATE company_settings
             SET initial_setup_path = 'fresh',
                 initial_setup_completed_at = NULL,
                 initial_setup_dismissed_at = NULL
           WHERE company_id = :c AND public.user_is_company_admin(company_id)
          RETURNING initial_setup_path
        """),
        {"c": company_id},
      )
    ).all()
    await savepoint.rollback()
  return {"is_admin": is_admin, "rows_written": len(written)}


class TestCompanySettingsAdminGate:
  @pytest.mark.parametrize("role", ["owner", "admin"])
  async def test_the_predicate_says_yes_and_the_write_lands(self, session: AsyncSession, role: Role) -> None:
    s = await _seed_with_role(session, role)
    assert await _probe(session, s.user_id, s.company_id) == {"is_admin": True, "rows_written": 1}

  async def test_member_the_predicate_says_no_and_the_write_matches_zero_rows_without_raising(self, session: AsyncSession) -> None:
    s = await _seed_with_role(session, "member")
    # The production defect in one line: rows_written 0, no error.
    assert await _probe(session, s.user_id, s.company_id) == {"is_admin": False, "rows_written": 0}

  async def test_viewer_the_predicate_says_no_and_the_write_matches_zero_rows(self, session: AsyncSession) -> None:
    s = await _seed_with_role(session, "viewer")
    assert await _probe(session, s.user_id, s.company_id) == {"is_admin": False, "rows_written": 0}

  async def test_a_stranger_is_refused_by_the_predicate_and_writes_nothing(self, session: AsyncSession) -> None:
    s = await _seed_with_role(session, "owner")
    stranger = await insert_user(session)
    assert await _probe(session, stranger, s.company_id) == {"is_admin": False, "rows_written": 0}

  async def test_an_admin_of_another_company_is_not_an_admin_here(self, session: AsyncSession) -> None:
    s = await _seed_with_role(session, "owner")
    other = await _seed_with_role(session, "admin")
    assert await _probe(session, other.user_id, s.company_id) == {"is_admin": False, "rows_written": 0}


# (who, expected route gate, expected read): Accounted's canRead column of the same six cases.
_GATE_CASES = [
  ("owner", True, True),
  ("admin", True, True),
  ("member", False, True),
  ("viewer", False, True),
  ("stranger", False, False),
  ("other_company_admin", False, False),
]


class TestRouteGateAndScopedRead:
  @pytest.mark.needs_stub("api.auth.service.is_company_admin")
  @pytest.mark.needs_stub("api.companies.scoping.company_scope")
  @pytest.mark.parametrize(("who", "gate", "can_read"), _GATE_CASES)
  async def test_the_route_gate_and_the_scoped_read_agree_with_the_predicate(self, session: AsyncSession, who: str, gate: bool, can_read: bool) -> None:
    if who in ("owner", "admin", "member", "viewer"):
      s = await _seed_with_role(session, who)  # type: ignore[arg-type]
      user_id, company_id, own_company = s.user_id, s.company_id, s.company_id
    elif who == "stranger":
      target = await _seed_with_role(session, "owner")
      stranger = await seed_company(session)
      user_id, company_id, own_company = stranger.user_id, target.company_id, stranger.company_id
    else:
      target = await _seed_with_role(session, "owner")
      other = await _seed_with_role(session, "admin")
      user_id, company_id, own_company = other.user_id, target.company_id, other.company_id

    async with as_user(session, user_id):
      assert await auth_service.is_company_admin(session, company_id) is gate
    async with company_scope(session, user_id, own_company):
      rows = (await session.execute(select(CompanySettings.company_id).where(CompanySettings.company_id == company_id))).all()
    assert (len(rows) == 1) is can_read
