"""Port of src/extensions/general/arcim-migration/lib/__tests__/document-import-run.test.ts (44 cases): the kept summary of
the latest underlag run, and who drives it. The settings are the arcim kit's in-memory ones, as in the TS."""

from datetime import datetime
from typing import Any

import pytest
from api.migration_providers.document_import_run import (
  DOCUMENT_IMPORT_RUN_KEY,
  DOCUMENT_IMPORT_SERVER_MAX_FAILURES,
  DocumentImportRunFacts,
  DocumentImportSliceSource,
  continuation_cursor,
  document_import_continues_on_server,
  document_import_driven_by_server,
  document_import_run_connection,
  document_import_run_facts,
  document_import_run_status,
  document_import_run_still_current,
  document_import_server_may_claim,
  fold_document_import_slice,
  mark_document_import_needs_reconnect,
  parse_document_import_run,
  read_document_import_run,
  record_document_import_needs_reconnect,
  record_document_import_slice,
)
from api.tests.import_export.arcim import Settings

DEAD = ("lease", "serverFailures", "serverRetryAt")


def slice_of(**overrides: Any) -> dict[str, Any]:
  return {
    "provider": "fortnox",
    "scanned": 40,
    "linked": 38,
    "skipped": 1,
    "unmatched": 1,
    "failed": 0,
    "locked": 0,
    "lockedPeriods": [],
    "dryRun": False,
    "unmatchedSamples": [{"uploadId": "file-9", "voucher": "A9", "date": "2026-01-01", "reason": "no_verifikat"}],
    "total": 100,
    "partial": True,
    "nextCursor": "file-40",
    "unreachableSources": [],
    **overrides,
  }


LAST = slice_of(partial=False, nextCursor=None)


def tab(run: str) -> DocumentImportSliceSource:
  """The slice source of the run's own tab, which sends back the run id."""
  return {"driver": "browser", "run": run}


def fold(previous: Any, slice_: dict[str, Any], cursor: str | None, at: str, source: DocumentImportSliceSource | None = None) -> dict[str, Any]:
  folded = fold_document_import_slice(previous, slice_, cursor, at, source)
  assert folded is not None
  return folded


def has(value: dict[str, Any] | None, **fields: Any) -> bool:
  return value is not None and {key: value.get(key) for key in fields} == fields


def ms(iso: str) -> float:
  return datetime.fromisoformat(iso).timestamp() * 1000


