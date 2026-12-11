"""Port of tests/pg/permission-shadow-log.pg.test.ts: the permission shadow log (migration 20261030100000), where
decide() disagreed with what a door's checks did. The server writes, reads and sweeps it; the outcome and principal
columns take only the values the application writes, and expected carries its reason; it never blocks account erasure
or sandbox teardown (no foreign key); created_at is indexed for the 7-day sweep.

Dropped under PLAN 4.1 step 4 (2 cases): 'is for the service role alone' asserted RLS on, no policy and no grant to
anon or authenticated, and 'refuses a member of the company both reading and writing' asserted permission denied for a
member's own session. Fortknox has no client database roles and no RLS (DECISIONS platform.tests.01): no session but
the server's reaches the database, and no endpoint reads this table (FOLLOWUPS). Running the member case under
company_scope would pin the opposite of Accounted, since PermissionShadowLog is CompanyScoped and a member's scoped
read of their own company's rows succeeds.
"""

from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user, refused
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def seed_owner(session: AsyncSession) -> tuple[UUID, UUID]:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  return user_id, company_id


async def insert_row(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  *,
  today_outcome: str = "allow",
  expected: bool = False,
  expected_reason: str | None = None,
) -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO permission_shadow_log
          (company_id, user_id, agent_identity_id, api_key_id, principal_kind, door, method,
           today_outcome, today_code, decide_outcome, decide_reason, permission, expected, expected_reason, created_at)
        VALUES (:c, :u, NULL, :key, 'agent', 'v1:invoices.create', 'POST',
                :today, NULL, 'stage', 'PROPOSE_STAGES', 'invoicing', :expected, :reason, now())
        RETURNING id
      """),
      {"c": company_id, "u": user_id, "key": uuid4(), "today": today_outcome, "expected": expected, "reason": expected_reason},
    )
  ).scalar_one()


class TestPermissionShadowLog:
  async def test_lets_the_service_role_write_read_and_sweep_rows(self, session: AsyncSession) -> None:
    user_id, company_id = await seed_owner(session)
    await session.execute(
      text("""
        INSERT INTO permission_shadow_log
          (company_id, user_id, principal_kind, door, method, today_outcome, today_code,
           decide_outcome, decide_reason, permission, expected, expected_reason)
        VALUES (:c, :u, 'person', 'session:company.members.invite', 'POST', 'deny', 'HANDLER_FORBIDDEN',
                'allow', 'PERSON_HAS_PERMISSION', 'members', true, 'HANDLER_CHECK')
      """),
      {"c": company_id, "u": user_id},
    )
    doors = (await session.execute(text("SELECT door FROM permission_shadow_log WHERE company_id = :c"), {"c": company_id})).scalars().all()
    assert doors == ["session:company.members.invite"]
    swept = await session.execute(
      text("DELETE FROM permission_shadow_log WHERE company_id = :c AND created_at < now() + interval '1 minute'"), {"c": company_id}
    )
    assert swept.rowcount == 1  # type: ignore[attr-defined]

  async def test_takes_only_the_outcomes_the_application_writes_and_expected_with_its_reason(self, session: AsyncSession) -> None:
    user_id, company_id = await seed_owner(session)
    async with refused(session, "permission_shadow_log_today_outcome_check") as refusal:
      await insert_row(session, company_id, user_id, today_outcome="maybe")
    assert refusal.sqlstate == "23514"
    async with refused(session, "permission_shadow_log_expected_reason_check") as refusal:
      await insert_row(session, company_id, user_id, expected=True, expected_reason=None)
    assert refusal.sqlstate == "23514"
    async with refused(session, "permission_shadow_log_expected_reason_check") as refusal:
      await insert_row(session, company_id, user_id, expected=False, expected_reason="HANDLER_CHECK")
    assert refusal.sqlstate == "23514"
    assert await insert_row(session, company_id, user_id, expected=True, expected_reason="AGENT_NEVER_HOLDS")

  async def test_never_blocks_account_erasure_or_sandbox_teardown(self, session: AsyncSession) -> None:
    user_id, company_id = await seed_owner(session)
    row_id = await insert_row(session, company_id, user_id)

    await session.execute(text("DELETE FROM companies WHERE id = :c"), {"c": company_id})
    await session.execute(text("DELETE FROM users WHERE id = :u"), {"u": user_id})

    # The row outlives them by design (no foreign key) and ages out with the sweep.
    left = (await session.execute(text("SELECT id FROM permission_shadow_log WHERE id = :id"), {"id": row_id})).scalars().all()
    assert left == [row_id]

  async def test_indexes_created_at_for_the_7_day_sweep(self, session: AsyncSession) -> None:
    indexdefs = (
      (await session.execute(text("SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' AND tablename = 'permission_shadow_log'"))).scalars().all()
    )
    assert any("(created_at)" in d for d in indexdefs)
