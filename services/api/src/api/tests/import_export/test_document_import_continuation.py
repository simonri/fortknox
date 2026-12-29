"""Port of src/extensions/general/arcim-migration/lib/__tests__/document-import-continuation.test.ts (26 cases): the
server carries on an underlag run its tab left silent.

The TS put one row behind an in-memory compare-and-set. Here the row is real, on a scratch database of this module: the
claim rests on updated_at, which the table's trigger stamps with the transaction's now(), so every write has to commit.
Only the sweep itself is faked, and it reads the stored summary from a connection of its own, as another worker would."""

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.common.execution_budget import ExecutionBudgetExceeded
from api.common.js_json import js_stringify
from api.common.logger import create_test_logger
from api.integrations.context_factory import ExtensionSettings
from api.migration_providers import document_import_continuation as continuation
from api.migration_providers.document_import_continuation import DOCUMENT_IMPORT_LEASE_MS, run_document_import_continuation
from api.migration_providers.document_import_run import DOCUMENT_IMPORT_RUN_KEY, DOCUMENT_IMPORT_SERVER_MAX_FAILURES, document_import_server_may_claim
from api.migration_providers.import_documents import ProviderConnectionRefusedError
from api.migration_providers.provider_errors import ProviderCallError
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user
from api.tests.fixtures.scratch import scratch_database
from api.tests.import_export.arcim import insert_consent, insert_sie_import
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

pytestmark = pytest.mark.asyncio

MINUTE = 60_000


def iso(ms: float) -> str:
  return at(ms).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def at(ms: float) -> datetime:
  return datetime.fromtimestamp(ms / 1000, UTC)


def stopped_run(now: int, **overrides: Any) -> dict[str, Any]:
  """A reported run: 2 740 of 17 219, its tab silent for a day."""
  return {
    "provider": "fortnox",
    "startedAt": iso(now - 25 * 60 * MINUTE),
    "updatedAt": iso(now - 24 * 60 * MINUTE),
    "complete": False,
    "total": 17219,
    "scanned": 2740,
    "linked": 762,
    "skipped": 2,
    "unmatched": 1976,
    "failed": 0,
    "locked": 0,
    "lockedPeriods": [],
    "unmatchedSamples": [],
    "unreachableSources": [],
    "nextCursor": "file-2740",
    "needsReconnect": False,
    **overrides,
  }


def slice_of(**overrides: Any) -> dict[str, Any]:
  return {
    "provider": "fortnox",
    "scanned": 5000,
    "linked": 1200,
    "skipped": 0,
    "unmatched": 3800,
    "failed": 0,
    "locked": 0,
    "lockedPeriods": [],
    "dryRun": False,
    "unmatchedSamples": [],
    "total": 17219,
    "partial": True,
    "nextCursor": "file-7740",
    "unreachableSources": [],
    **overrides,
  }


LAST_SLICE = slice_of(partial=False, nextCursor=None)


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "document_continuation") as url:
    yield url


@pytest_asyncio.fixture
async def engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  eng = create_async_engine(scratch_url)
  # The worker lists every company's runs: each test starts with none.
  async with eng.begin() as conn:
    await conn.execute(text("DELETE FROM extension_data"))
  yield eng
  await eng.dispose()