class TestFold:
  def test_starts_a_summary_from_the_first_slice_of_a_run(self) -> None:
    summary = fold(None, slice_of(), None, "2026-10-21T19:09:52Z")
    at = "2026-10-21T19:09:52Z"
    assert has(summary, provider="fortnox", startedAt=at, updatedAt=at, complete=False, total=100, scanned=40, linked=38, nextCursor="file-40")

  def test_adds_a_slice_that_continues_where_the_summary_stopped_and_marks_the_end(self) -> None:
    first = fold(None, slice_of(lockedPeriods=["2021"]), None, "t1")
    rest = {"scanned": 60, "linked": 50, "skipped": 2, "unmatched": 3, "locked": 5, "lockedPeriods": ["2020/2021", "2021"]}
    second = fold(first, slice_of(**rest, partial=False, nextCursor=None), "file-40", "t2")
    assert has(second, startedAt="t1", updatedAt="t2", complete=True, total=100, scanned=100, linked=88, skipped=3, unmatched=4, locked=5)
    assert has(second, lockedPeriods=["2020/2021", "2021"], nextCursor=None)

  def test_ignores_a_slice_that_would_count_files_twice_or_has_no_unfinished_run_to_join(self) -> None:
    first = fold(None, slice_of(), None, "t1")
    # The summary reached file-40: a slice from file-20 overlaps what it counted.
    assert fold_document_import_slice(first, slice_of(), "file-20", "t2") is None
    # Nothing recorded yet: a resumed slice has no run to join.
    assert fold_document_import_slice(None, slice_of(), "file-40", "t2") is None
    # A finished run takes no more slices.
    assert fold_document_import_slice(fold(None, LAST, None, "t1"), slice_of(), "file-40", "t2") is None

  def test_joins_the_runs_own_slice_that_starts_past_its_point(self) -> None:
    """An earlier fold was not stored. The run id the tab sends back is the run's startedAt."""
    first = fold(None, slice_of(), None, "t1")
    further = slice_of(nextCursor="file-90")
    assert has(fold(first, further, "file-60", "t2", tab("t1")), startedAt="t1", scanned=80, nextCursor="file-90")
    # Without the run id, or with another run's, only the exact point joins.
    assert fold_document_import_slice(first, further, "file-60", "t2") is None
    assert fold_document_import_slice(first, further, "file-60", "t2", tab("t0")) is None

  def test_leaves_a_newer_run_alone_when_a_tab_still_looping_on_an_older_run_sends_a_slice(self) -> None:
    # Run t0 reached file-600; then run t1 started from the top and reached file-200. Joining the older run's next slice
    # would move the newer run past file-200..file-600, files it has not handled.
    older = fold(None, slice_of(nextCursor="file-600"), None, "t0")
    newer = fold(older, slice_of(nextCursor="file-200"), None, "t1")
    assert fold_document_import_slice(newer, slice_of(nextCursor="file-800"), "file-600", "t2", tab("t0")) is None
    assert fold_document_import_slice(newer, slice_of(nextCursor="file-800"), "file-600", "t2") is None

  def test_ignores_a_slice_of_another_provider(self) -> None:
    assert fold_document_import_slice(fold(None, slice_of(), None, "t1"), slice_of(provider="bokio"), "file-40", "t2") is None

  def test_replaces_the_summary_when_a_run_starts_from_the_top_again(self) -> None:
    old = fold(None, {**LAST, "linked": 2939}, None, "t1")
    assert has(fold(old, slice_of(linked=0, skipped=40), None, "t2"), startedAt="t2", linked=0, skipped=40, complete=False)

  def test_never_records_a_dry_run(self) -> None:
    assert fold_document_import_slice(None, slice_of(dryRun=True), None, "t1") is None

  def test_keeps_one_unreachable_source_per_scope_and_at_most_twenty_unmatched_samples(self) -> None:
    samples = [{"uploadId": f"file-{i}", "voucher": f"A{i}", "date": "2026-01-01", "reason": "no_verifikat"} for i in range(15)]
    source = {"source": "supplier_invoice_files", "scope": "supplierinvoice"}
    error = {**source, "reason": "error", "providerMessage": None}
    refusal = {**source, "reason": "permission", "providerMessage": "Saknar behörighet"}
    first = fold(None, slice_of(unmatchedSamples=samples, unreachableSources=[error]), None, "t1")
    second = fold(first, slice_of(unmatchedSamples=samples, unreachableSources=[refusal]), "file-40", "t2")
    assert len(second["unmatchedSamples"]) == 20
    assert second["unreachableSources"] == [refusal]

  def test_drops_a_passing_error_once_a_later_slice_got_through_but_keeps_a_refusal(self) -> None:
    """crm#1642."""
    error = {"source": "supplier_invoice_files", "scope": "connectfile", "reason": "error", "providerMessage": None}
    refusal = {"source": "supplier_invoice_files", "scope": "archive", "reason": "permission", "providerMessage": None}
    first = fold(None, slice_of(unreachableSources=[error, refusal]), None, "t1")
    assert has(fold(first, LAST, "file-40", "t2"), complete=True, unreachableSources=[refusal])


class TestContinuationCursor:
  SAVED: dict[str, Any] = {"provider": "fortnox", "complete": False, "nextCursor": "file-80"}

  def test_starts_at_the_point_the_saved_run_reached_when_the_tab_asks_for_an_earlier_one(self) -> None:
    assert continuation_cursor(self.SAVED, "fortnox", "file-40") == "file-80"

  def test_keeps_the_tab_cursor_when_it_is_at_or_past_the_saved_point(self) -> None:
    assert continuation_cursor(self.SAVED, "fortnox", "file-80") == "file-80"
    assert continuation_cursor(self.SAVED, "fortnox", "file-95") == "file-95"

  def test_keeps_the_tab_cursor_for_a_new_run_a_finished_run_another_provider_or_no_saved_run(self) -> None:
    assert continuation_cursor(self.SAVED, "fortnox", None) is None
    assert continuation_cursor({**self.SAVED, "complete": True, "nextCursor": None}, "fortnox", "file-40") == "file-40"
    assert continuation_cursor(self.SAVED, "bokio", "file-40") == "file-40"
    assert continuation_cursor({**self.SAVED, "nextCursor": None}, "fortnox", "file-40") == "file-40"
    assert continuation_cursor(None, "fortnox", "file-40") == "file-40"


