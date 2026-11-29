"""Port of tests/pg/salary-run-booking-claim.pg.test.ts (20260929220200_salary_run_booking_claim and
20260929220201_salary_run_booking_claim_forged_stale, accounted#3251, 10 cases): booking a salary run claims it first,
so of two concurrent book calls exactly one posts.

The claim_salary_run_booking RPC is ported as a Python service (db_objects disposition python_service): the RPC's
conditional UPDATE in api.salary.book_run.claim_salary_run_booking, with the release (release_salary_run_booking) and
the paid -> booked flip (mark_claimed_run_booked) next to it. The cases call those functions. Where the RPC answered a
NULL token, the function answers {ok: false} with its reason ('in_progress' for a live claim, 'not_paid' with the
current status, 'db_error' for a refused write).

- run: all ten cases. The concurrent claim needs two transactions that really overlap, so it runs on two sessions of a
  scratch database of this module's own (as test_pg_kontantmetod_cutoff_unique.py). The others run in the test's own
  transaction, where the TS committed each claim; a claim within one transaction is seen by the next statement the same
  way.
- 'never claims across companies': the non-member naming the right company got a NULL token because RLS hid the row.
  Fortknox has no RLS (PLAN 4.1 step 4); the row matches and aa_enforce_company_writer_role refuses the write (42501),
  as it does for the viewer. Either way no claim is granted and the run is untouched, which is what the case asserts.
- 'is callable by the service role (v1 and MCP doors) and not by anon': the service-role half runs as a caller with no
  user context. The has_function_privilege half asserts role grants on a function Fortknox does not have (PLAN 4.1
  step 4), and is dropped.
"""

import asyncio
import re
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.accounts.ops import sqlstate
from api.common.db import DBContext, set_session_context
from api.common.db.postgres import create_async_engine
from api.salary.book_run import claim_salary_run_booking, mark_claimed_run_booked, release_salary_run_booking
from api.tests.fixtures.pg import Seeded, as_user, insert_company_member, insert_user, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

UUID_SHAPE = r"^[0-9a-f-]{36}$"


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "booking_claim") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  engine = create_async_engine(dsn=scratch_url, application_name="test_salary_run_booking_claim", pool_size=4, pool_recycle=-1)
  try:
    yield engine
  finally:
    await engine.dispose()