class Kept:
  """One company's kept run, and the worker over it."""

  def __init__(self, engine: AsyncEngine, now: int) -> None:
    self.engine = engine
    self.clock = now
    self.company, self.user = UUID(int=0), UUID(int=0)
    self.consents: list[str] = []
    self.calls: list[dict[str, Any]] = []
    self.held: list[Any] = []
    """The stored summary as each slice began."""

  @asynccontextmanager
  async def elsewhere(self) -> AsyncIterator[AsyncSession]:
    async with async_sessionmaker(self.engine, expire_on_commit=False)() as session, session.begin():
      yield session

  async def seed(
    self,
    run: dict[str, Any],
    *,
    role: str | None = "owner",
    consents_made: tuple[int, ...] = (26 * 60,),
    recorded_consent: int | None = None,
    ledger_landed: int | None = 25 * 60 + 30,
    archived: bool = False,
    touched: datetime | None = None,
  ) -> None:
    """`consents_made` and `ledger_landed` are minutes ago; `recorded_consent` is the index of the connection the run read."""
    async with self.elsewhere() as session:
      owner = await insert_user(session)
      self.user = await insert_user(session)
      self.company = await insert_company(session, owner)
      await insert_company_member(session, self.company, owner, "owner")
      if role:
        await insert_company_member(session, self.company, self.user, role)
      self.consents = [await insert_consent(session, self.company, created_at=at(self.clock - ago * MINUTE)) for ago in consents_made]
      if ledger_landed is not None:
        landed = at(self.clock - ledger_landed * MINUTE)
        await insert_sie_import(session, self.company, owner, imported_at=landed, created_at=landed)
      if archived:
        await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": self.company})
      if recorded_consent is not None:
        run = {**run, "consentId": self.consents[recorded_consent]}
      await session.execute(
        text(
          """INSERT INTO extension_data (user_id, company_id, extension_id, key, value, updated_at)
          VALUES (:u, :c, 'arcim-migration', :k, CAST(:v AS jsonb), COALESCE(:at, now()))"""
        ),
        {"u": self.user, "c": self.company, "k": DOCUMENT_IMPORT_RUN_KEY, "v": js_stringify(run), "at": touched},
      )

  async def stored(self) -> dict[str, Any]:
    async with self.elsewhere() as session:
      value: dict[str, Any] = await ExtensionSettings(session, str(self.user), str(self.company), "arcim-migration").get(DOCUMENT_IMPORT_RUN_KEY)
      return value

  async def version(self) -> str:
    async with self.elsewhere() as session:
      found = await session.execute(text("SELECT updated_at::text FROM extension_data WHERE company_id = :c"), {"c": self.company})
      return str(found.scalar_one())

  async def write_elsewhere(self, **value: Any) -> None:
    """The tab, or another worker, writes the row between the worker's read and its write: an upsert, without the lease."""
    kept = {k: v for k, v in (await self.stored()).items() if k != "lease"}
    async with self.elsewhere() as session:
      await ExtensionSettings(session, str(self.user), str(self.company), "arcim-migration").set(DOCUMENT_IMPORT_RUN_KEY, {**kept, **value})

  async def run(self, *answers: Any, deadline_in: float = 11.5 * MINUTE) -> dict[str, int]:
    """The worker with its slices answering in turn, the last one for good: a slice, an error, or a function of the call."""

    async def import_documents(session: AsyncSession, **options: Any) -> dict[str, Any]:
      # No transaction is held while a provider is asked.
      assert not session.in_transaction()
      self.calls.append(options)
      self.held.append(await self.stored())
      answer = answers[min(len(self.calls), len(answers)) - 1]
      if isinstance(answer, BaseException):
        raise answer
      if callable(answer):
        answer = await answer(options)
      return dict(answer)

    async with async_sessionmaker(self.engine, expire_on_commit=False)() as session:
      return await run_document_import_continuation(
        session,
        deadline=self.clock + deadline_in,
        hard_deadline=time.time() * 1000 + 13 * MINUTE,
        now=lambda: self.clock,
        import_documents=import_documents,
        worker_id="worker-1",
      )

  async def may_claim(self, after: float) -> bool:
    return document_import_server_may_claim(await self.stored(), self.clock + after)


@pytest.fixture
def kept(engine: AsyncEngine) -> Kept:
  return Kept(engine, int(time.time() * 1000))


def has(value: dict[str, Any], **fields: Any) -> bool:
  return {key: value.get(key) for key in fields} == fields