@pytest.fixture
def settings() -> Settings:
  return Settings()


@pytest.mark.asyncio
class TestStoredSummary:
  async def test_a_slice_the_tab_retries_after_losing_its_answer_keeps_counting_the_run(self, settings: Settings) -> None:
    """crm#1581: the summary used to freeze at the slice whose answer was lost."""
    first = await record_document_import_slice(settings, slice_of(nextCursor="file-040"), None, at="t1")
    assert first is not None
    run = first["startedAt"]
    assert run == "t1"
    # Slice 2 (file-040 -> file-080) was folded, but the laptop slept before the tab got the answer.
    await record_document_import_slice(settings, slice_of(nextCursor="file-080"), "file-040", tab(run), at="t2")
    after_lost_answer = await read_document_import_run(settings)
    # On waking, the tab retries file-040, which the fold alone refuses: it overlaps what the run counted.
    assert fold_document_import_slice(after_lost_answer, slice_of(), "file-040", "t3", tab(run)) is None
    # The route starts the run's own retry at the saved point instead, and the run takes it.
    start = continuation_cursor(after_lost_answer, "fortnox", "file-040")
    assert start == "file-080"
    await record_document_import_slice(settings, slice_of(nextCursor="file-120"), start, tab(run), at="t3")
    resumed = continuation_cursor(await read_document_import_run(settings), "fortnox", "file-120")
    await record_document_import_slice(settings, LAST, resumed, tab(run), at="t4")
    stored = await read_document_import_run(settings)
    assert has(stored, startedAt="t1", updatedAt="t4", complete=True, scanned=160, linked=152, nextCursor=None)

  async def test_records_each_slice_of_a_run_under_one_key_and_reads_it_back(self, settings: Settings) -> None:
    await record_document_import_slice(settings, slice_of(), None, at="t1")
    await record_document_import_slice(settings, LAST, "file-40", at="t2")
    summary = await read_document_import_run(settings)
    assert has(summary, scanned=80, linked=76, complete=True, updatedAt="t2")
    assert settings.stored == {DOCUMENT_IMPORT_RUN_KEY: summary}

  async def test_writes_nothing_for_a_slice_that_is_not_part_of_the_recorded_run(self, settings: Settings) -> None:
    await record_document_import_slice(settings, slice_of(), "file-40", at="t1")
    await record_document_import_slice(settings, slice_of(dryRun=True), None, at="t1")
    assert settings.stored == {}

  async def test_reads_a_value_that_is_not_a_summary_as_none(self, settings: Settings) -> None:
    settings.stored[DOCUMENT_IMPORT_RUN_KEY] = {"provider": "fortnox", "linked": "12"}
    assert await read_document_import_run(settings) is None

  async def test_starts_over_from_a_value_that_is_not_a_summary(self, settings: Settings) -> None:
    settings.stored[DOCUMENT_IMPORT_RUN_KEY] = "garbage"
    await record_document_import_slice(settings, slice_of(), None, at="t1")
    assert has(await read_document_import_run(settings), scanned=40, startedAt="t1")

  async def test_stores_the_reconnect_mark_and_reads_summaries_kept_before_it_existed(self, settings: Settings) -> None:
    before_the_mark = {key: value for key, value in RUNNING.items() if key != "needsReconnect"}
    settings.stored[DOCUMENT_IMPORT_RUN_KEY] = before_the_mark
    assert await read_document_import_run(settings) == before_the_mark
    await record_document_import_needs_reconnect(settings, "fortnox", "file-40", at="2026-10-22T17:50:20Z")
    assert has(settings.stored[DOCUMENT_IMPORT_RUN_KEY], needsReconnect=True, nextCursor="file-40")


