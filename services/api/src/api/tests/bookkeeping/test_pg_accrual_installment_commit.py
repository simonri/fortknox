"""Port of tests/pg/accrual-installment-commit.pg.test.ts (migrations 20261113020117 and 20261112181809): a
periodisering month reaches the books at most once.

commit_accrual_installment posts the verifikat and marks the month in one transaction, answers not_pending and writes
nothing for a month that is no longer waiting, lets exactly one of two racing runs post, draws no voucher number for
the loser or for a refused draft, and takes the voucher down with it when the month cannot be marked.
commit_accrual_dissolution does the same for "lös upp resten nu": one verifikat for exactly the pending months its
amount was added up from, and the schedule's completion. The two are raced against each other in both orders.

Both are Python functions (api.bookkeeping.journal_rpc); the engine doors around them, which also cancel the draft, are
test_accrual_installment_commit.py's. Accounted's withUserContext is `as_user`; its superuser pool and its service_role
client are both a session without a signed-in user. Cases that need two connections, or a transaction that really
ends, run on a scratch database of this module's own.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import journal_rpc
from api.bookkeeping.journal_rpc import RpcError
from api.tests.banking.pg_world import backend_pid, rows, scalar, scratch_engine_for, wait_blocked
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_company_member, insert_draft_journal_entry, insert_lines, insert_user, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

NOT_PENDING = {"outcome": "not_pending"}
UNNUMBERED = {"status": "draft", "voucher_number": 0}
WAITING = {"status": "pending", "journal_entry_id": None}
FEBRUARY, MARCH = date(2026, 2, 1), date(2026, 3, 1)
FUNCTIONS = ("commit_accrual_installment", "commit_accrual_dissolution")


class Accrual:
  """A company with one active förutbetald kostnad schedule (1730 to 6310)."""

  def __init__(self, seeded: Seeded, schedule_id: UUID) -> None:
    self.seeded, self.schedule_id = seeded, schedule_id
    self.company_id, self.user_id = seeded.company_id, seeded.user_id

  async def month(self, session: AsyncSession, period_month: date = MARCH) -> UUID:
    month_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO accrual_schedule_installments (id, user_id, company_id, schedule_id, period_month, amount, status)
        VALUES (:id, :u, :c, :s, :m, 1000, 'pending')
      """),
      {"id": month_id, "u": self.user_id, "c": self.company_id, "s": self.schedule_id, "m": period_month},
    )
    return month_id

  async def two_months(self, session: AsyncSession) -> list[UUID]:
    return [await self.month(session, FEBRUARY), await self.month(session, MARCH)]

  async def draft(self, session: AsyncSession, amount: int = 1000, **header: Any) -> UUID:
    """A balanced accrual draft, the shape post_due_installments drafts for a month."""
    header = {"source_type": "accrual", "source_id": self.schedule_id, **header}
    entry_id = await insert_draft_journal_entry(session, self.seeded, entry_date=MARCH, description="Periodisering 2026-03: Försäkring", **header)
    await insert_lines(session, entry_id, (Line("6310", debit_amount=amount), Line("1730", credit_amount=amount)))
    return entry_id

  async def commit_month(self, session: AsyncSession, month_id: UUID, entry_id: UUID) -> dict[str, Any]:
    return await journal_rpc.commit_accrual_installment(session, self.company_id, str(month_id), str(entry_id))

  async def dissolve(self, session: AsyncSession, month_ids: list[UUID], entry_id: UUID) -> dict[str, Any]:
    return await journal_rpc.commit_accrual_dissolution(session, self.company_id, str(self.schedule_id), str(entry_id), [str(m) for m in month_ids])

  async def post_with(self, fn: str, session: AsyncSession, month_id: UUID, entry_id: UUID) -> dict[str, Any]:
    if fn == "commit_accrual_installment":
      return await self.commit_month(session, month_id, entry_id)
    return await self.dissolve(session, [month_id], entry_id)

  async def posted_entries(self, session: AsyncSession) -> list[UUID]:
    """The posted verifikat of the schedule: what the books carry for it."""
    sql = "SELECT id FROM journal_entries WHERE company_id = :c AND source_type = 'accrual' AND source_id = :s AND status = 'posted'"
    return [r["id"] for r in await rows(session, sql, c=self.company_id, s=self.schedule_id)]

  async def schedule_status(self, session: AsyncSession) -> str:
    return await scalar(session, "SELECT status FROM accrual_schedules WHERE id = :s", s=self.schedule_id)

  async def storno_count(self, session: AsyncSession) -> int:
    return await scalar(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c AND source_type = 'storno'", c=self.company_id)

  async def last_number(self, session: AsyncSession) -> int:
    sql = "SELECT last_number FROM voucher_sequences WHERE company_id = :c AND fiscal_period_id = :fp AND voucher_series = 'A'"
    return await scalar(session, sql, c=self.company_id, fp=self.seeded.fiscal_period_id) or 0


async def seed_schedule(session: AsyncSession) -> Accrual:
  s = await seed_company(session)
  supplier_id, invoice_id, schedule_id = uuid4(), uuid4(), uuid4()
  ids = {"u": s.user_id, "c": s.company_id}
  await session.execute(text("INSERT INTO suppliers (id, user_id, company_id, name) VALUES (:id, :u, :c, 'Försäkrings AB')"), {"id": supplier_id, **ids})
  await session.execute(
    text("""
      INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
                                     subtotal, vat_amount, total)
      VALUES (:id, :u, :c, :supplier, 1, 'F-1', '2026-01-15', '2026-02-14', 12000, 3000, 15000)
    """),
    {"id": invoice_id, "supplier": supplier_id, **ids},
  )
  await session.execute(
    text("""
      INSERT INTO accrual_schedules (id, user_id, company_id, direction, supplier_invoice_id, balance_account, target_account, total_amount,
                                     period_start, period_end, months)
      VALUES (:id, :u, :c, 'expense', :invoice, '1730', '6310', 12000, '2026-01-01', '2026-12-31', 12)
    """),
    {"id": schedule_id, "invoice": invoice_id, **ids},
  )
  return Accrual(s, schedule_id)


async def month_state(session: AsyncSession, month_id: UUID) -> dict[str, Any]:
  return (await rows(session, "SELECT status, journal_entry_id FROM accrual_schedule_installments WHERE id = :id", id=month_id))[0]


async def entry_state(session: AsyncSession, entry_id: UUID) -> dict[str, Any]:
  return (await rows(session, "SELECT status, voucher_number FROM journal_entries WHERE id = :id", id=entry_id))[0]


def posted_by(entry_id: UUID) -> dict[str, Any]:
  return {"status": "posted", "journal_entry_id": entry_id}


async def refusal_code(work: Awaitable[Any]) -> str:
  with pytest.raises(RpcError) as raised:
    await work
  return raised.value.code


async def keep_month_pending(session: AsyncSession, month_id: UUID) -> None:
  """Stands in for anything that keeps the row as it was (a policy, a trigger): the old two-statement shape left the
  verifikat posted here. Rolled back with the test."""
  await session.execute(
    text(f"""
      CREATE FUNCTION pg_test_keep_month_pending() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN
        IF NEW.id = '{month_id}'::uuid AND NEW.status = 'posted' THEN RETURN NULL; END IF;
        RETURN NEW;
      END; $$
    """)
  )
  await session.execute(
    text("""
      CREATE TRIGGER pg_test_keep_month_pending BEFORE UPDATE ON accrual_schedule_installments
        FOR EACH ROW EXECUTE FUNCTION pg_test_keep_month_pending()
    """)
  )


class TestInstallmentAndMonthInOneTransaction:
  async def test_posts_the_draft_and_marks_the_month_posted_pointing_at_it(self, session: AsyncSession) -> None:
    accrual = await seed_schedule(session)
    month_id = await accrual.month(session)
    entry_id = await accrual.draft(session)
    before = await accrual.last_number(session)

    assert await accrual.commit_month(session, month_id, entry_id) == {"outcome": "posted", "voucher_number": before + 1}

    assert await entry_state(session, entry_id) == {"status": "posted", "voucher_number": before + 1}
    assert await month_state(session, month_id) == posted_by(entry_id)
    assert await scalar(session, "SELECT posted_at FROM accrual_schedule_installments WHERE id = :id", id=month_id) is not None

  async def test_a_second_run_on_the_same_month_posts_nothing_not_pending_its_draft_unnumbered(self, session: AsyncSession) -> None:
    accrual = await seed_schedule(session)
    month_id = await accrual.month(session)
    first = await accrual.draft(session)
    await accrual.commit_month(session, month_id, first)
    after = await accrual.last_number(session)

    # The rerun, or the run that came second: its own draft for the same month.
    second = await accrual.draft(session)
    assert await accrual.commit_month(session, month_id, second) == NOT_PENDING

    assert await entry_state(session, second) == UNNUMBERED
    assert await accrual.last_number(session) == after
    assert await accrual.posted_entries(session) == [first]
    assert await month_state(session, month_id) == posted_by(first)

  async def test_a_run_killed_between_its_draft_and_its_commit_leaves_the_month_waiting_and_the_next_run_posts_it_once(self, session: AsyncSession) -> None:
    accrual = await seed_schedule(session)
    month_id = await accrual.month(session)
    # The killed run got as far as its draft: no number, and the month untouched.
    abandoned = await accrual.draft(session)
    assert await month_state(session, month_id) == WAITING
    before = await accrual.last_number(session)

    following = await accrual.draft(session)
    assert (await accrual.commit_month(session, month_id, following))["outcome"] == "posted"

    assert await accrual.posted_entries(session) == [following]
    assert await entry_state(session, abandoned) == UNNUMBERED
    assert await accrual.last_number(session) == before + 1

  @pytest.mark.parametrize("status", ["cancelled", "posted"])
  async def test_a_month_that_is_no_longer_waiting_is_not_posted_again(self, session: AsyncSession, status: str) -> None:
    accrual = await seed_schedule(session)
    month_id = await accrual.month(session)
    # A posted month needs its verifikat (accrual_installments_posted_consistent).
    if status == "posted":
      await accrual.commit_month(session, month_id, await accrual.draft(session))
    else:
      await session.execute(text("UPDATE accrual_schedule_installments SET status = 'cancelled' WHERE id = :id"), {"id": month_id})
    before = await accrual.last_number(session)
    entry_id = await accrual.draft(session)

    assert await accrual.commit_month(session, month_id, entry_id) == NOT_PENDING

    assert await entry_state(session, entry_id) == UNNUMBERED
    assert await accrual.last_number(session) == before
    assert (await month_state(session, month_id))["status"] == status

  async def test_a_month_that_no_longer_exists_re_planned_away_is_not_pending(self, session: AsyncSession) -> None:
    accrual = await seed_schedule(session)
    entry_id = await accrual.draft(session)
    assert await accrual.commit_month(session, uuid4(), entry_id) == NOT_PENDING
    assert await entry_state(session, entry_id) == UNNUMBERED


class TestInstallmentRefusals:
  @pytest.mark.parametrize(
    "header",
    [
      pytest.param({"source_type": "manual"}, id="a draft that is not an accrual"),
      pytest.param({"source_id": None}, id="a draft without a schedule"),
      pytest.param({"source_id": uuid4()}, id="a draft of another schedule"),
    ],
  )
  async def test_a_draft_that_is_not_this_schedule_s_is_refused(self, session: AsyncSession, header: dict[str, Any]) -> None:
    accrual = await seed_schedule(session)
    month_id = await accrual.month(session)
    entry_id = await accrual.draft(session, **header)
    before = await accrual.last_number(session)

    assert await refusal_code(accrual.commit_month(session, month_id, entry_id)) == "22023"

    assert await entry_state(session, entry_id) == UNNUMBERED
    assert await month_state(session, month_id) == WAITING
    assert await accrual.last_number(session) == before

  async def test_a_draft_whose_amount_is_not_the_month_amount_is_refused(self, session: AsyncSession) -> None:
    accrual = await seed_schedule(session)
    month_id = await accrual.month(session)
    entry_id = await accrual.draft(session, 999)
    assert await refusal_code(accrual.commit_month(session, month_id, entry_id)) == "23514"
    assert await entry_state(session, entry_id) == UNNUMBERED
    assert await month_state(session, month_id) == WAITING

  async def test_a_month_that_cannot_be_marked_takes_the_voucher_down_with_it(self, session: AsyncSession) -> None:
    accrual = await seed_schedule(session)
    month_id = await accrual.month(session)
    entry_id = await accrual.draft(session)
    before = await accrual.last_number(session)
    await keep_month_pending(session, month_id)

    assert await refusal_code(accrual.commit_month(session, month_id, entry_id)) == "23514"

    assert await entry_state(session, entry_id) == UNNUMBERED
    assert await month_state(session, month_id) == WAITING
    assert await accrual.last_number(session) == before
    assert await accrual.posted_entries(session) == []


class TestWhoMayPostAMonth:
  async def test_a_member_who_keeps_the_books_posts_the_month_under_their_own_rights(self, session: AsyncSession) -> None:
    accrual = await seed_schedule(session)
    month_id = await accrual.month(session)
    entry_id = await accrual.draft(session)
    async with as_user(session, accrual.user_id):
      assert (await accrual.commit_month(session, month_id, entry_id))["outcome"] == "posted"
    assert await month_state(session, month_id) == posted_by(entry_id)

  async def test_someone_outside_the_company_is_refused_and_nothing_is_posted(self, session: AsyncSession) -> None:
    accrual = await seed_schedule(session)
    month_id = await accrual.month(session)
    entry_id = await accrual.draft(session)
    async with as_user(session, await insert_user(session)):
      assert await refusal_code(accrual.commit_month(session, month_id, entry_id)) == "42501"
    assert await entry_state(session, entry_id) == UNNUMBERED
    assert await month_state(session, month_id) == WAITING

  # "service_role, the daily cron's caller, posts the month": a session without a signed-in user, which is how the
  # first case of TestInstallmentAndMonthInOneTransaction posts, with the same assertions.


class TestDissolution:
  async def test_posts_the_draft_marks_exactly_the_pending_months_and_completes_the_schedule(self, session: AsyncSession) -> None:
    accrual = await seed_schedule(session)
    earlier = await accrual.month(session, date(2026, 1, 1))
    earlier_entry = await accrual.draft(session)
    await accrual.commit_month(session, earlier, earlier_entry)
    rest = await accrual.two_months(session)
    entry_id = await accrual.draft(session, 2000)
    before = await accrual.last_number(session)

    assert await accrual.dissolve(session, rest, entry_id) == {"outcome": "posted", "voucher_number": before + 1}

    assert await entry_state(session, entry_id) == {"status": "posted", "voucher_number": before + 1}
    assert [await month_state(session, m) for m in rest] == [posted_by(entry_id)] * 2
    # The month posted before keeps its own verifikat.
    assert await month_state(session, earlier) == posted_by(earlier_entry)
    assert await accrual.schedule_status(session) == "completed"

  @pytest.mark.parametrize("change", ["posted", "added"])
  async def test_a_month_posted_or_added_since_the_read_is_not_pending_and_nothing_is_written(self, session: AsyncSession, change: str) -> None:
    accrual = await seed_schedule(session)
    a, b = await accrual.two_months(session)
    if change == "posted":
      await accrual.commit_month(session, a, await accrual.draft(session))
    else:
      await accrual.month(session, date(2026, 4, 1))
    entry_id = await accrual.draft(session, 2000)
    before = await accrual.last_number(session)

    assert await accrual.dissolve(session, [a, b], entry_id) == NOT_PENDING

    assert await entry_state(session, entry_id) == UNNUMBERED
    assert await month_state(session, b) == WAITING
    assert await accrual.schedule_status(session) == "active"
    assert await accrual.last_number(session) == before

  @pytest.mark.parametrize("status", ["cancelled", "completed"])
  async def test_a_schedule_that_is_not_active_is_not_pending_and_nothing_is_written(self, session: AsyncSession, status: str) -> None:
    accrual = await seed_schedule(session)
    month_id = await accrual.month(session, FEBRUARY)
    await session.execute(text("UPDATE accrual_schedules SET status = :st WHERE id = :id"), {"st": status, "id": accrual.schedule_id})
    entry_id = await accrual.draft(session)
    assert await accrual.dissolve(session, [month_id], entry_id) == NOT_PENDING
    assert await entry_state(session, entry_id) == UNNUMBERED
    assert await month_state(session, month_id) == WAITING

  @pytest.mark.parametrize(
    ("amount", "header", "code"),
    [
      pytest.param(2000, {"source_type": "manual"}, "22023", id="a draft that is not an accrual"),
      pytest.param(2000, {"source_id": uuid4()}, "22023", id="a draft of another schedule"),
      pytest.param(1000, {}, "23514", id="a draft whose amount is not the months' sum"),
    ],
  )
  async def test_a_draft_that_does_not_carry_the_months_is_refused(self, session: AsyncSession, amount: int, header: dict[str, Any], code: str) -> None:
    accrual = await seed_schedule(session)
    months = await accrual.two_months(session)
    entry_id = await accrual.draft(session, amount, **header)
    before = await accrual.last_number(session)

    assert await refusal_code(accrual.dissolve(session, months, entry_id)) == code

    assert await entry_state(session, entry_id) == UNNUMBERED
    assert [await month_state(session, m) for m in months] == [WAITING] * 2
    assert await accrual.schedule_status(session) == "active"
    assert await accrual.last_number(session) == before

  async def test_a_month_that_cannot_be_marked_takes_the_voucher_and_the_other_months_down_with_it(self, session: AsyncSession) -> None:
    accrual = await seed_schedule(session)
    kept, stuck = await accrual.two_months(session)
    entry_id = await accrual.draft(session, 2000)
    before = await accrual.last_number(session)
    await keep_month_pending(session, stuck)

    assert await refusal_code(accrual.dissolve(session, [kept, stuck], entry_id)) == "23514"

    assert await entry_state(session, entry_id) == UNNUMBERED
    assert [await month_state(session, m) for m in (kept, stuck)] == [WAITING] * 2
    assert await accrual.schedule_status(session) == "active"
    assert await accrual.last_number(session) == before

  async def test_a_signed_in_member_and_the_service_both_post_it_someone_outside_the_company_is_refused(self, session: AsyncSession) -> None:
    member = await seed_schedule(session)
    member_month = await member.month(session, FEBRUARY)
    async with as_user(session, member.user_id):
      assert (await member.dissolve(session, [member_month], await member.draft(session)))["outcome"] == "posted"
    assert await member.schedule_status(session) == "completed"

    cron = await seed_schedule(session)
    cron_month = await cron.month(session, FEBRUARY)
    cron_draft = await cron.draft(session)
    assert (await cron.dissolve(session, [cron_month], cron_draft))["outcome"] == "posted"
    assert await month_state(session, cron_month) == posted_by(cron_draft)
    assert await cron.schedule_status(session) == "completed"

    other = await seed_schedule(session)
    other_month = await other.month(session, FEBRUARY)
    other_draft = await other.draft(session)
    async with as_user(session, await insert_user(session)):
      assert await refusal_code(other.dissolve(session, [other_month], other_draft)) == "42501"
    assert await entry_state(session, other_draft) == UNNUMBERED


@pytest.mark.parametrize("fn", FUNCTIONS)
class TestAMemberPostsAndAReaderMayNot:
  async def test_a_member_posts_the_month(self, session: AsyncSession, fn: str) -> None:
    accrual = await seed_schedule(session)
    month_id = await accrual.month(session)
    entry_id = await accrual.draft(session)
    writer = await insert_user(session)
    await insert_company_member(session, accrual.company_id, writer, "member")
    async with as_user(session, writer):
      assert (await accrual.post_with(fn, session, month_id, entry_id))["outcome"] == "posted"
    assert (await month_state(session, month_id))["status"] == "posted"

  async def test_a_viewer_is_refused_and_nothing_is_posted(self, session: AsyncSession, fn: str) -> None:
    accrual = await seed_schedule(session)
    month_id = await accrual.month(session)
    entry_id = await accrual.draft(session)
    reader = await insert_user(session)
    await insert_company_member(session, accrual.company_id, reader, "viewer")
    before = await accrual.last_number(session)
    async with as_user(session, reader):
      assert await refusal_code(accrual.post_with(fn, session, month_id, entry_id)) == "42501"
    assert await entry_state(session, entry_id) == UNNUMBERED
    assert await month_state(session, month_id) == WAITING
    assert await accrual.last_number(session) == before


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "accrual_installment_commit") as url:
    yield url


