"""Port of tests/pg/inline-rattelse-booked-salary-run.pg.test.ts (migration 20261128150000).

A booked salary run names its verifikat by four pointers that do not move, so correct_entry_lines_inline refuses to
strike the lines of one while Korrigera lönekörning can correct the run (the rule api.bookkeeping.own_correction_flow
reads):

1. It refuses the verifikat behind each of the four pointers, for a backend caller and for a signed-in member, with
   SQLSTATE P0001, HINT salary_run_correction_own_flow and the run's id as DETAIL, and nothing is written.
2. It strikes as before when the run is paid, approved or corrected, for a salary_payment verifikat no run names, and
   when another company's run names it.
3. It strikes as before once another posted verifikat of the run lies in a locked or closed year, or on or before the
   company lock date (where Korrigera lönekörning cannot act), and still refuses while it lies on another open day.
4. A run verifikat whose own period is locked or behind the lock date still gets the period refusals.
5. correct_entry_metadata still corrects the text of a booked run's verifikat and refuses an in-period date.

The company, its runs and its verifikat are the date suite's (test_pg_inline_date_rattelse_booked_salary_run).
Dropped: "signature, security and grants" (the RPC is the Python function api.bookkeeping.journal_rpc).
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.journal_rpc import RpcError, correct_entry_lines_inline
from api.tests.bookkeeping.test_pg_inline_date_rattelse_booked_salary_run import (
  POINTERS,
  REFUSAL,
  State,
  World,
  as_posted,
  insert_run,
  names_the_run,
  new_world,
)
from api.tests.fixtures.pg import as_user, scalar, seed_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# The struck 7210 debit, replaced by the same amount on 7220.
REPLACEMENT = [{"account_number": "7220", "debit_amount": 30000, "credit_amount": 0}]


def struck(entry_date: date) -> State:
  return State("posted", "Lön", entry_date, (("1930", 0, 30000), ("7220", 30000, 0)), ("lines",))


async def salary_world(session: AsyncSession) -> World:
  """The date suite's company, with 7220 in the chart (the replacement line's account)."""
  w = await new_world(session)
  await w.execute(
    """
    INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
    VALUES (:u, :c, '7220', 'Löner till tjänstemän', 7, 'expense', 'debit') ON CONFLICT DO NOTHING
    """,
    u=w.seeded.user_id,
    c=w.seeded.company_id,
  )
  return w


@pytest_asyncio.fixture
async def world(session: AsyncSession) -> World:
  return await salary_world(session)


async def strike(w: World, voucher: UUID, user_id: UUID | None) -> dict[str, Any]:
  cost_line = await scalar(w.session, "SELECT id FROM journal_entry_lines WHERE journal_entry_id = :e AND account_number = '7210'", e=voucher)
  return await correct_entry_lines_inline(w.session, w.seeded.company_id, voucher, [cost_line], REPLACEMENT, user_id)


async def refused(w: World, voucher: UUID, match: str = REFUSAL) -> RpcError:
  with pytest.raises(RpcError, match=match) as raised:
    await strike(w, voucher, w.seeded.user_id)
  return raised.value


async def strikes(w: World, voucher: UUID, entry_date: date) -> None:
  result = await strike(w, voucher, w.seeded.user_id)
  assert (result["struck_count"], result["added_count"]) == (1, 1)
  assert await w.state(voucher) == struck(entry_date)


class TestInlineRattelseOfABookedSalaryRunsVerifikat:
  @pytest.mark.parametrize("pointer", POINTERS)
  async def test_refuses_the_verifikat_each_pointer_names_naming_the_run_and_writes_nothing(self, world: World, pointer: str) -> None:
    other_pointer = "avgifter_entry_id" if pointer == "salary_entry_id" else "salary_entry_id"
    run = await world.run(3, pointer=pointer, other_pointer=other_pointer)
    names_the_run(await refused(world, run.voucher), run)
    assert await world.state(run.voucher) == as_posted(date(2026, 3, 25))

  async def test_refuses_a_signed_in_member_calling_it_directly(self, world: World) -> None:
    run = await world.run(3)
    async with as_user(world.session, world.seeded.user_id, world.seeded.company_id):
      with pytest.raises(RpcError, match=REFUSAL) as raised:
        await strike(world, run.voucher, None)
    names_the_run(raised.value, run)
    assert await world.state(run.voucher) == as_posted(date(2026, 3, 25))

  @pytest.mark.parametrize("status", ["paid", "approved", "corrected"])
  async def test_strikes_as_before_when_the_run_is_not_booked(self, world: World, status: str) -> None:
    run = await world.run(4, status=status)
    await strikes(world, run.voucher, date(2026, 4, 25))

  async def test_strikes_as_before_for_a_salary_payment_verifikat_no_run_names(self, world: World) -> None:
    payment_date = date(2026, 5, 25)
    no_run = await world.post(payment_date, None)
    missing_run = await world.post(payment_date, uuid4())
    # A booked run its source_id names, whose pointers name other verifikat.
    stray = await world.post(payment_date, (await world.run(5)).id)
    for voucher in (no_run, missing_run, stray):
      await strikes(world, voucher, payment_date)

  async def test_does_not_read_another_companys_run(self, world: World) -> None:
    run_id, payment_date = uuid4(), date(2026, 6, 25)
    voucher = await world.post(payment_date, run_id)
    # The other company's booked run carries the id this verifikat names and points at it.
    await insert_run(world.session, await seed_company(world.session), run_id, payment_date, "booked", {"salary_entry_id": voucher})
    await strikes(world, voucher, payment_date)

  async def test_strikes_once_another_verifikat_of_the_run_lies_in_a_locked_year_and_refuses_while_that_year_is_open(self, world: World) -> None:
    run = await world.run(1, other_date=date(2025, 12, 31))
    # Another day, in an open year: Korrigera lönekörning can still reverse it.
    names_the_run(await refused(world, run.voucher), run)

    await world.set_locked(world.fp2025)
    await strikes(world, run.voucher, date(2026, 1, 25))

  async def test_strikes_once_another_verifikat_of_the_run_lies_in_a_closed_year(self, world: World) -> None:
    run = await world.run(1, other_date=date(2025, 12, 31))
    await world.execute("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :p", p=world.fp2025)
    await strikes(world, run.voucher, date(2026, 1, 25))

  async def test_strikes_once_another_verifikat_of_the_run_is_on_or_before_the_company_lock_date(self, world: World) -> None:
    run = await world.run(2, other_date=date(2026, 2, 10))
    # The lock date before the other verifikat: it is still reversible.
    await world.lock_through(date(2026, 2, 9))
    names_the_run(await refused(world, run.voucher), run)

    await world.lock_through(date(2026, 2, 10))
    await strikes(world, run.voucher, date(2026, 2, 25))

  async def test_keeps_the_period_refusals_for_a_run_verifikat_whose_own_period_is_locked_or_behind_the_lock_date(
    self, session: AsyncSession, world: World
  ) -> None:
    in_locked_year = await world.run(1)
    await world.set_locked(world.fp2026)
    assert (await refused(world, in_locked_year.voucher, "stängd eller låst")).hint is None

    lock_dated = await salary_world(session)
    behind_lock_date = await lock_dated.run(1)
    await lock_dated.lock_through(date(2026, 1, 31))
    assert (await refused(lock_dated, behind_lock_date.voucher, r"låst t\.o\.m")).hint is None


class TestCorrectEntryMetadataOfABookedSalaryRunsVerifikat:
  async def test_still_corrects_the_text_and_refuses_an_in_period_date(self, world: World) -> None:
    run = await world.run(7)
    assert (await world.correct(run.voucher, description="Lön juli, rättad text"))["changed"] is True
    names_the_run(await world.refused(run.voucher, REFUSAL, entry_date=date(2026, 7, 24)), run)
    assert await world.state(run.voucher) == as_posted(date(2026, 7, 25), "Lön juli, rättad text", ("metadata",))
