"""Port of src/extensions/general/arcim-migration/lib/__tests__/fortnox-topup.test.ts (30 cases): the nightly top-up from
Fortnox. Which companies a night runs, that each year goes through the append as the member who turned it on, and what the
connection is told: vouchers added, nothing new, a night tried again, or why it stopped.

The TS answered the reads of the books itself. Here the settings, the runs, the member and the entries of earlier imports
are real, on a scratch database of this module: a run is claimed on updated_at, which the table's trigger stamps with the
transaction's now(), so every write has to commit. Fortnox, the append and its worker are faked, as there."""

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.common.execution_budget import ExecutionBudgetExceeded
from api.common.js_json import js_stringify
from api.common.structured_errors import get_error_entry
from api.integrations.context_factory import ExtensionSettings
from api.migration_providers import fortnox_topup as topup
from api.migration_providers.fortnox_topup import (
  FORTNOX_TOPUP_KEY,
  FORTNOX_TOPUP_RUN_KEY,
  TopupStop,
  fortnox_topup_error_verdict,
  fortnox_topup_view,
  read_fortnox_topup,
  run_fortnox_topups,
  without_source_vouchers,
)
from api.migration_providers.provider_errors import ConsentResolutionError, ProviderCallError
from api.migration_providers.sie_fetcher import FiscalYearSelectionError
from api.sie import service as sie_service
from api.sie.append import SIEAppendRefusal, SIEAppendYear
from api.sie.import_jobs import SIEJobDatabaseError
from api.sie.job_submission import sie_append_refusal_error
from api.sie.parser import parse_sie_file
from api.tests.fixtures.pg import insert_balanced_lines, insert_company, insert_company_member, insert_fiscal_period, insert_user, post
from api.tests.fixtures.scratch import scratch_database
from api.tests.import_export.arcim import Fakes, insert_row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

NOW = datetime(2026, 11, 26, 1, 30, tzinfo=UTC).timestamp() * 1000
CHANGED_AT = "2026-11-20T10:00:00.000Z"
SETTING = {"enabled": True, "consentId": "consent-1", "changedBy": "user-1", "changedAt": CHANGED_AT}
SIE_2026 = "\n".join(
  [
    "#FLAGGA 0",
    '#PROGRAM "Fortnox" 3.62',
    "#SIETYP 4",
    "#RAR 0 20260101 20261231",
    '#KONTO 1930 "Företagskonto"',
    '#KONTO 3001 "Försäljning"',
    '#VER A 1 20260304 "Faktura 1"',
    "{",
    "#TRANS 1930 {} 100.00",
    "#TRANS 3001 {} -100.00",
    "}",
  ]
)
TWO_VOUCHERS = SIE_2026 + "\n" + "\n".join(['#VER A 2 20260305 "Faktura 2"', "{", "#TRANS 1930 {} 200.00", "#TRANS 3001 {} -200.00", "}"])
EMPTY_RESULT = {"due": 0, "ran": 0, "added": 0, "nothingNew": 0, "failed": 0, "stopped": 0, "running": 0}


def a_run(**overrides: Any) -> dict[str, Any]:
  return {
    "settingChangedAt": CHANGED_AT,
    "startedAt": "2026-11-25T01:30:00.000Z",
    "finishedAt": "2026-11-25T01:31:00.000Z",
    "outcome": "nothing_new",
    "added": 0,
    "skippedDuplicates": 0,
    "skippedReversed": 0,
    "failures": 0,
    "reason": None,
    **overrides,
  }


def exported(*files: str, failed: list[dict[str, Any]] | None = None) -> dict[str, Any]:
  return {"files": [{"fiscalYear": 2026, "rawContent": raw} for raw in files], "failedYears": failed or [], "sourceYears": [], "omittedYears": []}


def token(value: str) -> dict[str, Any]:
  return {"consent": {"provider": "fortnox"}, "accessToken": value}


def job(state: str, **append: int) -> dict[str, Any]:
  return {"id": "import-1", "job_state": state, "job_result": {"details": {"append": append}} if append else None}


def nothing_new(present: int, duplicates: int) -> Exception:
  refusal = SIEAppendRefusal("SIE_IMPORT_APPEND_NOTHING_NEW", "Inga nya verifikationer.", {"present": present, "possible_duplicates": duplicates})
  return sie_append_refusal_error(refusal)


def has(value: dict[str, Any], **fields: Any) -> bool:
  return {key: value.get(key) for key in fields} == fields


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "fortnox_topup") as url:
    yield url


