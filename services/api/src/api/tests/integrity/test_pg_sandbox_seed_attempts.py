"""Port of tests/pg/sandbox-seed-attempts.pg.test.ts (its scenario is tests/pg/sandbox-seed-attempts.sql): one
sandbox seed per anonymous user at a time, with retries on a fresh company and expiry of dead workers.

The whole scenario exercises claim_sandbox_seed() and finish_sandbox_seed(), python_services of onboarding
(api.onboarding.service), so it waits for that port (needs_stub). Dropped (RLS, PLAN 4.1 step 4; the
sandbox_seed_attempts_read_own policy row): the caller's direct state write being denied and another user not seeing
the attempts.

Fortknox's users table has no is_anonymous (Supabase's anonymous sign-in): when onboarding ports the RPCs it decides
what makes a user anonymous and sets that up in `_anonymous_user` (DECISIONS 2026-11-15: sandbox seeding runs in a
system context, and the synthesized claims carry is_anonymous = false).
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from api.onboarding.service import claim_sandbox_seed, finish_sandbox_seed
from api.tests.fixtures.pg import insert_user, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.onboarding.service.claim_sandbox_seed")]


async def _anonymous_user(session: AsyncSession) -> UUID:
  """A user of an anonymous (sandbox) sign-in; onboarding marks it as such when it ports the RPCs."""
  return await insert_user(session)


async def test_one_seed_at_a_time_retries_on_a_fresh_company_and_expired_workers_are_replaced(session: AsyncSession) -> None:
  u = await _anonymous_user(session)
  other_user = await insert_user(session)

  a = await claim_sandbox_seed(session, u)
  assert a["status"] == "running", "first request must claim"
  old_company, attempt = UUID(str(a["company_id"])), UUID(str(a["attempt_id"]))
  assert await scalar(session, "SELECT active_company_id = :c FROM user_preferences WHERE user_id = :u", c=old_company, u=u)
  assert await scalar(session, "SELECT is_sandbox FROM company_settings WHERE company_id = :c", c=old_company)
  assert (await claim_sandbox_seed(session, u))["status"] == "busy", "second request must not seed"
  assert not await finish_sandbox_seed(session, u, uuid4(), True), "wrong token must not finish"
  assert await finish_sandbox_seed(session, u, attempt, False), "failed attempt must release"
  b = await claim_sandbox_seed(session, u)
  assert b["status"] == "running"
  assert b["company_id"] != a["company_id"], "retry must use a fresh company"
  assert await scalar(session, "SELECT count(*) FROM companies WHERE id = :c AND archived_at IS NOT NULL", c=old_company) == 1
  assert await scalar(session, "SELECT count(*) FROM company_settings WHERE company_id = :c", c=old_company) == 1, "preserve partial data"
  assert not await finish_sandbox_seed(session, u, attempt, True), "old worker cannot finish new attempt"
  assert await finish_sandbox_seed(session, u, UUID(str(b["attempt_id"])), True)
  assert not await finish_sandbox_seed(session, u, UUID(str(b["attempt_id"])), False), "late error cannot downgrade success"
  assert (await claim_sandbox_seed(session, u))["status"] == "complete"
  assert (await claim_sandbox_seed(session, u))["company_id"] == b["company_id"]

  # registered user must be denied / must not finish
  with pytest.raises(Exception, match="Sandbox requires an anonymous user"):
    await claim_sandbox_seed(session, other_user)
  with pytest.raises(Exception, match="Sandbox requires an anonymous user"):
    await finish_sandbox_seed(session, other_user, UUID(str(b["attempt_id"])), True)

  # Expired workers are replaced, retaining their partial data.
  await session.execute(
    text("UPDATE sandbox_seed_attempts SET status = 'running', started_at = :t WHERE user_id = :u"),
    {"t": datetime.now(UTC) - timedelta(minutes=16), "u": u},
  )
  a = await claim_sandbox_seed(session, u)
  assert a["status"] == "running"
  assert a["company_id"] != b["company_id"]