RUNNING = fold(None, slice_of(), None, "2026-10-22T17:49:00Z")


class TestARunTheProviderRefused:
  """B11."""

  def test_keeps_the_counts_and_resume_point_and_says_it_waits_for_a_reconnect(self) -> None:
    marked = mark_document_import_needs_reconnect(RUNNING, "fortnox", "file-40", "2026-10-22T17:50:20Z")
    assert marked == {**RUNNING, "updatedAt": "2026-10-22T17:50:20Z", "needsReconnect": True}

  def test_clears_the_mark_once_a_slice_answers_again_after_the_reconnect(self) -> None:
    marked = mark_document_import_needs_reconnect(RUNNING, "fortnox", "file-40", "2026-10-22T17:50:20Z")
    assert has(fold(marked, LAST, "file-40", "2026-10-22T18:30:00Z"), complete=True, scanned=80, needsReconnect=False)

  def test_records_a_run_refused_before_its_first_slice_as_an_empty_one(self) -> None:
    at = "2026-10-23T08:00:00Z"
    marked = mark_document_import_needs_reconnect(RUNNING, "bokio", None, at)
    assert has(marked, provider="bokio", startedAt=at, complete=False, total=0, scanned=0, nextCursor=None, needsReconnect=True)

  def test_leaves_the_summary_alone_for_a_refused_slice_of_another_chain(self) -> None:
    assert mark_document_import_needs_reconnect(RUNNING, "fortnox", "file-12", "2026-10-22T17:50:20Z") is None


class TestStatus:
  UNFINISHED = fold(None, slice_of(), None, "2026-10-15T05:52:50Z")
  LATER = ms("2026-10-15T07:41:00Z")

  def test_an_unfinished_run_that_went_silent_is_stalled(self) -> None:
    """crm#1409."""
    assert document_import_run_status(self.UNFINISHED, self.LATER)["stalled"] is True

  def test_a_run_still_answering_or_one_that_finished_is_not(self) -> None:
    assert document_import_run_status(self.UNFINISHED, ms("2026-10-15T05:54:00Z"))["stalled"] is False
    done = {**self.UNFINISHED, "complete": True, "nextCursor": None}
    assert document_import_run_status(done, ms("2026-10-25T00:00:00Z"))["stalled"] is False

  def test_says_the_server_carries_a_silent_run_on_only_when_the_facts_let_it(self) -> None:
    facts: DocumentImportRunFacts = {
      "connection": {"id": "consent-1", "createdAt": "2026-10-15T05:00:00Z"},
      "ledgerImportedAt": "2026-10-15T05:30:00Z",
    }
    assert has(document_import_run_status(self.UNFINISHED, self.LATER, facts), stalled=True, continuesOnServer=True)
    # Without the facts nothing is known about the connection: never promised.
    assert document_import_run_status(self.UNFINISHED, self.LATER)["continuesOnServer"] is False
    assert document_import_run_status(self.UNFINISHED, self.LATER, {**facts, "connection": None})["continuesOnServer"] is False

  def test_a_run_a_worker_holds_is_moving_though_its_latest_fold_is_old(self) -> None:
    # The worker folds its slice only at the end, ten minutes or more after the claim.
    held = {**self.UNFINISHED, "lease": {"owner": "worker-1", "until": "2026-10-15T07:50:00Z"}}
    assert document_import_run_status(held, self.LATER)["stalled"] is False
    # A lease that ran out holds nothing.
    assert document_import_run_status(held, ms("2026-10-15T07:51:00Z"))["stalled"] is True


