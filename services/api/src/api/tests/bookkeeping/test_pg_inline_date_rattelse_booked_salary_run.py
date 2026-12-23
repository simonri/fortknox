"""Port of tests/pg/inline-date-rattelse-booked-salary-run.pg.test.ts (migration 20261128170000).

A booked salary run books its verifikat on its payment date and names them by four pointers that do not move, so
correct_entry_metadata refuses to move the date of one while Korrigera lönekörning can correct the run (the rule
correct_entry_lines_inline applies to its lines, and api.bookkeeping.own_correction_flow):

1. It refuses a date change of the verifikat behind each of the four pointers, for a backend caller and for a signed-in
   member, with SQLSTATE P0001, HINT salary_run_correction_own_flow and the run's id as DETAIL; a call that changes the
   text too is refused whole, and nothing is written.
2. A text-only rättelse goes through, also when the call names the date the verifikat already has.
3. The date moves as before when the run is paid, approved or corrected, for a verifikat no run names, and when another
   company's run names it.
4. The date moves once another posted verifikat of the run lies in a locked or closed year or behind the company lock
   date (where Korrigera lönekörning cannot act), and is refused while that verifikat lies on another open day.
5. The refusals the function made before still come first.

Dropped: "signature, security and grants" (the RPC is the Python function api.bookkeeping.journal_rpc).
"""

from dataclasses import dataclass
from datetime import date
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.journal_rpc import RpcError, commit_journal_entry, correct_entry_metadata
from api.tests.banking.pg_world import rows
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_fiscal_period, insert_lines, insert_posted_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

HINT = "salary_run_correction_own_flow"
REFUSAL = "Verifikatet hör till en bokförd lönekörning och rättas med Korrigera lönekörning"
POINTERS = ("salary_entry_id", "avgifter_entry_id", "vacation_entry_id", "pension_entry_id")
LINES = (Line("7210", debit_amount=30000), Line("1930", credit_amount=30000))


@dataclass(frozen=True, slots=True)
class State:
  status: str
  description: str
  entry_date: date
  lines: tuple[tuple[str, int, int], ...]
  log: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Run:
  id: UUID
  voucher: UUID
  other: UUID


def as_posted(entry_date: date, description: str = "Lön", log: tuple[str, ...] = ()) -> State:
  """The verifikat posted with LINES, with this date and text and these rättelser logged."""
  return State("posted", description, entry_date, (("1930", 0, 30000), ("7210", 30000, 0)), log)


class World:
  """A company with an open 2026 and an open 2025."""

  def __init__(self, session: AsyncSession, seeded: Seeded, fp2025: UUID) -> None:
    self.session, self.seeded, self.fp2026, self.fp2025 = session, seeded, seeded.fiscal_period_id, fp2025
    self._numbers = count(1)

  async def execute(self, sql: str, **params: Any) -> None:
    await self.session.execute(text(sql), params)

  async def post(self, entry_date: date, run_id: UUID | None, *, description: str = "Lön") -> UUID:
    """A posted salary_payment verifikat in the year of its date."""
    return await insert_posted_journal_entry(
      self.session,
      self.seeded,
      fiscal_period_id=self.fp2025 if entry_date.year == 2025 else self.fp2026,
      entry_date=entry_date,
      voucher_number=next(self._numbers),
      description=description,
      source_type="salary_payment",
      source_id=run_id,
      lines=LINES,
    )

  async def run(
    self,
    month: int,
    *,
    status: str = "booked",
    pointer: str = "salary_entry_id",
    other_pointer: str = "avgifter_entry_id",
    other_date: date | None = None,
    year: int = 2026,
  ) -> Run:
    """A run with two posted verifikat, both on its payment date unless `other_date` places the second elsewhere:
    `pointer` names the first (the one corrected), `other_pointer` the second."""
    run_id, payment_date = uuid4(), date(year, month, 25)
    voucher = await self.post(payment_date, run_id)
    other = await self.post(other_date or payment_date, run_id, description="Arbetsgivaravgifter")
    await insert_run(self.session, self.seeded, run_id, payment_date, status, {pointer: voucher, other_pointer: other})
    return Run(run_id, voucher, other)

  async def correct(self, entry_id: UUID, *, description: str | None = None, entry_date: date | None = None) -> dict[str, Any]:
    """correct_entry_metadata for a backend caller; None leaves the text or the date as it is."""
    return await correct_entry_metadata(
      self.session,
      self.seeded.company_id,
      entry_id,
      description=description,
      entry_date=entry_date.isoformat() if entry_date else None,
      user_id=self.seeded.user_id,
    )

  async def refused(self, entry_id: UUID, match: str, *, description: str | None = None, entry_date: date) -> RpcError:
    with pytest.raises(RpcError, match=match) as raised:
      await self.correct(entry_id, description=description, entry_date=entry_date)
    return raised.value

  async def moves(self, entry_id: UUID, entry_date: date) -> None:
    """The date moves and one metadata rättelse is logged, the lines untouched."""
    result = await self.correct(entry_id, entry_date=entry_date)
    assert (result["changed"], result["new_entry_date"]) == (True, entry_date.isoformat())
    assert await self.state(entry_id) == as_posted(entry_date, log=("metadata",))

  async def state(self, entry_id: UUID) -> State:
    [entry] = await rows(self.session, "SELECT status, description, entry_date FROM journal_entries WHERE id = :id", id=entry_id)
    lines = await rows(
      self.session,
      "SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :id ORDER BY account_number",
      id=entry_id,
    )
    log = await rows(self.session, "SELECT rattelse_type FROM journal_entry_rattelse_log WHERE journal_entry_id = :id", id=entry_id)
    return State(**entry, lines=tuple(tuple(line.values()) for line in lines), log=tuple(row["rattelse_type"] for row in log))

  async def set_locked(self, period_id: UUID, locked: bool = True) -> None:
    await self.execute("UPDATE fiscal_periods SET locked_at = CASE WHEN :locked THEN now() END WHERE id = :p", p=period_id, locked=locked)

  async def lock_through(self, day: date) -> None:
    await self.execute(
      """
      INSERT INTO company_settings (user_id, company_id, bookkeeping_locked_through) VALUES (:u, :c, :d)
      ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = EXCLUDED.bookkeeping_locked_through
      """,
      u=self.seeded.user_id,
      c=self.seeded.company_id,
      d=day,
    )