async def _insert_run(session: AsyncSession, company_id: UUID, user_id: UUID, status: str, month: int = 6) -> UUID:
  run_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO salary_runs (id, company_id, user_id, period_year, period_month, payment_date, status)
      VALUES (:id, :c, :u, 2026, :m, make_date(2026, :m, 25), :s)
    """),
    {"id": run_id, "c": company_id, "u": user_id, "m": month, "s": status},
  )
  return run_id


async def _read_claim(session: AsyncSession, run_id: UUID) -> dict[str, Any]:
  row = await session.execute(text("SELECT status, booking_claim_id::text, booking_claimed_at FROM salary_runs WHERE id = :id"), {"id": run_id})
  return dict(row.mappings().one())


async def _claim_as(session: AsyncSession, user_id: UUID, company_id: UUID, run_id: UUID) -> dict[str, Any]:
  async with as_user(session, user_id, company_id):
    return await claim_salary_run_booking(session, company_id, str(run_id))


def _recent(stamp: datetime | None) -> bool:
  return stamp is not None and abs(datetime.now(UTC) - stamp) < timedelta(seconds=60)


class TestClaimSalaryRunBooking:
  async def test_hands_exactly_one_of_two_concurrent_callers_the_claim(self, scratch_engine: AsyncEngine) -> None:
    async with AsyncSession(scratch_engine, expire_on_commit=False) as seed_session:
      seeded = await seed_company(seed_session)
      run_id = await _insert_run(seed_session, seeded.company_id, seeded.user_id, "paid")
      await seed_session.commit()

    context = DBContext(user_id=seeded.user_id, company_id=seeded.company_id, actor_type="user")
    async with AsyncSession(scratch_engine) as first_session, AsyncSession(scratch_engine) as second_session:
      await set_session_context(first_session, context)
      await set_session_context(second_session, context)

      # Session 1 claims but has not committed: it holds the row lock.
      first = await claim_salary_run_booking(first_session, seeded.company_id, str(run_id))
      assert first["ok"] is True
      assert re.match(UUID_SHAPE, first["claimId"])

      # Session 2 makes the same call (a second tab, MCP, an agent retry). It must wait on the row instead of reading
      # the run as unclaimed.
      pending = asyncio.ensure_future(claim_salary_run_booking(second_session, seeded.company_id, str(run_id)))
      await asyncio.sleep(0.3)
      assert not pending.done()

      await first_session.commit()
      # Re-checked against the committed claim: no claim, so it posts nothing.
      assert await pending == {"ok": False, "reason": "in_progress"}
      await second_session.commit()

    async with AsyncSession(scratch_engine) as reader:
      row = await _read_claim(reader, run_id)
    assert row["status"] == "paid"
    assert row["booking_claim_id"] == first["claimId"]

  async def test_refuses_a_second_claim_while_the_first_is_live_even_from_the_same_user(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    run_id = await _insert_run(session, seeded.company_id, seeded.user_id, "paid")

    first = await _claim_as(session, seeded.user_id, seeded.company_id, run_id)
    second = await _claim_as(session, seeded.user_id, seeded.company_id, run_id)

    assert first["ok"] is True
    assert second == {"ok": False, "reason": "in_progress"}
    assert (await _read_claim(session, run_id))["booking_claim_id"] == first["claimId"]

  async def test_claims_only_a_paid_run(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    for index, status in enumerate(["draft", "review", "approved", "booked", "corrected"]):
      run_id = await _insert_run(session, seeded.company_id, seeded.user_id, status, index + 1)
      assert await _claim_as(session, seeded.user_id, seeded.company_id, run_id) == {"ok": False, "reason": "not_paid", "currentStatus": status}
      assert (await _read_claim(session, run_id))["booking_claim_id"] is None

  async def test_lets_a_caller_take_over_a_claim_older_than_15_minutes(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    run_id = await _insert_run(session, seeded.company_id, seeded.user_id, "paid")
    stale = uuid4()
    await session.execute(
      text("UPDATE salary_runs SET booking_claim_id = :claim, booking_claimed_at = clock_timestamp() - interval '16 minutes' WHERE id = :id"),
      {"id": run_id, "claim": stale},
    )

    claim = await _claim_as(session, seeded.user_id, seeded.company_id, run_id)

    assert claim["ok"] is True
    assert claim["claimId"] != str(stale)
    row = await _read_claim(session, run_id)
    assert row["booking_claim_id"] == claim["claimId"]
    assert _recent(row["booking_claimed_at"])

  async def test_does_not_take_over_a_claim_that_is_still_inside_its_15_minutes(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    run_id = await _insert_run(session, seeded.company_id, seeded.user_id, "paid")
    live = uuid4()
    await session.execute(
      text("UPDATE salary_runs SET booking_claim_id = :claim, booking_claimed_at = clock_timestamp() - interval '14 minutes' WHERE id = :id"),
      {"id": run_id, "claim": live},
    )

    assert await _claim_as(session, seeded.user_id, seeded.company_id, run_id) == {"ok": False, "reason": "in_progress"}
    assert (await _read_claim(session, run_id))["booking_claim_id"] == str(live)

  async def test_takes_over_a_forged_claim_a_writer_set_directly_no_timestamp_or_stamped_in_the_future(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    for index, claimed_at in enumerate(["NULL", "clock_timestamp() + interval '100 years'"]):
      run_id = await _insert_run(session, seeded.company_id, seeded.user_id, "paid", index + 1)
      forged = uuid4()
      # A company writer may set these columns directly.
      async with as_user(session, seeded.user_id, seeded.company_id):
        written = await session.execute(
          text(f"UPDATE salary_runs SET booking_claim_id = :claim, booking_claimed_at = {claimed_at} WHERE id = :id"), {"id": run_id, "claim": forged}
        )
      assert written.rowcount == 1  # type: ignore[attr-defined]

      claim = await _claim_as(session, seeded.user_id, seeded.company_id, run_id)

      assert claim["ok"] is True
      assert claim["claimId"] != str(forged)
      row = await _read_claim(session, run_id)
      assert row["booking_claim_id"] == claim["claimId"]
      assert _recent(row["booking_claimed_at"])

  async def test_never_claims_across_companies_wrong_company_id_non_member_viewer(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    other = await seed_company(session)
    run_id = await _insert_run(session, seeded.company_id, seeded.user_id, "paid")

    # A member of another company naming its own company id: no row matches.
    assert await _claim_as(session, other.user_id, other.company_id, run_id) == {"ok": False, "reason": "not_paid", "currentStatus": None}
    # Naming the right company without membership: the write is refused.
    stranger = await _claim_as(session, other.user_id, seeded.company_id, run_id)
    assert stranger["ok"] is False
    assert stranger["reason"] == "db_error"
    assert sqlstate(stranger["dbError"]) == "42501"
    # A viewer of the company may read the run but not claim it.
    viewer = await insert_user(session)
    await insert_company_member(session, seeded.company_id, viewer, "viewer")
    refused = await _claim_as(session, viewer, seeded.company_id, run_id)
    assert refused["reason"] == "db_error"
    assert sqlstate(refused["dbError"]) == "42501"

    assert (await _read_claim(session, run_id))["booking_claim_id"] is None

  async def test_is_callable_by_the_service_role(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    run_id = await _insert_run(session, seeded.company_id, seeded.user_id, "paid")

    claim = await claim_salary_run_booking(session, seeded.company_id, str(run_id))
    assert claim["ok"] is True
    assert claim["claimId"]


class TestReleaseAndFlip:
  async def _claimed_run(self, session: AsyncSession) -> tuple[Seeded, UUID, str]:
    seeded = await seed_company(session)
    run_id = await _insert_run(session, seeded.company_id, seeded.user_id, "paid")
    claim = await _claim_as(session, seeded.user_id, seeded.company_id, run_id)
    assert claim["ok"] is True
    return seeded, run_id, claim["claimId"]

  async def test_releases_only_for_the_holder_token(self, session: AsyncSession) -> None:
    seeded, run_id, token = await self._claimed_run(session)
    log = structlog.get_logger("test_salary_run_booking_claim")

    async with as_user(session, seeded.user_id, seeded.company_id):
      await release_salary_run_booking(session, seeded.company_id, str(run_id), str(uuid4()), log)
      assert (await _read_claim(session, run_id))["booking_claim_id"] == token
      await release_salary_run_booking(session, seeded.company_id, str(run_id), token, log)
      row = await _read_claim(session, run_id)
    assert (row["booking_claim_id"], row["booking_claimed_at"]) == (None, None)

  async def test_lets_only_the_holder_flip_the_run_to_booked_clearing_the_claim_and_then_a_new_claim_is_refused(self, session: AsyncSession) -> None:
    seeded, run_id, token = await self._claimed_run(session)
    args = {
      "company_id": seeded.company_id,
      "salary_run_id": str(run_id),
      "user_id": seeded.user_id,
      "log": structlog.get_logger("test_salary_run_booking_claim"),
    }

    async with as_user(session, seeded.user_id, seeded.company_id):
      # A caller that lost the claim cannot flip the run behind the holder.
      lost = await mark_claimed_run_booked(session, args, str(uuid4()), None)
      assert lost["ok"] is False
      assert (await _read_claim(session, run_id))["status"] == "paid"

      flipped = await mark_claimed_run_booked(session, args, token, None)
      assert flipped["ok"] is True
    assert await _read_claim(session, run_id) == {"status": "booked", "booking_claim_id": None, "booking_claimed_at": None}

    # Booked: nothing left to claim, so a late call posts nothing.
    assert await _claim_as(session, seeded.user_id, seeded.company_id, run_id) == {"ok": False, "reason": "not_paid", "currentStatus": "booked"}
