"""Port of src/app/api/reports/ledger-account-days/build/cron/__tests__/route.test.ts: the body of the reports.ledger_account_days_build
actor, its RPC ports faked as the TS faked them; then the ports themselves over a posted ledger. No counterpart: the cron secret (an
actor has no HTTP route) and the run before the tag sets' migration is applied (Fortknox migrates before its code runs)."""

from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from api.common.cron_context import CronContext
from api.reports import jobs, ledger_account_days, ledger_tagset_days
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

C1, C2, C3 = (UUID(int=n) for n in (1, 2, 3))
NOTHING = {"built": 0, "compacted": 0, "skipped": 0, "deferred": 0, "tagsets_built": 0, "tagsets_compacted": 0}


class _DriverError(Exception):
  def __init__(self, sqlstate: str, message: str) -> None:
    super().__init__(message)
    self.sqlstate, self.message = sqlstate, message


LOCK_TIMEOUT = _DriverError("55P03", "canceling statement due to lock timeout")
STATEMENT_TIMEOUT = _DriverError("57014", "canceling statement due to statement timeout")


class RunLog:
  def __init__(self) -> None:
    self.lines: list[tuple[str, str, dict[str, Any]]] = []

  def __getattr__(self, level: str) -> Callable[..., None]:
    return lambda event, **fields: self.lines.append((level, event, fields))

  def of(self, level: str) -> list[tuple[str, dict[str, Any]]]:
    return [(event, fields) for at, event, fields in self.lines if at == level]