@pytest_asyncio.fixture
async def engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  eng = create_async_engine(scratch_url)
  # The sweep lists every company's switch: each test starts with none.
  async with eng.begin() as conn:
    await conn.execute(text("DELETE FROM extension_data"))
  yield eng
  await eng.dispose()


class Company:
  """A company with the top-up's two rows, a member who turned it on and a 2026 of its own."""

  def __init__(self, engine: AsyncEngine) -> None:
    self.engine = engine
    self.id = self.user = self.period = UUID(int=0)

  @asynccontextmanager
  async def elsewhere(self) -> AsyncIterator[AsyncSession]:
    async with async_sessionmaker(self.engine, expire_on_commit=False)() as session, session.begin():
      yield session

  def _settings(self, session: AsyncSession) -> ExtensionSettings:
    return ExtensionSettings(session, str(self.user), str(self.id), "arcim-migration")

  @property
  def setting(self) -> dict[str, Any]:
    return {**SETTING, "changedBy": str(self.user)}

  async def switch(self, **changes: Any) -> None:
    async with self.elsewhere() as session:
      await self._settings(session).set(FORTNOX_TOPUP_KEY, {**self.setting, **changes})

  async def keep_run(self, run: dict[str, Any]) -> None:
    async with self.elsewhere() as session:
      await self._settings(session).set(FORTNOX_TOPUP_RUN_KEY, run)

  async def run(self) -> dict[str, Any]:
    async with self.elsewhere() as session:
      run: dict[str, Any] = await self._settings(session).get(FORTNOX_TOPUP_RUN_KEY)
      return run

  async def view(self) -> dict[str, Any] | None:
    async with self.elsewhere() as session:
      return await read_fortnox_topup(self._settings(session), session, str(self.id))

  async def batch(self, *, program: str | None = None, sealed_program: str | None = None) -> UUID:
    """An import of the year: a completed one records its program in its documentation, one undone before it completed only
    in its manifest."""
    async with self.elsewhere() as session:
      row = {"company_id": self.id, "user_id": self.user, "fiscal_period_id": self.period, "filename": "f.se", "file_hash": uuid4().hex, "sie_type": 4}
      batch = await insert_row(session, "sie_imports", **row, status="completed" if program else "failed")
      await session.execute(
        text("UPDATE sie_imports SET migration_documentation = CAST(:d AS jsonb), manifest = CAST(:m AS jsonb) WHERE id = :id"),
        {
          "id": batch,
          "d": js_stringify({"sourceSystem": program}) if program else None,
          "m": js_stringify({"source_program": sealed_program} if sealed_program else {}),
        },
      )
      return batch

  async def entries(self, batch: UUID, numbers: list[int], status: str) -> None:
    """Imported verifikat A<number>, posted, and reversed since when `status` says so."""
    async with self.elsewhere() as session:
      for ordinal, number in enumerate(numbers):
        entry = await insert_row(
          session,
          "journal_entries",
          user_id=self.user,
          company_id=self.id,
          fiscal_period_id=self.period,
          voucher_number=0,
          voucher_series="A",
          entry_date=date(2026, 3, 4),
          description=f"Import: A{number}",
          source_type="import",
          status="draft",
          import_batch_id=batch,
          source_ordinal=ordinal,
          source_content_hash="a" * 64,
          source_voucher_series="A",
          source_voucher_number=number,
        )
        await insert_balanced_lines(session, entry)
        await post(session, entry)
        if status == "reversed":
          await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": entry})


class Night:
  """The sweep with Fortnox, the append and its worker faked, on a clock of its own."""

  def __init__(self, engine: AsyncEngine, fakes: Fakes) -> None:
    self.engine, self.clock = engine, NOW
    self.years = fakes.patch(topup, "appendable_sie_years", self._years)
    self.resolve = fakes.patch(topup, "resolve_consent", token("token-1"))
    self.fetch = fakes.patch(topup, "fetch_provider_sie_files", exported(SIE_2026))
    self.submit = fakes.patch(sie_service, "submit_sie_job", {"id": "import-1", "job_state": "queued"})
    self.worker = fakes.patch(sie_service, "run_sie_worker", {"jobs": 1, "chunks": 1})
    self.job = fakes.patch(topup, "get_sie_job", job("completed", added=3, possibleDuplicatesSkipped=1))
    self.companies: list[Company] = []

  def _years(self, company_id: str, _program: str) -> list[SIEAppendYear]:
    [company] = [company for company in self.companies if str(company.id) == company_id]
    return [
      SIEAppendYear(
        fiscal_period_id=str(company.period),
        name="2026",
        start="2026-01-01",
        end="2026-12-31",
        base_import_id="base-2026",
        source_year={"start": "2026-01-01", "end": "2026-12-31"},
      )
    ]

  async def company(self, run: dict[str, Any] | None = None, *, role: str = "owner", **setting: Any) -> Company:
    company = Company(self.engine)
    async with company.elsewhere() as session:
      owner = await insert_user(session)
      company.user = await insert_user(session)
      company.id = await insert_company(session, owner)
      await insert_company_member(session, company.id, owner, "owner")
      await insert_company_member(session, company.id, company.user, role)
      company.period = await insert_fiscal_period(session, owner, company.id)
    await company.switch(**setting)
    if run is not None:
      await company.keep_run(run)
    self.companies.append(company)
    return company

  async def sweep(self) -> dict[str, Any]:
    async def sleep(ms: float) -> None:
      self.clock += ms

    async with async_sessionmaker(self.engine, expire_on_commit=False)() as session:
      return await run_fortnox_topups(session, deadline=NOW + 600_000, hard_deadline=NOW + 760_000, now=lambda: self.clock, sleep=sleep)

  @property
  def submitted(self) -> str:
    """The file handed to the append."""
    raw: str = self.submit.args[0][2]
    return raw