async def test_carries_a_silent_run_on_from_its_cursor_as_the_member_who_drove_it_to_the_end(kept: Kept) -> None:
  await kept.seed(stopped_run(kept.clock))
  outcome = await kept.run(slice_of(), slice_of(scanned=9479, linked=2400, unmatched=7079, partial=False, nextCursor=None))

  asked = {"company_id": str(kept.company), "user_id": str(kept.user), "consent_id": kept.consents[0]}
  deadline = kept.clock + 11.5 * MINUTE
  assert has(kept.calls[0], **asked, cursor="file-2740", sweep_deadline=deadline, time_budget_ms=11.5 * MINUTE)
  assert has(kept.calls[1], **asked, cursor="file-7740")
  # Claimed under a lease first, then every slice folded under it.
  lease = {"owner": "worker-1", "until": iso(kept.clock + DOCUMENT_IMPORT_LEASE_MS)}
  assert has(kept.held[0], scanned=2740, lease=lease)
  assert has(kept.held[1], scanned=7740, driver="server", lease=lease)
  stored = await kept.stored()
  assert has(stored, complete=True, scanned=17219, linked=4362, unmatched=12855, nextCursor=None, driver="server", consentId=kept.consents[0])
  assert stored["startedAt"] == stopped_run(kept.clock)["startedAt"]
  assert "lease" not in stored
  assert has(outcome, eligible=1, claimed=1, slices=2, completed=1)


async def test_leaves_a_run_alone_while_its_tab_still_drives_it(kept: Kept) -> None:
  await kept.seed(stopped_run(kept.clock, updatedAt=iso(kept.clock - 2 * MINUTE)))
  before = await kept.version()
  outcome = await kept.run(slice_of())
  assert (kept.calls, await kept.version(), outcome["eligible"]) == ([], before, 0)


async def test_keeps_driving_a_run_it_drove_itself_without_waiting_for_a_stall(kept: Kept) -> None:
  await kept.seed(stopped_run(kept.clock, driver="server", updatedAt=iso(kept.clock - MINUTE)))
  await kept.run(LAST_SLICE)
  assert len(kept.calls) == 1
  assert (await kept.stored())["complete"] is True


async def test_lets_another_worker_have_a_run_it_claimed_first(kept: Kept, monkeypatch: pytest.MonkeyPatch) -> None:
  await kept.seed(stopped_run(kept.clock))
  listing = continuation._Worker.candidates

  async def claimed_after_the_listing(worker: Any) -> list[dict[str, Any]]:
    rows = await listing(worker)
    await kept.write_elsewhere(lease={"owner": "worker-2", "until": iso(kept.clock + DOCUMENT_IMPORT_LEASE_MS)})
    return rows

  monkeypatch.setattr(continuation._Worker, "candidates", claimed_after_the_listing)
  outcome = await kept.run(slice_of())
  assert kept.calls == []
  assert has(await kept.stored(), scanned=2740, lease={"owner": "worker-2", "until": iso(kept.clock + DOCUMENT_IMPORT_LEASE_MS)})
  assert has(outcome, eligible=1, claimed=0)


async def test_two_workers_at_once_claim_a_run_only_once(kept: Kept) -> None:
  """Not in the TS, whose database answered one call at a time."""
  await kept.seed(stopped_run(kept.clock))
  outcomes = await asyncio.gather(kept.run(LAST_SLICE), kept.run(LAST_SLICE))
  assert sorted(outcome["claimed"] for outcome in outcomes) == [0, 1]
  assert len(kept.calls) == 1


async def test_stops_and_leaves_the_run_to_the_tab_when_the_tab_writes_in_between(kept: Kept) -> None:
  await kept.seed(stopped_run(kept.clock))

  async def the_laptop_woke(_options: Any) -> dict[str, Any]:
    await kept.write_elsewhere(driver="browser", scanned=2900, nextCursor="file-2900")
    return slice_of()

  outcome = await kept.run(the_laptop_woke)
  assert len(kept.calls) == 1
  assert has(await kept.stored(), driver="browser", scanned=2900, nextCursor="file-2900")
  assert has(outcome, claimed=1, slices=1, completed=0)


