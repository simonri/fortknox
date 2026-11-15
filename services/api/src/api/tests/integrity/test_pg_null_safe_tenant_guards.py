"""Port of tests/pg/null-safe-tenant-guards.pg.test.ts (migration 20260703180000): `x NOT IN (SELECT
public.user_company_ids())` skips the deny branch on UNKNOWN, so every public function uses
public.caller_is_company_member() instead. The ratchet blocks the raw pattern from coming back in a migration.

Accounted's withUserContext becomes as_user (app.user_id). The probe function lives in the test's transaction,
which the session fixture rolls back, so no afterAll cleanup is needed.
"""

import pytest
from api.tests.fixtures.pg import as_user, insert_user, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

RAW_PATTERN = "%NOT IN (SELECT public.user_company_ids())%"


async def functions_with_raw_pattern(session: AsyncSession) -> list[str]:
  rows = await session.execute(
    text("""
      SELECT p.proname
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
       WHERE n.nspname = 'public' AND p.prosrc LIKE :pattern
       ORDER BY p.proname
    """),
    {"pattern": RAW_PATTERN},
  )
  return list(rows.scalars())


class TestNullSafeTenantGuards:
  async def test_ratchet_no_public_function_carries_the_raw_not_in_guard_pattern(self, session: AsyncSession) -> None:
    offenders = await functions_with_raw_pattern(session)
    assert offenders == [], "Functions still using the NULL-unsafe guard: use public.caller_is_company_member() instead:\n" + "\n".join(offenders)

  async def test_the_ratchet_detector_actually_catches_the_pattern(self, session: AsyncSession) -> None:
    await session.execute(
      text("""
        CREATE OR REPLACE FUNCTION public._ratchet_probe_raw_guard(p_company_id uuid)
        RETURNS boolean LANGUAGE plpgsql AS $$
        BEGIN
          IF p_company_id NOT IN (SELECT public.user_company_ids()) THEN
            RETURN false;
          END IF;
          RETURN true;
        END;
        $$
      """)
    )
    assert "_ratchet_probe_raw_guard" in await functions_with_raw_pattern(session)
    await session.execute(text("DROP FUNCTION public._ratchet_probe_raw_guard(uuid)"))

  async def test_caller_is_company_member_member_true_foreigner_false_null_always_false(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    stranger_id = await insert_user(session)

    async def is_member(user_id, company_id) -> bool:
      async with as_user(session, user_id):
        return (await session.execute(text("SELECT public.caller_is_company_member(:c)"), {"c": company_id})).scalar_one()

    assert await is_member(seeded.user_id, seeded.company_id) is True
    assert await is_member(stranger_id, seeded.company_id) is False
    assert await is_member(seeded.user_id, None) is False
