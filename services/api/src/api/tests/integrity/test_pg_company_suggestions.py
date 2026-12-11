"""Port of tests/pg/company-suggestions.pg.test.ts: stage_company_suggestion stages one pending operation per company and
key while it is open, as the system, and respects the company's answers, which the kept trigger
sync_company_suggestion_decision reads off every decision on the pending operation: committed is accepted, a rejection
with the reason "Visa aldrig" is declined for good, any other rejection or an interrupted approval the sweep closed as
unknown snoozes the key for 30 days. An operation type the database does not know raises check_violation and writes
nothing.

- run (10 cases): the RPC is python_service, ported early into api.companies.suggestions by this chunk; the decision
  trigger is kept SQL. The race runs three stagers on their own committed connections (a scratch database).
- run (tenancy gate, half of 1 case): the member's read of their own company's suggestions was RLS; it is the
  CompanyScoped hook (api.companies.scoping.company_scope).
- not ported (the other half of that case): the member's refused stage_company_suggestion call and UPDATE (42501).
  Fortknox has no client database role (PLAN 4.1 step 4, DECISIONS platform.tests.01); only agent's server-side
  detectors call the service, and nothing outside it writes company_suggestions.
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.common.db.postgres import create_async_engine
from api.companies.scoping import company_scope
from api.companies.suggestions import stage_company_suggestion
from api.models.tenancy import CompanySuggestion
from api.tests.fixtures.pg import Seeded, refused, scalar, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

KEY = "enable_package:payroll"


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "company_suggestions") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  engine = create_async_engine(dsn=scratch_url, application_name="test_pg_company_suggestions", pool_size=4, pool_recycle=-1)
  try:
    yield engine
  finally:
    await engine.dispose()


async def stage(session: AsyncSession, company_id: UUID, user_id: UUID, *, key: str = KEY, operation_type: str = "enable_package") -> dict[str, Any]:
  return await stage_company_suggestion(
    session,
    company_id=company_id,
    user_id=user_id,
    suggestion_key=key,
    detector="first-employee",
    rank=30,
    operation_type=operation_type,
    title="Slå på Lön?",
    params={"package_id": "payroll", "source": "suggestion"},
    preview_data={"package": "Lön", "reason": "Du har registrerat en anställd."},
    risk_level="low",
  )


async def suggestion(session: AsyncSession, company_id: UUID, key: str = KEY) -> Any:
  return (
    await session.execute(
      text("""
        SELECT state, rank, pending_operation_id, snoozed_until, decided_at
          FROM company_suggestions WHERE company_id = :c AND suggestion_key = :k
      """),
      {"c": company_id, "k": key},
    )
  ).one_or_none()


async def reject(session: AsyncSession, operation_id: str, reason: str | None, category: str = "other") -> None:
  await session.execute(
    text("""
      UPDATE pending_operations
         SET status = 'rejected', resolved_at = now(), rejection_category = :cat, rejection_reason = :reason
       WHERE id = :id
    """),
    {"id": operation_id, "cat": category, "reason": reason},
  )


async def set_status(session: AsyncSession, operation_id: str, status: str) -> None:
  await session.execute(text("UPDATE pending_operations SET status = :s WHERE id = :id"), {"s": status, "id": operation_id})


async def pending_count(session: AsyncSession, company_id: UUID) -> int:
  return await scalar(session, "SELECT count(*) FROM pending_operations WHERE company_id = :c AND status = 'pending'", c=company_id)


def days_until(moment: datetime) -> float:
  return (moment - datetime.now(UTC)).total_seconds() / 86_400


@pytest_asyncio.fixture
async def seeded(session: AsyncSession) -> Seeded:
  return await seed_company(session)


class TestStageCompanySuggestionAndTheDecisionTrigger:
  async def test_stages_a_pending_operation_as_the_system_and_marks_the_key_open(self, session: AsyncSession, seeded: Seeded) -> None:
    result = await stage(session, seeded.company_id, seeded.user_id)
    assert result["staged"] is True
    row = (
      await session.execute(
        text("""
          SELECT operation_type, status, actor_type, actor_label, risk_level, title, params, preview_data, user_id
            FROM pending_operations WHERE id = :id
        """),
        {"id": result["pending_operation_id"]},
      )
    ).one()
    assert row.operation_type == "enable_package"
    assert row.status == "pending"
    assert row.actor_type == "system"
    assert row.actor_label == "Accounted"
    assert row.risk_level == "low"
    assert row.title == "Slå på Lön?"
    assert row.user_id == seeded.user_id
    assert row.params == {"package_id": "payroll", "source": "suggestion", "suggestion_key": KEY}
    s = await suggestion(session, seeded.company_id)
    assert (s.state, s.rank, str(s.pending_operation_id)) == ("open", 30, result["pending_operation_id"])

  async def test_never_stages_the_same_suggestion_twice_while_it_is_open(self, session: AsyncSession, seeded: Seeded) -> None:
    first = await stage(session, seeded.company_id, seeded.user_id)
    second = await stage(session, seeded.company_id, seeded.user_id)
    assert second["staged"] is False
    assert second["reason"] == "open"
    assert second["pending_operation_id"] == first["pending_operation_id"]
    assert await pending_count(session, seeded.company_id) == 1

  async def test_stages_it_once_when_two_stagers_race(self, scratch_engine: AsyncEngine) -> None:
    async with AsyncSession(scratch_engine, expire_on_commit=False) as seed_session:
      s = await seed_company(seed_session)
      await seed_session.commit()

    async def stage_and_commit() -> dict[str, Any]:
      async with AsyncSession(scratch_engine) as racer:
        result = await stage(racer, s.company_id, s.user_id)
        await racer.commit()
        return result

    results = await asyncio.gather(stage_and_commit(), stage_and_commit(), stage_and_commit())
    assert len([r for r in results if r["staged"]]) == 1
    async with AsyncSession(scratch_engine) as reader:
      assert await pending_count(reader, s.company_id) == 1

  async def test_inte_nu_snoozes_the_key_for_30_days_after_which_it_may_be_proposed_again(self, session: AsyncSession, seeded: Seeded) -> None:
    first = await stage(session, seeded.company_id, seeded.user_id)
    await reject(session, first["pending_operation_id"], "Inte nu")
    snoozed = await suggestion(session, seeded.company_id)
    assert snoozed.state == "snoozed"
    assert 29.9 < days_until(snoozed.snoozed_until) < 30.1
    again_refused = await stage(session, seeded.company_id, seeded.user_id)
    assert (again_refused["staged"], again_refused["reason"]) == (False, "snoozed")

    await session.execute(text("UPDATE company_suggestions SET snoozed_until = now() - interval '1 second' WHERE company_id = :c"), {"c": seeded.company_id})
    again = await stage(session, seeded.company_id, seeded.user_id)
    assert again["staged"] is True
    s = await suggestion(session, seeded.company_id)
    assert (s.state, s.snoozed_until, str(s.pending_operation_id)) == ("open", None, again["pending_operation_id"])

  async def test_a_plain_rejection_the_expiry_and_a_refused_approval_snooze_it_too(self, session: AsyncSession, seeded: Seeded) -> None:
    first = await stage(session, seeded.company_id, seeded.user_id)
    await reject(session, first["pending_operation_id"], None)
    assert (await suggestion(session, seeded.company_id)).state == "snoozed"

    other = await stage(session, seeded.company_id, seeded.user_id, key="enable_package:pos-and-webshop")
    await session.execute(
      text("""
        UPDATE pending_operations SET status = 'rejected', resolved_at = now(), rejection_category = 'expired',
               result_data = '{"auto_rejected": true, "reason": "expired"}' WHERE id = :id
      """),
      {"id": other["pending_operation_id"]},
    )
    assert (await suggestion(session, seeded.company_id, "enable_package:pos-and-webshop")).state == "snoozed"

  async def test_visa_aldrig_declines_it_for_good(self, session: AsyncSession, seeded: Seeded) -> None:
    first = await stage(session, seeded.company_id, seeded.user_id)
    await reject(session, first["pending_operation_id"], "  visa ALDRIG ")
    s = await suggestion(session, seeded.company_id)
    assert (s.state, s.snoozed_until) == ("declined", None)
    declined = await stage(session, seeded.company_id, seeded.user_id)
    assert (declined["staged"], declined["reason"]) == (False, "declined")

    english = await stage(session, seeded.company_id, seeded.user_id, key="enable_package:assets")
    await reject(session, english["pending_operation_id"], "never")
    assert (await suggestion(session, seeded.company_id, "enable_package:assets")).state == "declined"

  async def test_an_approval_accepts_it_the_condition_decides_whether_it_comes_back(self, session: AsyncSession, seeded: Seeded) -> None:
    first = await stage(session, seeded.company_id, seeded.user_id)
    await set_status(session, first["pending_operation_id"], "committing")
    assert (await suggestion(session, seeded.company_id)).state == "open"
    await session.execute(text("UPDATE pending_operations SET status = 'committed', resolved_at = now() WHERE id = :id"), {"id": first["pending_operation_id"]})
    assert (await suggestion(session, seeded.company_id)).state == "accepted"
    assert (await stage(session, seeded.company_id, seeded.user_id))["staged"] is True

  async def test_an_interrupted_approval_the_sweep_closes_as_unknown_snoozes_it_like_a_refused_one(self, session: AsyncSession, seeded: Seeded) -> None:
    first = await stage(session, seeded.company_id, seeded.user_id)
    await set_status(session, first["pending_operation_id"], "committing")
    assert (await suggestion(session, seeded.company_id)).state == "open"
    # The payload shape buildRecoveryUpdate writes when it finds no posted trace.
    await session.execute(
      text("""
        UPDATE pending_operations SET status = 'unknown', resolved_at = now(),
               result_data = '{"outcome_unknown": true, "reason": "stuck_committing"}' WHERE id = :id
      """),
      {"id": first["pending_operation_id"]},
    )
    snoozed = await suggestion(session, seeded.company_id)
    assert snoozed.state == "snoozed"
    assert 29.9 < days_until(snoozed.snoozed_until) < 30.1
    again = await stage(session, seeded.company_id, seeded.user_id)
    assert (again["staged"], again["reason"]) == (False, "snoozed")
    assert await pending_count(session, seeded.company_id) == 0

  async def test_an_approval_handed_back_to_pending_leaves_it_open(self, session: AsyncSession, seeded: Seeded) -> None:
    first = await stage(session, seeded.company_id, seeded.user_id)
    await set_status(session, first["pending_operation_id"], "committing")
    await set_status(session, first["pending_operation_id"], "pending")
    assert (await suggestion(session, seeded.company_id)).state == "open"
    again = await stage(session, seeded.company_id, seeded.user_id)
    assert (again["staged"], again["reason"]) == (False, "open")

  async def test_writes_nothing_when_the_database_does_not_know_the_operation_type(self, session: AsyncSession, seeded: Seeded) -> None:
    async with refused(session) as refusal:
      await stage(session, seeded.company_id, seeded.user_id, key="apply_profile:retail", operation_type="apply_profile")
    assert refusal.sqlstate == "23514"
    assert await suggestion(session, seeded.company_id, "apply_profile:retail") is None
    assert await pending_count(session, seeded.company_id) == 0

  async def test_lets_members_read_their_own_companys_suggestions_only(self, session: AsyncSession, seeded: Seeded) -> None:
    await stage(session, seeded.company_id, seeded.user_id)
    other = await seed_company(session)
    await stage(session, other.company_id, other.user_id)

    async with company_scope(session, seeded.user_id, seeded.company_id):
      seen = (await session.execute(select(CompanySuggestion.company_id))).scalars().all()
    assert seen == [seeded.company_id]