class Database:
  """The RPCs: each listing answers its batches in turn, then nothing; work answers what `refused` says."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> None:
    self.now = datetime(2026, 10, 23, 10, tzinfo=UTC)  # Midday in Stockholm unless a test says otherwise.
    self.batches: dict[str, list[list[Any]]] = {}
    self.refused: dict[tuple[str, UUID], _DriverError] = {}
    self.calls: list[tuple[str, Any]] = []
    self.takes = timedelta(0)

    class SessionContext:
      async def __aenter__(self) -> AsyncSession:
        return session

      async def __aexit__(self, *_args: Any) -> None:
        return None

    monkeypatch.setattr(jobs, "AsyncSessionMaker", SessionContext)
    monkeypatch.setattr(jobs, "_now", lambda: self.now)
    for module, table in ((ledger_account_days, "ledger_account_days"), (ledger_tagset_days, "ledger_tagset_days")):
      for name in (f"{table}_pending", f"{table}_unfolded"):
        monkeypatch.setattr(module, name, self._listing(name))
      for name in (f"build_{table}", f"compact_{table}"):
        monkeypatch.setattr(module, name, self._work(name))

  def _listing(self, name: str) -> Callable[..., Awaitable[list[Any]]]:
    async def listing(_session: AsyncSession, limit: int) -> list[Any]:
      self.calls.append((name, limit))
      batches = self.batches.get(name)
      return batches.pop(0) if batches else []

    return listing

  def _work(self, name: str) -> Callable[..., Awaitable[int]]:
    async def work(_session: AsyncSession, company_id: UUID) -> int:
      self.calls.append((name, company_id))
      self.now += self.takes
      if refusal := self.refused.get((name, company_id)):
        raise DBAPIError("SELECT 1", {}, refusal)
      return 12

    return work

  def asked(self, *names: str) -> list[tuple[str, Any]]:
    return [call for call in self.calls if call[0] in names]


@pytest.fixture
def database(monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> Database:
  return Database(monkeypatch, session)


@pytest.fixture
def log() -> RunLog:
  return RunLog()


@pytest.fixture
def run(log: RunLog) -> Callable[[], Awaitable[dict[str, Any]]]:
  async def once() -> dict[str, Any]:
    return await jobs.run_ledger_account_days_build.__wrapped__(CronContext(request_id="cron_test", log=log))  # type: ignore[attr-defined, arg-type, no-any-return]

  return once


type Run = Callable[[], Awaitable[dict[str, Any]]]


class TestRun:
  async def test_builds_every_pending_company_one_call_each_until_none_is_left(self, database: Database, run: Run) -> None:
    database.batches = {"ledger_account_days_pending": [[(C1, 100), (C2, 100)], [(C3, 100)]]}
    assert await run() == {**NOTHING, "built": 3}
    assert database.asked("build_ledger_account_days") == [("build_ledger_account_days", c) for c in (C1, C2, C3)]

  async def test_skips_a_company_whose_lock_wait_timed_out_and_does_not_retry_it_in_the_run(self, database: Database, run: Run, log: RunLog) -> None:
    # The failed company is still pending, so the next read returns it again.
    database.batches = {"ledger_account_days_pending": [[(C1, 100), (C2, 100)], [(C2, 100)]]}
    database.refused = {("build_ledger_account_days", C2): LOCK_TIMEOUT}
    assert await run() == {**NOTHING, "built": 1, "skipped": 1}
    assert len(database.asked("build_ledger_account_days")) == 2
    assert database.asked("ledger_account_days_pending") == [("ledger_account_days_pending", 200), ("ledger_account_days_pending", 201)]
    # The next run fixes a lock wait by itself: a warning, not an error.
    assert log.of("warning") == [("ledger_account_days build skipped", {"companyId": str(C2), "code": "55P03"})]
    assert log.of("error") == []

  async def test_logs_a_build_that_fails_for_any_other_reason_as_an_error(self, database: Database, run: Run, log: RunLog) -> None:
    database.batches = {"ledger_account_days_pending": [[(C1, 100), (C2, 100)], [(C2, 100)]]}
    database.refused = {("build_ledger_account_days", C2): STATEMENT_TIMEOUT}
    assert await run() == {**NOTHING, "built": 1, "skipped": 1}
    failure = {"companyId": str(C2), "code": "57014", "reason": "canceling statement due to statement timeout"}
    assert log.of("error") == [("ledger_account_days build failed", failure)]
    assert log.of("warning") == []

  async def test_leaves_a_large_company_for_the_night(self, database: Database, run: Run) -> None:
    database.batches = {"ledger_account_days_pending": [[(C1, 100), (C2, 60_000), (C3, 150_000)]]}
    assert await run() == {**NOTHING, "built": 1, "deferred": 2}
    assert database.asked("build_ledger_account_days") == [("build_ledger_account_days", C1)]

  async def test_builds_a_large_company_between_midnight_and_05_00_stockholm_time(self, database: Database, run: Run) -> None:
    # 02:30 in Stockholm (CEST).
    database.now = datetime(2026, 10, 23, 0, 30, tzinfo=UTC)
    database.batches = {"ledger_account_days_pending": [[(C1, 60_000)]]}
    assert await run() == {**NOTHING, "built": 1}

  async def test_folds_the_slot_rows_of_every_company_that_has_them(self, database: Database, run: Run) -> None:
    database.batches = {"ledger_account_days_unfolded": [[C1, C2]]}
    assert await run() == {**NOTHING, "compacted": 2}
    assert database.asked("compact_ledger_account_days") == [("compact_ledger_account_days", c) for c in (C1, C2)]

  async def test_does_nothing_when_every_company_is_built_and_folded(self, database: Database, run: Run) -> None:
    assert await run() == NOTHING
    # Four listings: pending and unfolded, for the summaries and the tag sets.
    assert len(database.calls) == 4

  async def test_builds_the_tag_sets_of_every_listed_company_once_then_folds_their_slots(self, database: Database, run: Run) -> None:
    database.batches = {"ledger_tagset_days_pending": [[C1, C2], [C3]], "ledger_tagset_days_unfolded": [[C2]]}
    assert await run() == {**NOTHING, "tagsets_built": 3, "tagsets_compacted": 1}
    assert database.asked("build_ledger_tagset_days", "compact_ledger_tagset_days") == [
      *(("build_ledger_tagset_days", c) for c in (C1, C2, C3)),
      ("compact_ledger_tagset_days", C2),
    ]

  async def test_skips_a_tag_set_build_that_fails_without_failing_the_run(self, database: Database, run: Run) -> None:
    database.batches = {"ledger_tagset_days_pending": [[C1, C2], [C2]]}
    database.refused = {("build_ledger_tagset_days", C2): LOCK_TIMEOUT}
    assert await run() == {**NOTHING, "tagsets_built": 1, "skipped": 1}

  async def test_logs_a_tag_set_step_like_the_other_steps(self, database: Database, run: Run, log: RunLog) -> None:
    database.batches = {"ledger_tagset_days_pending": [[C2], [C2]], "ledger_tagset_days_unfolded": [[C3], [C3]]}
    database.refused = {("build_ledger_tagset_days", C2): STATEMENT_TIMEOUT, ("compact_ledger_tagset_days", C3): LOCK_TIMEOUT}
    await run()
    failure = {"companyId": str(C2), "code": "57014", "reason": "canceling statement due to statement timeout"}
    assert log.of("error") == [("ledger_tagset_days build failed", failure)]
    assert log.of("warning") == [("ledger_tagset_days compaction skipped", {"companyId": str(C3), "code": "55P03"})]

  async def test_starts_no_build_after_25_s(self, database: Database, run: Run) -> None:
    database.batches = {"ledger_account_days_pending": [[(C1, 100), (C2, 100), (C3, 100)]]}
    # The third would start at 26 s.
    database.takes = timedelta(seconds=13)
    assert (await run())["built"] == 2
    # Nothing else is started either: no fold, no tag set listing.
    assert [name for name, _ in database.calls] == ["ledger_account_days_pending", "build_ledger_account_days", "build_ledger_account_days"]


async def ledger(session: AsyncSession) -> Seeded:
  s = await seed_company(session)
  for number, tags in enumerate(({"1": "KS01"}, {"1": "KS01", "6": "P1"}, {}), start=1):
    lines = (Line("5010", debit_amount="100.50", dimensions=tags), Line("1930", credit_amount="100.50"))
    await insert_posted_journal_entry(session, s, voucher_number=number, entry_date=date(2026, 3, 9), lines=lines)
  return s


async def drift(session: AsyncSession, company_id: UUID) -> int:
  accounts = await scalar(session, "SELECT count(*) FROM public.ledger_account_days_drift(:c)", c=company_id)
  return int(accounts + await scalar(session, "SELECT count(*) FROM public.ledger_tagset_days_drift(:c)", c=company_id))


async def in_slots(session: AsyncSession, company_id: UUID) -> int:
  tables = ("ledger_account_days", "ledger_dimension_days", "ledger_tagset_days")
  return sum([await scalar(session, f"SELECT count(*) FROM {table} WHERE company_id = :c AND slot <> 0", c=company_id) for table in tables])


async def unlist(session: AsyncSession, company_id: UUID) -> None:
  """A company from before the summaries: nothing summed, not marked as built."""
  for table in ("days", "entries"):
    for of in ("account", "dimension"):
      await session.execute(text(f"DELETE FROM ledger_{of}_{table} WHERE company_id = :c"), {"c": company_id})
  for table in ("ledger_tagset_days", "ledger_account_days_companies", "ledger_tagset_days_companies"):
    await session.execute(text(f"DELETE FROM {table} WHERE company_id = :c"), {"c": company_id})


class TestSummaries:
  async def test_a_build_restores_the_journals_sums_and_lists_the_company(self, session: AsyncSession) -> None:
    s = await ledger(session)
    await unlist(session, s.company_id)
    assert (s.company_id, 3) in await ledger_account_days.ledger_account_days_pending(session, 100_000)
    assert s.company_id not in await ledger_tagset_days.ledger_tagset_days_pending(session, 100_000)
    # Two account days: 5010 and 1930 on 9 March; two tag sets on 5010.
    assert await ledger_account_days.build_ledger_account_days(session, s.company_id) == 2
    assert s.company_id in await ledger_tagset_days.ledger_tagset_days_pending(session, 100_000)
    assert await ledger_tagset_days.build_ledger_tagset_days(session, s.company_id) == 2
    assert await drift(session, s.company_id) == 0
    assert (await scalar(session, "SELECT count(*) FROM ledger_account_entries WHERE company_id = :c", c=s.company_id)) == 6
    assert (await scalar(session, "SELECT count(*) FROM ledger_dimension_entries WHERE company_id = :c", c=s.company_id)) == 3
    assert s.company_id not in [c for c, _ in await ledger_account_days.ledger_account_days_pending(session, 100_000)]
    assert s.company_id not in await ledger_tagset_days.ledger_tagset_days_pending(session, 100_000)

  async def test_the_tag_sets_are_built_from_every_verifikat_before_the_summaries_are(self, session: AsyncSession) -> None:
    s = await ledger(session)
    await unlist(session, s.company_id)
    assert await ledger_tagset_days.build_ledger_tagset_days(session, s.company_id) == 2
    assert await scalar(session, "SELECT count(*) FROM public.ledger_tagset_days_drift(:c)", c=s.company_id) == 0

  async def test_a_compaction_folds_the_writers_slots_and_drops_the_keys_with_no_line_left(self, session: AsyncSession) -> None:
    s = await ledger(session)
    assert await in_slots(session, s.company_id) > 0
    assert s.company_id in await ledger_account_days.ledger_account_days_unfolded(session, 100_000)
    assert s.company_id in await ledger_tagset_days.ledger_tagset_days_unfolded(session, 100_000)
    empty = """
      INSERT INTO ledger_account_days (company_id, fiscal_period_id, account_number, entry_date, debit, credit, net_debit, net_credit, line_count, slot)
      VALUES (:c, :p, '4010', '2026-03-09', 0, 0, 0, 0, 0, 7)
    """
    await session.execute(text(empty), {"c": s.company_id, "p": s.fiscal_period_id})
    assert await ledger_account_days.compact_ledger_account_days(session, s.company_id) == 3
    assert await ledger_tagset_days.compact_ledger_tagset_days(session, s.company_id) == 2
    assert await in_slots(session, s.company_id) == 0
    assert await drift(session, s.company_id) == 0
    assert await scalar(session, "SELECT count(*) FROM ledger_account_days WHERE company_id = :c", c=s.company_id) == 2
    # A later posting folds into the row that is there.
    lines = (Line("5010", credit_amount=1, dimensions={"1": "KS01"}), Line("1930", debit_amount=1))
    await insert_posted_journal_entry(session, s, voucher_number=9, entry_date=date(2026, 3, 9), lines=lines)
    await ledger_account_days.compact_ledger_account_days(session, s.company_id)
    await ledger_tagset_days.compact_ledger_tagset_days(session, s.company_id)
    assert (await in_slots(session, s.company_id), await drift(session, s.company_id)) == (0, 0)
    assert await scalar(session, "SELECT count(*) FROM ledger_account_days WHERE company_id = :c", c=s.company_id) == 2

  async def test_the_smallest_company_is_listed_first_and_no_more_than_asked_for(self, session: AsyncSession) -> None:
    large, small = await ledger(session), await seed_company(session)
    for s in (large, small):
      await unlist(session, s.company_id)
    listed = [c for c, _ in await ledger_account_days.ledger_account_days_pending(session, 100_000)]
    assert listed.index(small.company_id) < listed.index(large.company_id)
    assert len(await ledger_account_days.ledger_account_days_pending(session, 1)) == 1
    assert await ledger_account_days.ledger_account_days_pending(session, -1) == []

  async def test_the_transactions_own_settings_are_back_after_a_build(self, session: AsyncSession) -> None:
    before = [await scalar(session, f"SELECT current_setting('{name}')") for name in ("lock_timeout", "work_mem")]
    s = await seed_company(session)
    await ledger_account_days.build_ledger_account_days(session, s.company_id)
    await ledger_tagset_days.compact_ledger_tagset_days(session, s.company_id)
    assert [await scalar(session, f"SELECT current_setting('{name}')") for name in ("lock_timeout", "work_mem")] == before