async def test_lets_go_when_time_runs_out_so_the_next_run_takes_the_run_on_at_once(kept: Kept) -> None:
  await kept.seed(stopped_run(kept.clock))

  async def slow(_options: Any) -> dict[str, Any]:
    kept.clock += 9 * MINUTE
    return slice_of()

  outcome = await kept.run(slow)
  assert len(kept.calls) == 1
  stored = await kept.stored()
  assert has(stored, scanned=7740, nextCursor="file-7740", driver="server", complete=False)
  assert "lease" not in stored
  assert has(outcome, claimed=1, slices=1, completed=0, failed=0)
  assert await kept.may_claim(MINUTE)


async def test_starts_nothing_with_less_than_four_minutes_of_sweep_left(kept: Kept) -> None:
  await kept.seed(stopped_run(kept.clock))
  before = await kept.version()
  await kept.run(slice_of(), deadline_in=3 * MINUTE)
  assert (kept.calls, await kept.version()) == ([], before)


async def test_marks_a_run_the_provider_refused_as_waiting_for_a_reconnect_and_lets_go(kept: Kept) -> None:
  await kept.seed(stopped_run(kept.clock))
  outcome = await kept.run(ProviderConnectionRefusedError("fortnox", "PROVIDER_AUTH_EXPIRED", 401))
  stored = await kept.stored()
  assert has(stored, needsReconnect=True, nextCursor="file-2740", scanned=2740)
  assert "lease" not in stored
  assert outcome["reconnect"] == 1
  assert not await kept.may_claim(60 * MINUTE)


async def test_counts_a_failed_attempt_and_waits_before_the_next(kept: Kept) -> None:
  await kept.seed(stopped_run(kept.clock))
  outcome = await kept.run(RuntimeError("Fortnox 503"))
  stored = await kept.stored()
  assert has(stored, serverFailures=1, serverRetryAt=iso(kept.clock + 5 * MINUTE), scanned=2740)
  assert "lease" not in stored
  assert outcome["failed"] == 1
  assert not await kept.may_claim(4 * MINUTE)
  assert await kept.may_claim(6 * MINUTE)


async def test_five_failed_attempts_in_a_row_stop_the_tries(kept: Kept) -> None:
  await kept.seed(stopped_run(kept.clock, serverFailures=DOCUMENT_IMPORT_SERVER_MAX_FAILURES - 1))
  await kept.run(RuntimeError("Fortnox 503"))
  assert has(await kept.stored(), serverFailures=DOCUMENT_IMPORT_SERVER_MAX_FAILURES, serverRetryAt=iso(kept.clock + 40 * MINUTE))
  assert not await kept.may_claim(24 * 60 * MINUTE)


async def test_a_slice_that_stops_short_without_moving_is_a_failure_not_a_loop(kept: Kept) -> None:
  await kept.seed(stopped_run(kept.clock))
  await kept.run(slice_of(nextCursor="file-2740"), RuntimeError("a second slice"))
  assert len(kept.calls) == 1
  assert has(await kept.stored(), serverFailures=1, scanned=2740)


async def test_defers_a_slice_cut_at_the_hard_stop_once_an_earlier_slice_was_stored(kept: Kept) -> None:
  await kept.seed(stopped_run(kept.clock))
  outcome = await kept.run(slice_of(), ExecutionBudgetExceeded("underlag-continuation"))
  stored = await kept.stored()
  assert has(stored, scanned=7740, nextCursor="file-7740")
  assert not {"lease", "serverFailures"} & stored.keys()
  assert has(outcome, claimed=1, slices=1, failed=0)


async def test_counts_an_attempt_cut_at_the_hard_stop_with_nothing_stored(kept: Kept) -> None:
  """A slice that never ends is not retried for fourteen days."""
  await kept.seed(stopped_run(kept.clock, serverFailures=3))
  outcome = await kept.run(ExecutionBudgetExceeded("underlag-continuation"))
  stored = await kept.stored()
  assert has(stored, serverFailures=4, scanned=2740, nextCursor="file-2740")
  assert "lease" not in stored
  assert has(outcome, claimed=1, failed=1)