@pytest.fixture
def paused(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
  flags = SimpleNamespace(accepts=True, runs=True)
  monkeypatch.setattr(topup, "accepts_sie_jobs", lambda: flags.accepts)
  monkeypatch.setattr(topup, "runs_sie_jobs", lambda: flags.runs)
  return flags


@pytest.fixture
def night(engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch, paused: SimpleNamespace) -> Night:
  return Night(engine, Fakes(monkeypatch))


@pytest.mark.asyncio
class TestANightOfTheTopup:
  async def test_adds_each_years_new_vouchers_through_the_append_as_the_member_who_turned_it_on(self, night: Night) -> None:
    company = await night.company()
    claimed: list[Any] = []

    async def fetch(*_args: Any, **_options: Any) -> dict[str, Any]:
      claimed.append(await company.run())
      return exported(SIE_2026)

    night.fetch.answer = fetch
    result = await night.sweep()

    assert night.fetch.calls == [(("fortnox", "token-1", None), {"years": [2026]})]
    [(company_id, user_id, raw, _mappings, options, original, source, door)] = night.submit.args
    assert (company_id, user_id, raw, original, source) == (company.id, company.user, SIE_2026, None, "provider_migration")
    assert options == {
      "filename": "fortnox-2026-11-26.se",
      "createFiscalPeriod": False,
      "importOpeningBalances": False,
      "importTransactions": True,
      "onExistingPeriod": "append",
    }
    assert door == {
      "source": "migration",
      "via": "provider_migration",
      "fetchedBy": {"type": "cron", "user_id": str(company.user), "label": "fortnox-topup"},
    }
    # Run here, for what is left of the company's five minutes.
    assert night.worker.calls == [(("import-1",), {"budget_ms": 300_000})]
    # The first night claims the company by inserting its run row.
    [claim] = claimed
    assert has(claim, outcome="running", finishedAt=None)
    async with company.elsewhere() as session:
      owner = await session.execute(
        text("SELECT user_id FROM extension_data WHERE company_id = :c AND key = :k"), {"c": company.id, "k": FORTNOX_TOPUP_RUN_KEY}
      )
      assert owner.scalar_one() == company.user
    started = "2026-11-26T01:30:00.000Z"
    assert await company.run() == a_run(startedAt=started, finishedAt=started, outcome="added", added=3, skippedDuplicates=1)
    assert result == {**EMPTY_RESULT, "due": 1, "ran": 1, "added": 1}

  async def test_holds_no_transaction_while_fortnox_is_asked_or_the_import_runs(self, night: Night, monkeypatch: pytest.MonkeyPatch) -> None:
    """Not in the TS, which held no transaction at all."""
    await night.company()
    open_during: list[bool] = []
    async with async_sessionmaker(night.engine, expire_on_commit=False)() as session:
      asked = exported(SIE_2026)
      night.fetch.answer = lambda *_a, **_o: open_during.append(session.in_transaction()) or asked
      night.worker.answer = lambda *_a, **_o: open_during.append(session.in_transaction())
      await run_fortnox_topups(session, deadline=NOW + 600_000, hard_deadline=NOW + 760_000, now=lambda: NOW)
    assert open_during == [False, False]

  async def test_records_a_night_with_nothing_new_and_the_possible_duplicates_it_left_out(self, night: Night) -> None:
    company = await night.company(a_run())
    night.submit.answer = nothing_new(40, 2)
    await night.sweep()
    assert not night.worker.calls
    assert has(await company.run(), outcome="nothing_new", added=0, skippedDuplicates=2, failures=0, reason=None)

  async def test_stops_on_a_refusal_with_its_own_sentence_until_the_topup_is_turned_on_again(self, night: Night) -> None:
    company = await night.company()
    sentence = "1 av filens verifikationer har samma nummer som bokförda verifikationer men annat innehåll: A7."
    night.submit.answer = sie_append_refusal_error(SIEAppendRefusal("SIE_IMPORT_APPEND_CONFLICT", sentence, {}))
    result = await night.sweep()

    run = await company.run()
    entry = get_error_entry("SIE_IMPORT_APPEND_CONFLICT")
    assert entry is not None
    # An English reader gets the refusal's English, as at the other doors.
    assert has(run, outcome="stopped", added=0, reason={"code": "SIE_IMPORT_APPEND_CONFLICT", "message": sentence, "message_en": entry.message_en})
    assert result["stopped"] == 1
    assert await company.view() == {"consentId": "consent-1", "enabled": False, "lastRun": run}
    # Turned on again: a new choice, the stop belongs to the one before.
    await company.switch(changedAt="2026-11-26T09:00:00.000Z")
    assert await company.view() == {"consentId": "consent-1", "enabled": True, "lastRun": None}

  @pytest.mark.parametrize(
    ("before", "changed_at", "outcome", "failures"),
    [
      (1, CHANGED_AT, "failed", 2),
      (2, CHANGED_AT, "stopped", 3),
      # Failed nights under an earlier choice do not count: it was turned on again since.
      (2, "2026-11-01T08:00:00.000Z", "failed", 1),
    ],
  )
  async def test_tries_a_night_fortnox_does_not_answer_again_and_the_third_in_a_row_stops_it(
    self, night: Night, before: int, changed_at: str, outcome: str, failures: int
  ) -> None:
    night.fetch.answer = ProviderCallError("PROVIDER_UPSTREAM_ERROR", "fortnox", "HTTP 502")
    company = await night.company(a_run(outcome="failed", failures=before, settingChangedAt=changed_at))
    await night.sweep()
    run = await company.run()
    assert has(run, outcome=outcome, failures=failures, settingChangedAt=CHANGED_AT)
    assert run["reason"]["code"] == "FORTNOX_TOPUP_PROVIDER_UNAVAILABLE"
    assert ("tre misslyckade nätter i rad" in run["reason"]["message"]) is (outcome == "stopped")
    assert ("three failed nights in a row" in run["reason"]["message_en"]) is (outcome == "stopped")
    assert not night.submit.calls

  async def test_stops_at_once_when_fortnox_refuses_the_connection(self, night: Night) -> None:
    night.resolve.answer = ProviderCallError("PROVIDER_AUTH_EXPIRED", "fortnox", "refresh refused")
    company = await night.company()
    await night.sweep()
    assert not night.fetch.calls
    run, entry = await company.run(), get_error_entry("PROVIDER_AUTH_EXPIRED")
    assert entry is not None
    assert (run["outcome"], run["reason"]["code"], run["reason"]["message"]) == ("stopped", "PROVIDER_AUTH_EXPIRED", entry.message_sv)

  async def test_replaces_a_token_fortnox_ends_midway_once_and_fetches_the_years_again(self, night: Night) -> None:
    night.resolve.once = [token("old"), token("new")]
    night.fetch.once = [exported(failed=[{"year": 2026, "error": "HTTP 401", "code": "PROVIDER_AUTH_EXPIRED"}])]
    company = await night.company()
    await night.sweep()
    assert night.resolve.calls[-1] == ((str(company.id), "consent-1"), {"rejected_access_token": "old"})
    assert night.fetch.calls[-1] == (("fortnox", "new", None), {"years": [2026]})
    assert has(await company.run(), outcome="added", added=3)

  async def test_stops_before_fortnox_is_asked_when_the_member_can_no_longer_book(self, night: Night) -> None:
    company = await night.company(role="viewer")
    await night.sweep()
    assert not night.resolve.calls
    run = await company.run()
    assert (run["outcome"], run["reason"]["code"]) == ("stopped", "FORTNOX_TOPUP_ACTOR_CANNOT_BOOK")

  async def test_stops_when_no_year_imported_from_fortnox_takes_vouchers_any_more(self, night: Night) -> None:
    night.years.answer = []
    company = await night.company()
    await night.sweep()
    assert night.years.args == [(str(company.id), "Fortnox")]
    assert not night.resolve.calls
    run, entry = await company.run(), get_error_entry("PROVIDER_TOPUP_NO_OPEN_YEAR")
    assert entry is not None
    assert (run["outcome"], run["reason"]["code"], run["reason"]["message"]) == ("stopped", "PROVIDER_TOPUP_NO_OPEN_YEAR", entry.message_sv)

  async def test_leaves_alone_a_company_that_ran_tonight_one_that_stopped_one_switched_off_and_one_another_delivery_took(
    self, night: Night, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await night.company(a_run(startedAt="2026-11-25T23:30:00.000Z"))
    await night.company(a_run(outcome="stopped", reason={"code": "X", "message": "Stopp."}))
    await night.company(enabled=False)
    taken = await night.company(a_run())
    listing = topup._Worker.candidates

    async def claimed_after_the_listing(worker: Any) -> Any:
      found = await listing(worker)
      await taken.keep_run(a_run(outcome="running", finishedAt=None))
      return found

    monkeypatch.setattr(topup._Worker, "candidates", claimed_after_the_listing)
    assert await night.sweep() == {**EMPTY_RESULT, "due": 1}
    assert await taken.run() == a_run(outcome="running", finishedAt=None)
    assert not night.years.calls
    assert not night.submit.calls

  @pytest.mark.parametrize("before", [None, a_run()])
  async def test_two_deliveries_at_once_run_a_company_only_once(self, night: Night, before: dict[str, Any] | None) -> None:
    """Not in the TS, whose database answered one call at a time."""
    await night.company(before)
    results = await asyncio.gather(night.sweep(), night.sweep())
    assert sorted(result["ran"] for result in results) == [0, 1]
    assert len(night.submit.calls) == 1

  async def test_takes_the_longest_waiting_first_and_starts_none_after_the_deadline(self, night: Night) -> None:
    """Not in the TS: the order and the cutoff its comments promise."""
    later = await night.company(a_run())
    longest = await night.company(a_run(startedAt="2026-11-24T01:30:00.000Z"))
    never = await night.company()
    async with later.elsewhere() as session:
      # First in the list as read.
      await session.execute(
        text("UPDATE extension_data SET id = CAST(:id AS uuid) WHERE company_id = :c AND key = :k"),
        {"id": str(UUID(int=0)), "c": later.id, "k": FORTNOX_TOPUP_KEY},
      )

    async def slow(*_args: Any, **_options: Any) -> dict[str, Any]:
      night.clock += 300_000
      return exported(SIE_2026)

    night.fetch.answer = slow
    assert has(await night.sweep(), due=3, ran=2)
    assert [args[0] for args in night.submit.args] == [never.id, longest.id]
    assert await later.run() == a_run()

  @pytest.mark.parametrize("flag", ["accepts", "runs"])
  async def test_runs_nothing_and_records_nothing_while_the_installation_has_sie_imports_paused(self, night: Night, paused: SimpleNamespace, flag: str) -> None:
    setattr(paused, flag, False)
    company = await night.company()
    assert await night.sweep() == {**EMPTY_RESULT, "paused": True}
    assert await company.run() is None

  async def test_counts_a_run_ended_from_outside_as_a_failed_night_and_stops_at_the_third(self, night: Night) -> None:
    # Claimed 30 minutes ago and never finished: the cron is long gone.
    company = await night.company(a_run(startedAt="2026-11-26T01:00:00.000Z", finishedAt=None, outcome="running", failures=2))
    await night.sweep()
    assert not night.submit.calls
    run = await company.run()
    assert (run["outcome"], run["failures"], run["reason"]["code"]) == ("stopped", 3, "FORTNOX_TOPUP_UNFINISHED")

  async def test_leaves_an_import_that_outlasts_the_run_to_the_sie_worker_and_the_connection_reads_it_once_ended(self, night: Night) -> None:
    night.job.answer = job("running")
    company = await night.company()
    result = await night.sweep()
    run = await company.run()
    assert has(run, outcome="running", importId="import-1")
    assert run["finishedAt"] is not None
    assert result["running"] == 1

    night.job.answer = job("completed", added=4, possibleDuplicatesSkipped=0)
    view = await company.view()
    assert night.job.args[-1] == ({"company_id": str(company.id), "id": "import-1"},)
    assert view is not None
    assert view["enabled"] is True
    assert has(view["lastRun"], outcome="added", added=4)

  async def test_waits_out_a_read_of_the_import_that_failed(self, night: Night) -> None:
    """Not in the TS: a read that failed says nothing about the import."""
    night.job.once = [RuntimeError("connection reset"), job("running")]
    company = await night.company()
    await night.sweep()
    assert len(night.job.calls) == 3
    assert has(await company.run(), outcome="added", added=3)


@pytest.mark.asyncio
class TestWhatANightLeavesAlone:
  async def test_does_not_run_a_company_switched_off_after_the_nights_list_was_read(self, night: Night, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await night.company()
    listing = topup._Worker.candidates

    async def switched_off_after_the_listing(worker: Any) -> Any:
      found = await listing(worker)
      await company.switch(enabled=False, changedAt="2026-11-26T01:29:00.000Z")
      return found

    monkeypatch.setattr(topup._Worker, "candidates", switched_off_after_the_listing)
    assert has(await night.sweep(), due=1, ran=0)
    assert await company.run() is None
    assert not night.resolve.calls

  async def test_books_nothing_more_once_it_is_switched_off_during_the_run(self, night: Night) -> None:
    company = await night.company()

    async def switched_off_meanwhile(*_args: Any, **_options: Any) -> dict[str, Any]:
      await company.switch(enabled=False, changedAt="2026-11-26T01:31:00.000Z")
      return exported(SIE_2026)

    night.fetch.answer = switched_off_meanwhile
    await night.sweep()
    assert not night.submit.calls
    # Recorded under the choice it ran for, which the connection no longer shows.
    assert has(await company.run(), outcome="nothing_new", added=0, settingChangedAt=CHANGED_AT)

  async def test_leaves_out_of_the_file_what_the_books_received_from_fortnox_and_reversed_since_and_counts_it(self, night: Night) -> None:
    night.fetch.answer = exported(TWO_VOUCHERS)
    company, other = await night.company(), await night.company(enabled=False)
    await company.entries(await company.batch(program="Fortnox"), [1], "reversed")
    # Another company's entries are not this one's.
    await other.entries(await other.batch(program="Fortnox"), [2], "reversed")
    await night.sweep()
    assert "Faktura 1" not in night.submitted
    assert "Faktura 2" in night.submitted
    assert has(await company.run(), outcome="added", skippedReversed=1)

  async def test_reads_the_reversed_vouchers_of_a_year_a_rerun_migration_imported_again(self, night: Night) -> None:
    """The TS case is about a list of 1500 ids in a URL; one SQL statement reads them here."""
    company = await night.company()
    # A re-run migration reverses the whole year's earlier import and holds it again, all but A1.
    await company.entries(await company.batch(program="Fortnox"), list(range(1, 31)), "reversed")
    await company.entries(await company.batch(sealed_program="Fortnox"), list(range(2, 31)), "posted")
    night.submit.answer = nothing_new(0, 0)
    await night.sweep()
    assert "Faktura 1" not in night.submitted
    assert has(await company.run(), skippedReversed=1)

  async def test_counts_an_append_undone_before_it_completed_as_from_fortnox_and_another_programs_import_not(self, night: Night) -> None:
    night.fetch.answer = exported(TWO_VOUCHERS)
    company = await night.company()
    await company.entries(await company.batch(sealed_program="Fortnox"), [1], "reversed")
    await company.entries(await company.batch(program="Bokio"), [2], "reversed")
    await night.sweep()
    assert "Faktura 1" not in night.submitted
    assert "Faktura 2" in night.submitted

  async def test_keeps_a_reversed_voucher_a_posted_entry_holds_again_the_append_decides_it(self, night: Night) -> None:
    company = await night.company()
    await company.entries(await company.batch(program="Fortnox"), [1], "reversed")
    await company.entries(await company.batch(sealed_program="Fortnox"), [1], "posted")
    await night.sweep()
    assert night.submitted == SIE_2026
    assert has(await company.run(), skippedReversed=0)

  async def test_stops_when_the_file_names_another_program_or_no_longer_holds_the_year(self, night: Night) -> None:
    """Not in the TS: the two refusals of the fetched file."""
    for file, code, said in (
      (SIE_2026.replace('"Fortnox"', '"Fortnox Next"'), "FORTNOX_TOPUP_PROGRAM_CHANGED", "Fortnox Next"),
      (SIE_2026.replace("#RAR 0 20260101 20261231", "#RAR 0 20250101 20251231"), "FORTNOX_TOPUP_SOURCE_YEAR_MISSING", "2026"),
    ):
      night.fetch.answer = exported(file)
      company = await night.company()
      await night.sweep()
      run = await company.run()
      assert (run["outcome"], run["reason"]["code"]) == ("stopped", code)
      assert said in run["reason"]["message"]
      assert said in run["reason"]["message_en"]
    assert not night.submit.calls


@pytest.mark.asyncio
class TestARefusedToken:
  async def test_is_the_failure_acted_on_when_another_year_failed_first(self, night: Night) -> None:
    night.resolve.once = [token("old"), token("new")]
    night.fetch.once = [
      exported(
        failed=[
          {"year": 2025, "error": "empty export", "code": "PROVIDER_SIE_FETCH_FAILED"},
          {"year": 2026, "error": "HTTP 401", "code": "PROVIDER_AUTH_EXPIRED"},
        ]
      )
    ]
    company = await night.company()
    await night.sweep()
    assert night.resolve.calls[-1] == ((str(company.id), "consent-1"), {"rejected_access_token": "old"})

  async def test_stops_the_topup_when_fortnox_refuses_the_new_token_too(self, night: Night) -> None:
    night.resolve.once = [token("old"), token("new")]
    night.fetch.answer = exported(failed=[{"year": 2026, "error": "HTTP 401", "code": "PROVIDER_AUTH_EXPIRED"}])
    company = await night.company()
    await night.sweep()
    assert len(night.fetch.calls) == 2
    run = await company.run()
    assert (run["outcome"], run["reason"]["code"]) == ("stopped", "PROVIDER_AUTH_EXPIRED")


@pytest.mark.asyncio
class TestANightThatFailedAfterItEnded:
  async def test_counts_an_import_the_run_left_going_that_failed_and_stops_on_the_third(self, night: Night) -> None:
    night.job.answer = job("failed")
    company = await night.company(a_run(outcome="running", importId="import-old", failures=2))
    await night.sweep()
    assert night.job.args == [({"company_id": str(company.id), "id": "import-old"},)]
    assert not night.submit.calls
    run = await company.run()
    assert (run["outcome"], run["failures"], run["reason"]["code"]) == ("stopped", 3, "FORTNOX_TOPUP_IMPORT_FAILED")
    assert "tre misslyckade nätter i rad" in run["reason"]["message"]

  async def test_shows_a_run_ended_from_outside_as_a_failed_night_and_the_third_as_the_stop(self, night: Night) -> None:
    half_an_hour_ago = datetime.fromtimestamp(datetime.now(UTC).timestamp() - 30 * 60, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    company = await night.company()
    views = []
    for failures in (0, 2):
      await company.keep_run(a_run(startedAt=half_an_hour_ago, finishedAt=None, outcome="running", failures=failures))
      views.append(await company.view())
    first, third = views
    assert first is not None
    assert third is not None
    assert first["enabled"] is True
    assert (first["lastRun"]["outcome"], first["lastRun"]["failures"], first["lastRun"]["reason"]["code"]) == ("failed", 1, "FORTNOX_TOPUP_UNFINISHED")
    assert third["enabled"] is False
    assert (third["lastRun"]["outcome"], third["lastRun"]["failures"]) == ("stopped", 3)

  async def test_carries_the_count_of_a_night_whose_import_is_still_going(self, night: Night) -> None:
    night.job.answer = job("running")
    night.fetch.answer = ProviderCallError("PROVIDER_UPSTREAM_ERROR", "fortnox", "HTTP 502")
    company = await night.company(a_run(outcome="running", importId="import-old", failures=2))
    await night.sweep()
    assert has(await company.run(), outcome="stopped", failures=3)


class TestErrorVerdict:
  @pytest.mark.parametrize(
    ("error", "stop"),
    [
      pytest.param(SIEJobDatabaseError("SIE import is unfinished: resume or undo it", "SIE_IMPORT_UNFINISHED", "55000"), False, id="another import going"),
      # resolve_consent answers a read that failed the same way: tried again, the third night stops.
      pytest.param(ConsentResolutionError(404, "Consent not found"), False, id="no connection, as resolve_consent words it"),
      pytest.param(SIEJobDatabaseError("locked", "SIE_IMPORT_PERIOD_LOCKED", "55000"), True, id="a locked year the database refused"),
      pytest.param(SIEJobDatabaseError("SIE import requires company write access", "DB_PERMISSION_DENIED", "42501"), True, id="a member refused"),
      pytest.param(SIEJobDatabaseError("canceling statement due to statement timeout", "57014", "57014"), False, id="a statement timeout"),
      pytest.param(SIEJobDatabaseError("fetch failed", "", None), False, id="a dropped connection"),
      pytest.param(ProviderCallError("PROVIDER_AUTH_EXPIRED", "fortnox", "refused"), True, id="a token Fortnox refused"),
      pytest.param(ProviderCallError("PROVIDER_RESOURCE_FORBIDDEN", "fortnox", "Saknar behörighet"), True, id="a register Fortnox closed"),
      pytest.param(FiscalYearSelectionError([2025]), True, id="a year Fortnox no longer has"),
      pytest.param(ExecutionBudgetExceeded("fortnox-topup"), False, id="a run out of time"),
      pytest.param(RuntimeError("boom"), False, id="an error nobody expected"),
    ],
  )
  def test_stops_on_a_refusal_only(self, error: Exception, stop: bool) -> None:
    assert fortnox_topup_error_verdict(error).stop is stop

  @pytest.mark.parametrize(("status", "code"), [(401, "PROVIDER_AUTH_EXPIRED"), (404, "PROVIDER_CONSENT_NOT_FOUND"), (500, "FORTNOX_TOPUP_UNEXPECTED")])
  def test_reads_resolve_consents_own_answers_by_their_status(self, status: int, code: str) -> None:
    """Not in the TS, which tried the 404 only."""
    stop, reason = fortnox_topup_error_verdict(ConsentResolutionError(status, "x"))
    assert (stop, reason["code"]) == (False, code)

  def test_names_the_year_fortnox_no_longer_has(self) -> None:
    assert "2025" in fortnox_topup_error_verdict(FiscalYearSelectionError([2025])).reason["message"]

  def test_words_a_database_failure_nobody_expected_as_such_never_as_the_code_it_came_with(self) -> None:
    assert fortnox_topup_error_verdict(SIEJobDatabaseError("timeout", "57014", "57014")).reason["code"] == "FORTNOX_TOPUP_UNEXPECTED"


class TestWithoutSourceVouchers:
  FILE = (
    "\r\n".join(
      [
        "#FLAGGA 0",
        '#PROGRAM "Fortnox" 3.62',
        "#SIETYP 4",
        "#RAR 0 20260101 20261231",
        '#KONTO 1930 "Bank"',
        '#KONTO 3001 "Sälj"',
        '#VER A 1 20260304 "Faktura {1}"',
        "{",
        '#TRANS 1930 {1 "P1"} 100.00',
        "#TRANS 3001 {} -100.00",
        "}",
        '#VER "A" "2" 20260305 "Faktura 2"',
        "{",
        "#TRANS 1930 {} 200.00",
        "#TRANS 3001 {} -200.00",
        "}",
        '#VER B 1 20260306 "Kostnad"',
        "{",
        "#TRANS 1930 {} -50.00",
        "#TRANS 3001 {} 50.00",
        "}",
      ]
    )
    + "\r\n"
  )

  @staticmethod
  def refs(parsed: dict[str, Any]) -> list[str]:
    return [f"{voucher['series']}{voucher['number']}" for voucher in parsed["vouchers"]]

  def test_leaves_out_the_vouchers_named_quoted_or_not_and_keeps_the_rest_of_the_file_as_it_was(self) -> None:
    raw, parsed, dropped = without_source_vouchers(self.FILE, parse_sie_file(self.FILE), {("A", 2), ("B", 1)}, "2026")
    assert dropped == 2
    assert self.refs(parsed) == ["A1"]
    assert raw == self.FILE[: self.FILE.index('#VER "A" "2"')]

  def test_hands_the_file_back_untouched_when_nothing_in_it_is_named(self) -> None:
    parsed = parse_sie_file(self.FILE)
    assert without_source_vouchers(self.FILE, parsed, {("C", 9)}, "2026") == (self.FILE, parsed, 0)

  def test_stops_rather_than_book_a_voucher_it_could_not_leave_out(self) -> None:
    # A number field the parser reads as 2 and the line reading does not.
    odd = self.FILE.replace('#VER "A" "2" 20260305', '#VER "A" " 2" 20260305')
    parsed = parse_sie_file(odd)
    assert self.refs(parsed) == ["A1", "A2", "B1"]
    with pytest.raises(TopupStop, match="A2"):
      without_source_vouchers(odd, parsed, {("A", 2)}, "2026")


class TestView:
  RUN = a_run(outcome="added", added=2)

  def test_shows_the_latest_run_while_the_topup_is_on(self) -> None:
    assert fortnox_topup_view(SETTING, self.RUN) == {"consentId": "consent-1", "enabled": True, "lastRun": self.RUN}

  def test_shows_no_run_once_it_is_switched_off_and_nothing_when_it_was_never_turned_on(self) -> None:
    off = {**SETTING, "enabled": False, "changedAt": "2026-11-25T12:00:00.000Z"}
    assert fortnox_topup_view(off, self.RUN) == {"consentId": "consent-1", "enabled": False, "lastRun": None}
    assert fortnox_topup_view(None, self.RUN) is None