@pytest_asyncio.fixture
async def engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  async with scratch_engine_for(scratch_url, "test_accrual_installment_commit") as eng:
    yield eng


async def committed[T](engine: AsyncEngine, fn: Callable[[AsyncSession], Awaitable[T]]) -> T:
  """Run `fn` in a transaction of its own and commit it (the TS's autocommitting pool)."""
  async with AsyncSession(engine, expire_on_commit=False) as s:
    result = await fn(s)
    await s.commit()
  return result


class Race:
  """Two connections: `first` runs its call and holds its transaction open, `second` is seen waiting on it, then
  `first` ends (committed or rolled back) and `second` answers."""

  def __init__(self, engine: AsyncEngine) -> None:
    self.engine = engine

  async def run[T](
    self, first_call: Callable[[AsyncSession], Awaitable[dict[str, Any]]], second_call: Callable[[AsyncSession], Awaitable[T]], *, commit: bool = True
  ) -> T:
    async with AsyncSession(self.engine) as first, AsyncSession(self.engine) as second:
      assert (await first_call(first))["outcome"] == "posted"
      pid = await backend_pid(second)
      pending = asyncio.ensure_future(second_call(second))
      try:
        await wait_blocked(self.engine, pid)
      finally:
        await (first.commit() if commit else first.rollback())
        await asyncio.wait([pending])
      answer = pending.result()
      await second.commit()
      return answer