async def insert_run(session: AsyncSession, s: Seeded, run_id: UUID, payment_date: date, status: str, pointers: dict[str, UUID]) -> None:
  await session.execute(
    text("""
      INSERT INTO salary_runs
        (id, company_id, user_id, period_year, period_month, payment_date, status,
         salary_entry_id, avgifter_entry_id, vacation_entry_id, pension_entry_id)
      VALUES (:id, :c, :u, :year, :month, :paid, :status, :salary_entry_id, :avgifter_entry_id, :vacation_entry_id, :pension_entry_id)
    """),
    {
      "id": run_id,
      "c": s.company_id,
      "u": s.user_id,
      "year": payment_date.year,
      "month": payment_date.month,
      "paid": payment_date,
      "status": status,
      **dict.fromkeys(POINTERS),
      **pointers,
    },
  )


@pytest_asyncio.fixture
async def world(session: AsyncSession) -> World:
  return await new_world(session)


async def new_world(session: AsyncSession) -> World:
  s = await seed_company(session)
  fp2025 = await insert_fiscal_period(session, s.user_id, s.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
  return World(session, s, fp2025)


def names_the_run(error: RpcError, run: Run) -> None:
  assert (error.sqlstate, error.hint, error.details) == ("P0001", HINT, str(run.id))


class TestDateRattelseOfABookedSalaryRunsVerifikat:
  @pytest.mark.parametrize("pointer", POINTERS)
  async def test_refuses_a_new_date_on_the_verifikat_each_pointer_names_naming_the_run_and_writes_nothing(self, world: World, pointer: str) -> None:
    other_pointer = "avgifter_entry_id" if pointer == "salary_entry_id" else "salary_entry_id"
    run = await world.run(3, pointer=pointer, other_pointer=other_pointer)

    names_the_run(await world.refused(run.voucher, REFUSAL, entry_date=date(2026, 3, 24)), run)
    assert await world.state(run.voucher) == as_posted(date(2026, 3, 25))

  async def test_refuses_a_call_that_changes_the_text_and_the_date_whole(self, world: World) -> None:
    run = await world.run(3)
    names_the_run(await world.refused(run.voucher, REFUSAL, description="Lön mars, rättad text", entry_date=date(2026, 3, 24)), run)
    assert await world.state(run.voucher) == as_posted(date(2026, 3, 25))

  async def test_refuses_a_signed_in_member_calling_it_directly(self, world: World) -> None:
    run = await world.run(3)
    async with as_user(world.session, world.seeded.user_id, world.seeded.company_id):
      with pytest.raises(RpcError, match=REFUSAL) as raised:
        await correct_entry_metadata(world.session, world.seeded.company_id, run.voucher, entry_date="2026-03-24")
    names_the_run(raised.value, run)
    assert (await world.state(run.voucher)).entry_date == date(2026, 3, 25)

  async def test_corrects_the_text_of_the_same_verifikat_also_when_the_call_names_the_date_it_already_has(self, world: World) -> None:
    run = await world.run(3)
    assert (await world.correct(run.voucher, description="Lön mars"))["changed"] is True
    assert (await world.correct(run.voucher, description="Lön mars, rättad text", entry_date=date(2026, 3, 25)))["changed"] is True
    # Nothing to change: the date it has, no text.
    assert (await world.correct(run.voucher, entry_date=date(2026, 3, 25)))["changed"] is False
    assert await world.state(run.voucher) == as_posted(date(2026, 3, 25), "Lön mars, rättad text", ("metadata", "metadata"))

  @pytest.mark.parametrize("status", ["paid", "approved", "corrected"])
  async def test_moves_the_date_as_before_when_the_run_is_not_booked(self, world: World, status: str) -> None:
    run = await world.run(4, status=status)
    await world.moves(run.voucher, date(2026, 4, 24))

  async def test_moves_the_date_as_before_for_a_salary_payment_verifikat_no_run_names(self, world: World) -> None:
    payment_date = date(2026, 5, 25)
    no_run = await world.post(payment_date, None)
    missing_run = await world.post(payment_date, uuid4())
    # A booked run its source_id names, whose pointers name other verifikat.
    stray = await world.post(payment_date, (await world.run(5)).id)
    for voucher in (no_run, missing_run, stray):
      await world.moves(voucher, date(2026, 5, 24))

  async def test_does_not_read_another_companys_run(self, world: World) -> None:
    run_id = uuid4()
    voucher = await world.post(date(2026, 6, 25), run_id)
    # The other company's booked run carries the id this verifikat names and points at it.
    await insert_run(world.session, await seed_company(world.session), run_id, date(2026, 6, 25), "booked", {"salary_entry_id": voucher})
    await world.moves(voucher, date(2026, 6, 24))

  async def test_moves_the_date_once_another_verifikat_of_the_run_lies_in_a_locked_year_and_refuses_while_that_year_is_open(self, world: World) -> None:
    run = await world.run(1, other_date=date(2025, 12, 31))
    # Another day, in an open year: Korrigera lönekörning can still reverse it.
    names_the_run(await world.refused(run.voucher, REFUSAL, entry_date=date(2026, 1, 24)), run)

    await world.set_locked(world.fp2025)
    await world.moves(run.voucher, date(2026, 1, 24))

  async def test_moves_the_date_once_another_verifikat_of_the_run_lies_in_a_closed_year(self, world: World) -> None:
    run = await world.run(1, other_date=date(2025, 12, 31))
    await world.execute("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :p", p=world.fp2025)
    await world.moves(run.voucher, date(2026, 1, 24))

  async def test_moves_the_date_once_another_verifikat_of_the_run_is_on_or_before_the_company_lock_date(self, world: World) -> None:
    run = await world.run(2, other_date=date(2026, 2, 10))
    await world.lock_through(date(2026, 2, 9))
    names_the_run(await world.refused(run.voucher, REFUSAL, entry_date=date(2026, 2, 24)), run)

    await world.lock_through(date(2026, 2, 10))
    await world.moves(run.voucher, date(2026, 2, 24))


class TestTheRefusalsMadeBeforeComeFirst:
  async def test_refuses_a_run_verifikat_a_posted_storno_already_reverses_with_the_storno_sentence(self, world: World) -> None:
    run = await world.run(12, year=2025)
    # A storno in 2026 booked while 2025 was locked, then 2025 reopened: the original stays posted in its year.
    await world.set_locked(world.fp2025)
    storno_id = uuid4()
    await world.execute(
      """
      INSERT INTO journal_entries
        (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status, reverses_id)
      VALUES (:id, :u, :c, :fp, 0, 'A', '2026-01-15', 'Storno av verifikat (2025-12-25): Lön', 'storno', 'draft', :original)
      """,
      id=storno_id,
      u=world.seeded.user_id,
      c=world.seeded.company_id,
      fp=world.fp2026,
      original=run.voucher,
    )
    await insert_lines(world.session, storno_id, (Line("1930", debit_amount=30000), Line("7210", credit_amount=30000)))
    await commit_journal_entry(world.session, world.seeded.company_id, storno_id)
    await world.set_locked(world.fp2025, False)

    error = await world.refused(run.voucher, "Verifikationen är redan rättad med storno i en senare period", entry_date=date(2025, 12, 24))
    assert error.hint is None
    assert await world.state(run.voucher) == as_posted(date(2025, 12, 25))

  async def test_keeps_the_period_refusals_for_a_run_verifikat_whose_own_period_is_locked_or_behind_the_lock_date(
    self, world: World, session: AsyncSession
  ) -> None:
    in_locked_year = await world.run(1)
    await world.set_locked(world.fp2026)
    assert (await world.refused(in_locked_year.voucher, "stängd eller låst", entry_date=date(2026, 1, 24))).hint is None

    lock_dated = await new_world(session)
    behind_lock_date = await lock_dated.run(1)
    await lock_dated.lock_through(date(2026, 1, 31))
    assert (await lock_dated.refused(behind_lock_date.voucher, r"låst t\.o\.m", entry_date=date(2026, 1, 24))).hint is None

  async def test_keeps_the_lock_date_refusal_for_a_new_date_on_or_before_the_company_lock_date(self, world: World) -> None:
    run = await world.run(3)
    await world.lock_through(date(2026, 3, 10))
    assert (await world.refused(run.voucher, r"låst t\.o\.m", entry_date=date(2026, 3, 5))).hint is None
    assert (await world.state(run.voucher)).entry_date == date(2026, 3, 25)

  async def test_keeps_the_same_period_refusal_for_a_new_date_outside_the_fiscal_period(self, world: World) -> None:
    run = await world.run(1)
    assert (await world.refused(run.voucher, "Nytt datum måste ligga inom samma bokföringsperiod", entry_date=date(2025, 12, 31))).hint is None
    assert (await world.state(run.voucher)).entry_date == date(2026, 1, 25)