class TestAnAttemptEndedMidSlice:
  """What a killed worker leaves: its lease, lapsed, and nothing else. The cursor is only written when a slice ends."""

  def abandoned(self, now: int, **overrides: Any) -> dict[str, Any]:
    return stopped_run(now, driver="server", lease={"owner": "worker-0", "until": iso(now - MINUTE)}, **overrides)

  async def test_a_worker_ended_from_outside_keeps_its_lease(self, kept: Kept) -> None:
    """The Dramatiq time limit and a cancelled task, which the platform's kill was in Accounted."""
    await kept.seed(stopped_run(kept.clock))
    with pytest.raises(asyncio.CancelledError):
      await kept.run(asyncio.CancelledError())
    stored = await kept.stored()
    assert stored["lease"]["owner"] == "worker-1"
    assert "serverFailures" not in stored

  async def test_is_counted_by_the_next_claim_and_a_stored_slice_starts_the_count_over(self, kept: Kept) -> None:
    await kept.seed(self.abandoned(kept.clock, serverFailures=1))
    outcome = await kept.run(slice_of(), LAST_SLICE)
    # The claim carries the count; the first fold drops it.
    assert has(kept.held[0], serverFailures=2, lease={"owner": "worker-1", "until": iso(kept.clock + DOCUMENT_IMPORT_LEASE_MS)})
    assert "serverFailures" not in kept.held[1]
    assert has(outcome, claimed=1, interrupted=1, completed=1)

  async def test_keeps_the_count_when_this_attempt_stores_nothing_either(self, kept: Kept) -> None:
    await kept.seed(self.abandoned(kept.clock))
    await kept.run(RuntimeError("Fortnox 503"))
    # One for the attempt that was ended, one for this one.
    assert (await kept.stored())["serverFailures"] == 2

  async def test_stops_the_run_at_the_fifth_in_a_row_says_so_once_and_starts_no_slice(self, kept: Kept, monkeypatch: pytest.MonkeyPatch) -> None:
    lines: list[Any] = []
    monkeypatch.setattr(continuation, "log", create_test_logger("test", lines))
    await kept.seed(self.abandoned(kept.clock, serverFailures=DOCUMENT_IMPORT_SERVER_MAX_FAILURES - 1))
    outcome = await kept.run(slice_of())
    assert kept.calls == []
    stored = await kept.stored()
    assert has(stored, serverFailures=DOCUMENT_IMPORT_SERVER_MAX_FAILURES, scanned=2740, nextCursor="file-2740")
    assert "lease" not in stored
    assert has(outcome, claimed=0, interrupted=1, released=1)
    # Stopped for the server, and the tab's again.
    assert not await kept.may_claim(24 * 60 * MINUTE)
    [error] = [line for line in lines if line["level"] == "error"]
    assert error["msg"] == "underlag run stopped on the server: its attempts kept being ended mid-slice"
    assert has(error, companyId=str(kept.company), failures=DOCUMENT_IMPORT_SERVER_MAX_FAILURES, cursor="file-2740")


async def test_reads_the_connection_the_run_recorded_when_the_company_has_several(kept: Kept) -> None:
  await kept.seed(stopped_run(kept.clock), consents_made=(30 * 60, 30 * 60), recorded_consent=1)
  await kept.run(LAST_SLICE)
  assert [call["consent_id"] for call in kept.calls] == [kept.consents[1]]


@pytest.mark.parametrize(
  "setup",
  [
    pytest.param({"role": "viewer"}, id="the member who drove it can no longer write"),
    pytest.param({"role": None}, id="the member who drove it left the company"),
    pytest.param({"archived": True}, id="the company is archived"),
    pytest.param({"consents_made": (30 * 60, 30 * 60)}, id="several connections could be meant"),
    pytest.param({"consents_made": (60,)}, id="the connection was made after the run started"),
    pytest.param({"ledger_landed": 60}, id="a ledger import landed after the run started"),
  ],
)
async def test_lets_go_of_a_run_for_good_without_touching_the_provider(kept: Kept, setup: dict[str, Any]) -> None:
  await kept.seed(stopped_run(kept.clock), **setup)
  outcome = await kept.run(slice_of())
  assert kept.calls == []
  assert has(await kept.stored(), serverFailures=DOCUMENT_IMPORT_SERVER_MAX_FAILURES, scanned=2740)
  assert has(outcome, eligible=1, claimed=0, released=1)
  assert not await kept.may_claim(MINUTE)