@pytest.fixture
def race(engine: AsyncEngine) -> Race:
  return Race(engine)


class TestTwoRunsOnTheSameMonth:
  async def test_the_second_waits_for_the_first_and_then_posts_nothing_one_verifikat_one_number_no_reversal(self, engine: AsyncEngine, race: Race) -> None:
    accrual = await committed(engine, seed_schedule)
    month_id = await committed(engine, accrual.month)
    first_draft, second_draft = await committed(engine, accrual.draft), await committed(engine, accrual.draft)

    answer = await race.run(lambda s: accrual.commit_month(s, month_id, first_draft), lambda s: accrual.commit_month(s, month_id, second_draft))
    assert answer == NOT_PENDING

    async with AsyncSession(engine) as probe:
      assert await accrual.posted_entries(probe) == [first_draft]
      assert await entry_state(probe, second_draft) == UNNUMBERED
      assert await accrual.last_number(probe) == 1
      assert await month_state(probe, month_id) == posted_by(first_draft)
      # Nothing was stornoed to get here.
      assert await accrual.storno_count(probe) == 0

  async def test_a_first_run_that_fails_releases_the_month_to_the_second(self, engine: AsyncEngine, race: Race) -> None:
    accrual = await committed(engine, seed_schedule)
    month_id = await committed(engine, accrual.month)
    first_draft, second_draft = await committed(engine, accrual.draft), await committed(engine, accrual.draft)

    # The first run dies before its transaction commits: nothing of it stays.
    answer = await race.run(lambda s: accrual.commit_month(s, month_id, first_draft), lambda s: accrual.commit_month(s, month_id, second_draft), commit=False)
    assert answer["outcome"] == "posted"

    async with AsyncSession(engine) as probe:
      assert await accrual.posted_entries(probe) == [second_draft]
      assert await entry_state(probe, first_draft) == UNNUMBERED
      assert await month_state(probe, month_id) == posted_by(second_draft)