def stopped_run(**overrides: Any) -> dict[str, Any]:
  """A reported Fortnox run: 2 740 of 17 219, its tab silent since."""
  return {
    "provider": "fortnox",
    "startedAt": "2026-10-31T10:37:18.805Z",
    "updatedAt": "2026-10-31T11:10:08.167Z",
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


DAY_LATER = ms("2026-11-01T11:10:00Z")
CURRENT: DocumentImportRunFacts = {
  "connection": {"id": "consent-1", "createdAt": "2026-10-31T10:03:26Z"},
  "ledgerImportedAt": "2026-10-31T10:16:32Z",
}


class TestWhoDrivesTheRun:
  """crm#1581."""

  def test_records_the_driver_and_connection_of_each_slice_and_keeps_the_runs_connection(self) -> None:
    first = fold(None, slice_of(), None, "t1", {"driver": "browser", "consentId": "consent-1"})
    assert has(first, driver="browser", consentId="consent-1")
    assert has(fold(first, slice_of(), "file-40", "t2", {"driver": "server"}), driver="server", consentId="consent-1", scanned=80)

  def test_takes_the_tab_as_the_driver_when_none_is_named(self) -> None:
    assert fold(None, slice_of(), None, "t1")["driver"] == "browser"

  def test_starts_the_server_count_over_once_a_slice_answers_or_the_provider_refuses(self) -> None:
    held = stopped_run(lease={"owner": "worker-1", "until": "t9"}, serverFailures=3, serverRetryAt="t8")
    folded = fold(held, slice_of(), "file-2740", "t2", {"driver": "server"})
    assert not set(DEAD) & folded.keys()
    marked = mark_document_import_needs_reconnect(held, "fortnox", "file-2740", "t3")
    assert has(marked, needsReconnect=True, nextCursor="file-2740")
    assert marked is not None and not set(DEAD) & marked.keys()

  def test_reads_the_server_fields_back_and_nothing_that_only_looks_like_them(self) -> None:
    held = stopped_run(driver="server", consentId="consent-1", lease={"owner": "w", "until": "t"}, serverFailures=1, serverRetryAt="t")
    assert parse_document_import_run(held) == held
    assert parse_document_import_run({**held, "driver": "cron"}) is None
    assert parse_document_import_run({**held, "lease": {"owner": "w"}}) is None
    assert parse_document_import_run({**held, "serverFailures": "1"}) is None


class TestConnection:
  FORTNOX = {"id": "consent-1", "provider": "fortnox"}
  OTHER_FORTNOX = {"id": "consent-2", "provider": "fortnox"}
  BOKIO = {"id": "consent-3", "provider": "bokio"}

  def test_takes_the_connection_the_run_recorded(self) -> None:
    assert document_import_run_connection(stopped_run(consentId="consent-2"), [self.FORTNOX, self.OTHER_FORTNOX]) is self.OTHER_FORTNOX
    assert document_import_run_connection(stopped_run(consentId="consent-9"), [self.FORTNOX]) is None

  def test_takes_the_only_accepted_connection_of_the_provider_for_a_run_that_recorded_none(self) -> None:
    assert document_import_run_connection(stopped_run(), [self.FORTNOX, self.BOKIO]) is self.FORTNOX
    assert document_import_run_connection(stopped_run(), [self.FORTNOX, self.OTHER_FORTNOX]) is None
    assert document_import_run_connection(stopped_run(), [self.BOKIO]) is None


class TestFacts:
  FORTNOX = {"id": "consent-1", "provider": "fortnox", "createdAt": "2026-10-01T08:00:00Z"}
  CONNECTION = {"id": "consent-1", "createdAt": "2026-10-01T08:00:00Z"}

  def test_reads_the_runs_connection_and_when_the_latest_ledger_import_landed(self) -> None:
    ledger = {"imported_at": "2026-10-02T09:00:00Z", "created_at": "2026-10-02T08:59:00Z"}
    facts = document_import_run_facts(stopped_run(consentId="consent-1"), [self.FORTNOX], ledger)
    assert facts == {"connection": self.CONNECTION, "ledgerImportedAt": "2026-10-02T09:00:00Z"}

  def test_dates_a_ledger_row_from_before_imported_at_by_its_creation_and_names_no_connection_the_run_cannot(self) -> None:
    ledger = {"imported_at": None, "created_at": "2026-10-02T08:59:00Z"}
    facts = document_import_run_facts(stopped_run(consentId="consent-9"), [self.FORTNOX], ledger)
    assert facts == {"connection": None, "ledgerImportedAt": "2026-10-02T08:59:00Z"}
    assert document_import_run_facts(stopped_run(), [self.FORTNOX], None) == {"connection": self.CONNECTION, "ledgerImportedAt": None}


class TestStillCurrent:
  def test_holds_while_the_connection_and_the_ledger_are_older_than_the_run(self) -> None:
    assert document_import_run_still_current(stopped_run(), CURRENT)
    assert document_import_run_still_current(stopped_run(), {**CURRENT, "ledgerImportedAt": None})

  def test_fails_once_the_connection_was_made_or_a_ledger_import_landed_after_the_run_started(self) -> None:
    newer = {"id": "c", "createdAt": "2026-10-31T12:00:00Z"}
    assert not document_import_run_still_current(stopped_run(), {**CURRENT, "connection": newer})
    assert not document_import_run_still_current(stopped_run(), {**CURRENT, "ledgerImportedAt": "2026-10-31T11:00:00Z"})
    assert not document_import_run_still_current(stopped_run(), {**CURRENT, "connection": None})


class TestServerMayClaim:
  def test_takes_a_run_its_tab_left_silent_past_the_stall_mark(self) -> None:
    assert document_import_server_may_claim(stopped_run(), DAY_LATER)
    assert document_import_continues_on_server(stopped_run(), DAY_LATER, CURRENT)

  def test_leaves_a_run_its_tab_still_drives_and_keeps_driving_one_it_drove_itself(self) -> None:
    fresh = ms("2026-10-31T11:12:00Z")
    assert not document_import_server_may_claim(stopped_run(), fresh)
    assert document_import_server_may_claim(stopped_run(driver="server"), fresh)

  def test_waits_for_a_lease_another_worker_holds_and_takes_one_that_ran_out(self) -> None:
    assert not document_import_server_may_claim(stopped_run(lease={"owner": "worker-2", "until": "2026-11-01T11:15:00Z"}), DAY_LATER)
    assert document_import_server_may_claim(stopped_run(lease={"owner": "worker-2", "until": "2026-11-01T11:05:00Z"}), DAY_LATER)

  def test_waits_out_a_failed_attempt_and_stops_after_five_in_a_row(self) -> None:
    assert not document_import_server_may_claim(stopped_run(serverFailures=1, serverRetryAt="2026-11-01T11:15:00Z"), DAY_LATER)
    assert document_import_server_may_claim(stopped_run(serverFailures=1, serverRetryAt="2026-11-01T11:05:00Z"), DAY_LATER)
    assert not document_import_server_may_claim(stopped_run(serverFailures=DOCUMENT_IMPORT_SERVER_MAX_FAILURES), DAY_LATER)

  def test_never_takes_a_finished_run_one_waiting_on_a_reconnect_or_one_left_for_two_weeks(self) -> None:
    assert not document_import_server_may_claim(stopped_run(complete=True, nextCursor=None), DAY_LATER)
    assert not document_import_server_may_claim(stopped_run(needsReconnect=True), DAY_LATER)
    assert not document_import_server_may_claim(stopped_run(nextCursor=None), DAY_LATER)
    assert not document_import_server_may_claim(stopped_run(), ms("2026-11-15T11:11:00Z"))


class TestDrivenByServer:
  RECENT = {"driver": "server", "updatedAt": "2026-11-01T11:08:00Z"}

  def test_holds_while_a_worker_holds_the_run_or_the_server_answered_its_latest_slice_moments_ago(self) -> None:
    assert document_import_driven_by_server(stopped_run(lease={"owner": "w", "until": "2026-11-01T11:15:00Z"}), DAY_LATER)
    assert document_import_driven_by_server(stopped_run(**self.RECENT), DAY_LATER)

  def test_hands_the_run_back_to_the_tab_once_the_server_went_quiet_waits_to_retry_or_gave_up(self) -> None:
    assert not document_import_driven_by_server(stopped_run(), DAY_LATER)
    assert not document_import_driven_by_server(stopped_run(driver="server"), DAY_LATER)
    assert not document_import_driven_by_server(stopped_run(**self.RECENT, serverRetryAt="2026-11-01T11:15:00Z"), DAY_LATER)
    assert not document_import_driven_by_server(stopped_run(**self.RECENT, serverFailures=DOCUMENT_IMPORT_SERVER_MAX_FAILURES), DAY_LATER)
    assert not document_import_driven_by_server(stopped_run(**self.RECENT, needsReconnect=True), DAY_LATER)