def after_a_minute(kept: Kept, change: Callable[[], Awaitable[None]]) -> Callable[[Any], Awaitable[dict[str, Any]]]:
  async def slice_(options: Any) -> dict[str, Any]:
    assert await options["should_continue"]() is True
    kept.clock += 61_000
    await change()
    assert await options["should_continue"]() is False
    return slice_of()

  return slice_


async def test_rechecks_the_run_during_a_long_slice_and_lets_go_when_another_writer_took_it(kept: Kept) -> None:
  await kept.seed(stopped_run(kept.clock))
  outcome = await kept.run(after_a_minute(kept, lambda: kept.write_elsewhere(nextCursor="file-2900")))
  assert outcome["slices"] == 0
  stored = await kept.stored()
  assert stored["nextCursor"] == "file-2900"
  assert "lease" not in stored


async def test_rechecks_the_member_during_a_long_slice(kept: Kept) -> None:
  """The other half of the same check, which the TS left untested: the driver lost their write access."""
  await kept.seed(stopped_run(kept.clock))

  async def demoted() -> None:
    async with kept.elsewhere() as session:
      await session.execute(text("UPDATE company_members SET role = 'viewer' WHERE user_id = :u"), {"u": kept.user})

  outcome = await kept.run(after_a_minute(kept, demoted))
  assert outcome["slices"] == 0
  stored = await kept.stored()
  assert (stored["scanned"], "lease" in stored) == (2740, False)


async def test_lets_go_of_a_missing_fortnox_license_instead_of_retrying_it_as_transient(kept: Kept) -> None:
  await kept.seed(stopped_run(kept.clock))
  outcome = await kept.run(ProviderCallError("PROVIDER_LICENSE_MISSING", "fortnox", "license missing"))
  stored = await kept.stored()
  assert has(stored, serverFailures=DOCUMENT_IMPORT_SERVER_MAX_FAILURES, scanned=2740)
  assert "lease" not in stored
  assert has(outcome, released=1, failed=0, reconnect=0)
  assert not await kept.may_claim(MINUTE)


async def test_lists_only_unfinished_runs_touched_in_the_last_two_weeks_oldest_first(kept: Kept) -> None:
  now, day = kept.clock, 24 * 60 * MINUTE
  listed = []
  for touched, run in (
    (2 * MINUTE, {}),
    (13 * day, {"serverFailures": 4}),
    (15 * day, {}),
    # Runs waiting on a reconnect or given up on never take a place in the fifty.
    (day, {"needsReconnect": True}),
    (day, {"serverFailures": DOCUMENT_IMPORT_SERVER_MAX_FAILURES}),
    (day, {"complete": True, "nextCursor": None}),
  ):
    company = Kept(kept.engine, now)
    await company.seed(stopped_run(now, **run), touched=at(now - touched))
    listed.append(str(company.company))
  assert (await kept.run(LAST_SLICE))["completed"] == 2
  assert [call["company_id"] for call in kept.calls] == [listed[1], listed[0]]


async def test_one_run_the_database_refuses_leaves_the_others_theirs(kept: Kept, monkeypatch: pytest.MonkeyPatch) -> None:
  """Not in the TS suite: the loop's own catch, and here a transaction to clean up."""
  other = Kept(kept.engine, kept.clock)
  await other.seed(stopped_run(kept.clock), touched=at(kept.clock - MINUTE))
  await kept.seed(stopped_run(kept.clock))
  driver = continuation._Worker.driver

  async def refused_for_the_first(worker: Any, row: dict[str, Any], run: Any) -> Any:
    if row["company_id"] == str(other.company):
      await worker.session.execute(text("SELECT 1/0"))
    return await driver(worker, row, run)

  monkeypatch.setattr(continuation._Worker, "driver", refused_for_the_first)
  assert has(await kept.run(LAST_SLICE), eligible=2, claimed=1, completed=1)
  assert [call["company_id"] for call in kept.calls] == [str(kept.company)]