class TestDissolutionOnRealConnections:
  async def test_a_run_killed_inside_the_transaction_leaves_every_month_waiting_and_the_next_run_posts_each_once(self, engine: AsyncEngine) -> None:
    accrual = await committed(engine, seed_schedule)
    months = await committed(engine, accrual.two_months)
    entry_id = await committed(engine, lambda s: accrual.draft(s, 2000))
    async with AsyncSession(engine) as killed:
      assert (await accrual.dissolve(killed, months, entry_id))["outcome"] == "posted"
      # The function never returns to the application: nothing of it stays.
      await killed.rollback()

    async with AsyncSession(engine) as probe:
      assert await entry_state(probe, entry_id) == UNNUMBERED
      assert [await month_state(probe, m) for m in months] == [WAITING] * 2
      assert await accrual.last_number(probe) == 0

    # The next posting run books the months one by one, each once.
    for month_id in months:
      draft = await committed(engine, accrual.draft)
      answer = await committed(engine, lambda s, m=month_id, d=draft: accrual.commit_month(s, m, d))
      assert answer["outcome"] == "posted"
    async with AsyncSession(engine) as probe:
      assert len(await accrual.posted_entries(probe)) == 2
      assert await accrual.last_number(probe) == 2
      assert await accrual.storno_count(probe) == 0

  async def test_the_month_first_the_dissolution_waits_then_posts_nothing_and_the_next_try_posts_the_rest(self, engine: AsyncEngine, race: Race) -> None:
    accrual = await committed(engine, seed_schedule)
    a, b = await committed(engine, accrual.two_months)
    month_draft = await committed(engine, accrual.draft)
    rest_draft = await committed(engine, lambda s: accrual.draft(s, 2000))

    answer = await race.run(lambda s: accrual.commit_month(s, a, month_draft), lambda s: accrual.dissolve(s, [a, b], rest_draft))
    assert answer == NOT_PENDING

    # No month points at a verifikat that had to be stornoed.
    async with AsyncSession(engine) as probe:
      assert await month_state(probe, a) == posted_by(month_draft)
      assert await month_state(probe, b) == WAITING
      assert await entry_state(probe, rest_draft) == UNNUMBERED

    # The person tries again from what is pending now.
    retry = await committed(engine, accrual.draft)
    assert (await committed(engine, lambda s: accrual.dissolve(s, [b], retry)))["outcome"] == "posted"
    async with AsyncSession(engine) as probe:
      assert await month_state(probe, b) == posted_by(retry)
      assert await accrual.last_number(probe) == 2
      assert await accrual.storno_count(probe) == 0
      assert await accrual.schedule_status(probe) == "completed"

  async def test_the_dissolution_first_the_month_waits_then_posts_nothing_one_verifikat_for_both_months(self, engine: AsyncEngine, race: Race) -> None:
    accrual = await committed(engine, seed_schedule)
    a, b = await committed(engine, accrual.two_months)
    rest_draft = await committed(engine, lambda s: accrual.draft(s, 2000))
    month_draft = await committed(engine, accrual.draft)

    answer = await race.run(lambda s: accrual.dissolve(s, [a, b], rest_draft), lambda s: accrual.commit_month(s, a, month_draft))
    assert answer == NOT_PENDING

    async with AsyncSession(engine) as probe:
      assert [await month_state(probe, m) for m in (a, b)] == [posted_by(rest_draft)] * 2
      assert await entry_state(probe, month_draft) == UNNUMBERED
      assert await accrual.posted_entries(probe) == [rest_draft]
      assert await accrual.last_number(probe) == 1
      assert await accrual.storno_count(probe) == 0


class TestTheDraftIsLockedFromTheCheckToTheCommit:
  # The header lock is not shown separately: commit_journal_entry takes the same lock later in the transaction, so a
  # new line (its foreign key locks the header) waits either way. Without the lines lock a line edit was refused as
  # well, but at once and as busy: cash_history_journal_line_lock (20260922102109) asks for the company lock the
  # posting holds with NOWAIT, so the editor got PT409. With it the edit waits on the line for the posting, then meets
  # the posted verifikat's refusal; the wait is what wait_blocked tells apart.
  @pytest.mark.parametrize("fn", FUNCTIONS)
  async def test_an_edit_of_a_line_waits_for_the_posting_then_meets_a_posted_verifikat(self, engine: AsyncEngine, race: Race, fn: str) -> None:
    accrual = await committed(engine, seed_schedule)
    month_id = await committed(engine, accrual.month)
    entry_id = await committed(engine, accrual.draft)

    edit = text("UPDATE journal_entry_lines SET debit_amount = debit_amount + 1 WHERE journal_entry_id = :id AND debit_amount > 0")
    with pytest.raises(DBAPIError, match="Cannot UPDATE lines of a posted journal entry"):
      await race.run(lambda s: accrual.post_with(fn, s, month_id, entry_id), lambda s: s.execute(edit, {"id": entry_id}))

    # Posted with the amount its month records.
    async with AsyncSession(engine) as probe:
      assert await scalar(probe, "SELECT sum(debit_amount) FROM journal_entry_lines WHERE journal_entry_id = :id", id=entry_id) == 1000
      assert await month_state(probe, month_id) == posted_by(entry_id)
