"""The automatic cloud backup (port of src/app/api/extensions/cloud-backup/auto-sync/cron/__tests__/route.test.ts, 47
cases; the CRON_SECRET case has no counterpart, PLAN 4.5). The TS kept the schedule records in memory behind a fake
compare-and-set; here they are extension_data rows and the real one runs. Only the sync, the failure mail and the clock
are faked."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import count
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.backup import alert, jobs, run_claim, sync
from api.backup.alert import BackupAlertInput
from api.backup.schedule import epoch_ms, iso
from api.backup.sync import SyncDone, SyncFailed
from api.models.user import User
from api.settings import settings
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 7, 12, 12, 30, tzinfo=UTC)
GENERIC_ERROR = "Något gick fel. Försök igen, och kontakta support om det fortsätter."
DEAD_SINCE = "2026-07-10T03:00:00.000Z"
UPLOAD_FAILED = SyncFailed("upload_failed", "Drive upload failed: 500")
DEFERRED = SyncFailed("deferred", "time budget reached after 1 file(s); the next run resumes")
DEAD_TOKEN = SyncFailed("needs_reauth", "Google Drive authorization expired; reconnect required")
DONE = SyncDone({"at": "2026-07-12T12:30:00Z", "folder_id": "folder-1"}, "https://drive.google.com/drive/folders/folder-1", 1, 0)

type Hook = Callable[[], Awaitable[None]]


@dataclass
class World:
  """The schedule records, the clock, and what the run did to the outside."""

  session: AsyncSession
  user: User
  now: datetime = NOW
  syncs: list[dict[str, Any]] = field(default_factory=list)
  mails: list[BackupAlertInput] = field(default_factory=list)
  # What perform_sync answers, in turn; DONE after them.
  answers: list[SyncDone | SyncFailed | Exception] = field(default_factory=list)
  # Runs inside the next sync.
  during_sync: Hook | None = None
  # Runs once, after the run listed the schedules and before it reads one.
  after_listing: Hook | None = None
  ids: Any = field(default_factory=lambda: count(1))

  async def company(self) -> UUID:
    return await make_company(self.session, self.user, active=False)

  async def store(self, company: UUID, key: str, value: dict[str, Any]) -> None:
    await self.session.execute(
      text("INSERT INTO extension_data (id, company_id, user_id, extension_id, key, value) VALUES (:id, :c, :u, 'cloud-backup', :k, CAST(:v AS jsonb))"),
      {"id": UUID(int=next(self.ids)), "c": company, "u": self.user.id, "k": key, "v": json.dumps(value)},
    )

  async def schedule(self, company: UUID | None = None, provider: str = "google_drive", **overrides: Any) -> UUID:
    company = company or await self.company()
    value = {"enabled": True, "hour_utc": 12, "last_auto_sync_at": None, "last_auto_sync_status": None, "last_auto_sync_error": None, **overrides}
    await self.store(company, f"{provider}_schedule", value)
    return company

  async def stored(self, company: UUID, provider: str = "google_drive") -> dict[str, Any]:
    found = await self.session.execute(text("SELECT value FROM extension_data WHERE company_id = :c AND key = :k"), {"c": company, "k": f"{provider}_schedule"})
    return found.scalar_one()

  async def write_elsewhere(self, company: UUID, **change: Any) -> None:
    """Another delivery of the cron, or the person, writes the record."""
    await self.session.execute(
      text("UPDATE extension_data SET value = value || CAST(:v AS jsonb) WHERE company_id = :c AND key = 'google_drive_schedule'"),
      {"c": company, "v": json.dumps(change)},
    )

  async def overrun(self) -> None:
    """The sync runs past the 150 s cutoff."""
    self.now = NOW + timedelta(seconds=151)


@pytest_asyncio.fixture
async def _versioned(session: AsyncSession) -> None:
  """A test is one transaction, where now() stands still; in production every write is its own."""
  await session.execute(
    text("CREATE FUNCTION pg_temp.move_version() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN NEW.updated_at = clock_timestamp(); RETURN NEW; END $$")
  )
  await session.execute(text("CREATE TRIGGER zz_move_version BEFORE UPDATE ON extension_data FOR EACH ROW EXECUTE FUNCTION pg_temp.move_version()"))


@pytest.fixture
def world(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch, _versioned: None) -> World:
  world = World(session, user)

  class SessionContext:
    async def __aenter__(self) -> AsyncSession:
      return session

    async def __aexit__(self, *_: Any) -> None:
      return None

  async def perform(_session: AsyncSession, **params: Any) -> SyncDone | SyncFailed:
    world.syncs.append(params)
    hook, world.during_sync = world.during_sync, None
    if hook:
      await hook()
    answer = world.answers.pop(0) if world.answers else DONE
    if isinstance(answer, Exception):
      raise answer
    return answer

  async def mail(_session: AsyncSession, given: BackupAlertInput) -> bool:
    world.mails.append(given)
    return True

  real_connections = jobs._connections

  async def connections(*args: Any) -> Any:
    hook, world.after_listing = world.after_listing, None
    if hook:
      await hook()
    return await real_connections(*args)

  monkeypatch.setattr(jobs, "AsyncSessionMaker", SessionContext)
  monkeypatch.setattr(session, "commit", session.flush)
  monkeypatch.setattr(jobs, "_now", lambda: world.now)
  monkeypatch.setattr(jobs, "_connections", connections)
  monkeypatch.setattr(sync, "perform_sync", perform)
  monkeypatch.setattr(alert, "send_backup_failure_alert", mail)
  monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "client-id")
  monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "client-secret")
  monkeypatch.setattr(settings, "DROPBOX_APP_KEY", "")
  monkeypatch.setattr(settings, "DROPBOX_APP_SECRET", "")
  monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "https://app.test")
  return world


@pytest.fixture
def dropbox(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "DROPBOX_APP_KEY", "app-key")
  monkeypatch.setattr(settings, "DROPBOX_APP_SECRET", "app-secret")


@pytest.fixture
def writes(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  """Every value written at a version."""
  landed: list[dict[str, Any]] = []
  real = run_claim.write_schedule_at_version

  async def spy(session: Any, key: Any, version: Any, value: Any, **kwargs: Any) -> Any:
    written = await real(session, key, version, value, **kwargs)
    if written:
      landed.append(dict(value))
    return written

  monkeypatch.setattr(run_claim, "write_schedule_at_version", spy)
  return landed


def _answer_patch(monkeypatch: pytest.MonkeyPatch, outcome: str) -> None:
  async def patch(*_args: Any, **_kwargs: Any) -> str:
    return outcome

  monkeypatch.setattr(run_claim, "patch_schedule_row", patch)


def _line(logs: Any, event: str) -> dict[str, Any]:
  [line] = [entry for entry in logs if entry["event"] == event]
  return line


def _errors(logs: Any) -> list[str]:
  return [entry["event"] for entry in logs if entry["log_level"] == "error"]


class TestDue:
  @pytest.mark.parametrize(
    "schedule",
    [{"enabled": False}, {"hour_utc": 13}, {"hour_utc": 3, "last_auto_sync_at": "2026-07-12T03:05:00.000Z"}],
    ids=["disabled", "slot later today", "already ran since the slot"],
  )
  async def test_leaves_a_schedule_that_is_not_due(self, world: World, schedule: dict[str, Any]) -> None:
    await world.schedule(**schedule)
    assert await jobs.run_auto_sync() == {"message": "No companies due this hour", "checked": 1, "processed": 0}
    assert world.syncs == []

  @pytest.mark.parametrize(
    "schedule",
    [{"hour_utc": 3}, {"last_auto_sync_at": "2026-07-11T12:05:00.000Z"}, {"hour_utc": 13, "hour_local": 14}],
    ids=["a missed slot", "last tried yesterday", "14:00 in Stockholm is 12:00 UTC, whatever hour_utc says"],
  )
  async def test_runs_a_schedule_that_is_due(self, world: World, schedule: dict[str, Any]) -> None:
    await world.schedule(**schedule)
    assert (await jobs.run_auto_sync())["successes"] == 1
    assert len(world.syncs) == 1

  async def test_does_nothing_without_schedules(self, world: World) -> None:
    assert await jobs.run_auto_sync() == {"message": "No schedules configured", "processed": 0}

  async def test_skips_a_provider_without_credentials_here(self, world: World) -> None:
    company = await world.schedule(provider="dropbox")
    before = await world.stored(company, "dropbox")
    with capture_logs() as logs:
      assert (await jobs.run_auto_sync())["processed"] == 0
    assert _line(logs, "due backups skipped: provider has no OAuth credentials in this environment")["skipped"] == {"dropbox": 1}
    assert world.syncs == []
    assert await world.stored(company, "dropbox") == before


class TestOutcome:
  async def test_syncs_with_document_fallback_and_records_the_success(self, world: World) -> None:
    company = await world.schedule(consecutive_failures=2)
    result = await jobs.run_auto_sync()
    assert result["successes"] == 1
    [params] = world.syncs
    assert (params["company_id"], params["user_id"], params["include_documents"], params["allow_document_fallback"], params["origin"]) == (
      company,
      world.user.id,
      True,
      True,
      "https://app.test",
    )
    stored = await world.stored(company)
    assert (stored["last_auto_sync_status"], stored["last_auto_sync_error"], stored["consecutive_failures"]) == ("success", None, 0)
    assert stored["last_auto_sync_at"] == iso(NOW)
    assert world.mails == []

  async def test_counts_a_failure_without_mail_below_the_threshold(self, world: World) -> None:
    company = await world.schedule()
    world.answers = [UPLOAD_FAILED]
    assert (await jobs.run_auto_sync())["errors"] == 1
    stored = await world.stored(company)
    assert (stored["last_auto_sync_status"], stored["consecutive_failures"]) == ("error", 1)
    assert world.mails == []

  async def test_mails_at_the_third_failure_in_a_row(self, world: World) -> None:
    company = await world.schedule(consecutive_failures=2)
    world.answers = [UPLOAD_FAILED]
    await jobs.run_auto_sync()
    [mail] = world.mails
    assert (mail.company_id, mail.kind, mail.consecutive_failures, mail.error_message, mail.provider_label) == (
      company,
      "repeated_failures",
      3,
      GENERIC_ERROR,
      "Google Drive",
    )
    stored = await world.stored(company)
    assert (stored["consecutive_failures"], stored["last_alert_at"]) == (3, iso(NOW))

  async def test_mails_at_most_once_a_week(self, world: World) -> None:
    recent = iso(NOW - timedelta(days=1))
    company = await world.schedule(consecutive_failures=5, last_alert_at=recent)
    world.answers = [UPLOAD_FAILED]
    await jobs.run_auto_sync()
    assert world.mails == []
    assert (await world.stored(company))["last_alert_at"] == recent

  async def test_mails_at_once_when_the_token_dies_during_the_sync(self, world: World) -> None:
    await world.schedule()
    world.answers = [DEAD_TOKEN]
    await jobs.run_auto_sync()
    assert [mail.kind for mail in world.mails] == ["needs_reauth"]

  async def test_tells_the_mail_of_a_missing_storage_scope(self, world: World) -> None:
    await world.schedule()
    world.answers = [SyncFailed("needs_reauth", "granted without the storage permission", reauth_reason="missing_scope")]
    assert (await jobs.run_auto_sync())["errors"] == 1
    assert [(mail.kind, mail.reauth_reason) for mail in world.mails] == [("needs_reauth", "missing_scope")]

  async def test_a_raised_error_is_a_failed_night(self, world: World) -> None:
    company = await world.schedule(consecutive_failures=2)
    world.answers = [RuntimeError("Drive quota exceeded")]
    with capture_logs() as logs:
      assert (await jobs.run_auto_sync())["errors"] == 1
    assert _line(logs, "cloud backup sync failed for company")["error"] == "Drive quota exceeded"
    assert [(mail.kind, mail.consecutive_failures) for mail in world.mails] == [("repeated_failures", 3)]
    stored = await world.stored(company)
    assert (stored["last_auto_sync_status"], stored["last_auto_sync_error"], stored["consecutive_failures"]) == ("error", GENERIC_ERROR, 3)
    assert stored["sync_started_at"] is None

  async def test_cuts_a_raised_errors_long_message_only_where_it_is_kept_and_mailed(self, world: World) -> None:
    message = "Kunde inte ladda upp filen till molnet. " * 8
    company = await world.schedule(consecutive_failures=2)
    world.answers = [RuntimeError(message)]
    result = await jobs.run_auto_sync()
    assert result["results"] == [{"companyId": str(company), "provider": "google_drive", "status": "error", "error": message}]
    assert [mail.error_message for mail in world.mails] == [message[:200]]
    assert (await world.stored(company))["last_auto_sync_error"] == message[:200]


class TestTimeBudget:
  async def test_gives_every_sync_a_file_start_deadline(self, world: World) -> None:
    await world.schedule()
    await jobs.run_auto_sync()
    assert world.syncs[0]["start_deadline"] == epoch_ms(NOW) + 150_000

  async def test_starts_no_company_after_the_cutoff(self, world: World) -> None:
    await world.schedule()
    second = await world.schedule()
    world.during_sync = world.overrun
    result = await jobs.run_auto_sync()
    assert (len(world.syncs), result["candidates"], result["processed"]) == (1, 2, 1)
    assert (await world.stored(second))["last_auto_sync_at"] is None

  async def test_a_deferred_company_stays_due(self, world: World, writes: list[dict[str, Any]]) -> None:
    company = await world.schedule(consecutive_failures=2)
    world.answers = [DEFERRED]
    result = await jobs.run_auto_sync()
    assert (result["deferred"], result["errors"]) == (1, 0)
    assert result["results"] == [{"companyId": str(company), "provider": "google_drive", "status": "deferred"}]
    assert len(writes) == 2
    stored = await world.stored(company)
    assert {k: stored[k] for k in ("sync_started_at", "deferred_at", "last_auto_sync_at", "last_auto_sync_status", "consecutive_failures")} == {
      "sync_started_at": None,
      "deferred_at": iso(NOW),
      "last_auto_sync_at": None,
      "last_auto_sync_status": None,
      "consecutive_failures": 2,
    }
    assert world.mails == []


class TestQueueOrder:
  async def test_takes_pairs_that_have_waited_as_long_in_a_stable_order(self, world: World) -> None:
    """The TS read the schedules in pages ordered by id; here one statement reads them all."""
    companies = [await world.schedule() for _ in range(3)]
    await jobs.run_auto_sync()
    assert [params["company_id"] for params in world.syncs] == companies

  async def test_takes_the_company_that_has_waited_longest_first_and_a_deferred_one_last(self, world: World) -> None:
    deferred = await world.schedule(hour_utc=3, last_auto_sync_at="2026-07-10T03:00:00.000Z", deferred_at="2026-07-12T11:02:00.000Z")
    recent = await world.schedule(hour_utc=3, last_auto_sync_at="2026-07-11T03:20:00.000Z")
    oldest = await world.schedule(hour_utc=3, last_auto_sync_at="2026-07-11T03:01:00.000Z")
    never = await world.schedule(hour_utc=3)
    await jobs.run_auto_sync()
    assert [params["company_id"] for params in world.syncs] == [never, oldest, recent, deferred]


class TestRunClaim:
  async def test_claims_the_schedule_before_the_sync_and_releases_it_with_the_outcome(self, world: World, writes: list[dict[str, Any]]) -> None:
    company = await world.schedule()
    seen: dict[str, Any] = {}

    async def look() -> None:
      seen.update(await world.stored(company))

    world.during_sync = look
    await jobs.run_auto_sync()
    assert (seen["sync_started_at"], seen["sync_started_by"]) == (iso(NOW), "cron")
    assert len(writes) == 2
    stored = await world.stored(company)
    assert (stored["sync_started_at"], stored["sync_started_by"], stored["last_auto_sync_status"]) == (None, None, "success")

  async def test_leaves_a_company_another_run_is_working_on(self, world: World, writes: list[dict[str, Any]]) -> None:
    company = await world.schedule(sync_started_at="2026-07-12T12:29:30.000Z", sync_started_by="cron")
    result = await jobs.run_auto_sync()
    assert (writes, world.syncs, world.mails) == ([], [], [])
    assert result["results"] == [{"companyId": str(company), "provider": "google_drive", "status": "skipped", "error": "in_progress"}]

  async def test_does_not_sync_when_another_run_claims_between_the_read_and_the_write(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await world.schedule()
    real = run_claim.read_schedule_row

    async def read_then_lose(*args: Any) -> Any:
      row = await real(*args)
      await world.write_elsewhere(company, sync_started_at="2026-07-12T12:29:59.000Z")
      return row

    monkeypatch.setattr(run_claim, "read_schedule_row", read_then_lose)
    result = await jobs.run_auto_sync()
    assert (result["skipped"], world.syncs) == (1, [])
    assert (await world.stored(company))["sync_started_at"] == "2026-07-12T12:29:59.000Z"

  async def test_a_late_second_delivery_leaves_a_company_the_first_one_finished(self, world: World, writes: list[dict[str, Any]]) -> None:
    company = await world.schedule(hour_utc=3, consecutive_failures=2)
    finished = {
      "sync_started_at": None,
      "last_auto_sync_at": "2026-07-12T12:29:40.000Z",
      "last_auto_sync_status": "error",
      "last_auto_sync_error": GENERIC_ERROR,
      "consecutive_failures": 3,
      "last_alert_at": "2026-07-12T12:29:40.000Z",
    }

    async def first_delivery() -> None:
      await world.write_elsewhere(company, **finished)

    world.after_listing = first_delivery
    result = await jobs.run_auto_sync()
    assert (world.syncs, world.mails, writes) == ([], [], [])
    assert finished.items() <= (await world.stored(company)).items()
    assert result["results"] == [{"companyId": str(company), "provider": "google_drive", "status": "skipped", "error": "no_longer_due"}]

  async def test_a_late_second_delivery_leaves_a_company_the_first_one_ran_out_of_time_on(self, world: World, writes: list[dict[str, Any]]) -> None:
    company = await world.schedule(hour_utc=3)

    async def first_delivery() -> None:
      await world.write_elsewhere(company, sync_started_at=None, deferred_at="2026-07-12T12:29:50.000Z")

    world.after_listing = first_delivery
    await jobs.run_auto_sync()
    assert (world.syncs, writes) == ([], [])

  async def test_builds_the_claim_on_a_schedule_edited_since_the_listing(self, world: World, writes: list[dict[str, Any]]) -> None:
    company = await world.schedule(hour_utc=3, hour_local=5)

    async def edit() -> None:
      await world.write_elsewhere(company, hour_utc=4, hour_local=6)

    world.after_listing = edit
    await jobs.run_auto_sync()
    assert (writes[0]["hour_utc"], writes[0]["hour_local"], writes[0]["sync_started_at"]) == (4, 6, iso(NOW))
    stored = await world.stored(company)
    assert (stored["hour_utc"], stored["hour_local"], stored["last_auto_sync_status"]) == (4, 6, "success")

  async def test_does_not_run_a_schedule_switched_off_since_the_listing(self, world: World) -> None:
    company = await world.schedule(hour_utc=3)

    async def switch_off() -> None:
      await world.write_elsewhere(company, enabled=False)

    world.after_listing = switch_off
    await jobs.run_auto_sync()
    assert world.syncs == []
    assert (await world.stored(company))["enabled"] is False

  async def test_puts_the_outcome_on_top_of_an_edit_made_during_the_backup(self, world: World) -> None:
    company = await world.schedule(hour_utc=3, hour_local=5)

    async def edit() -> None:
      await world.write_elsewhere(company, hour_utc=20, hour_local=22, enabled=False)

    world.during_sync = edit
    await jobs.run_auto_sync()
    expected = {"hour_utc": 20, "hour_local": 22, "enabled": False, "sync_started_at": None, "last_auto_sync_status": "success", "consecutive_failures": 0}
    assert expected.items() <= (await world.stored(company)).items()

  async def test_counts_an_abandoned_cron_claim_as_a_failed_night_and_tries_once_more(self, world: World, writes: list[dict[str, Any]]) -> None:
    company = await world.schedule(hour_utc=3, consecutive_failures=1, sync_started_at="2026-07-12T11:02:10.000Z", sync_started_by="cron")
    world.answers = [UPLOAD_FAILED]
    with capture_logs() as logs:
      await jobs.run_auto_sync()
    assert {"sync_started_at": iso(NOW), "interrupted_at": iso(NOW), "consecutive_failures": 2}.items() <= writes[0].items()
    line = _line(logs, "cloud backup run was ended before this company finished")
    assert (line["log_level"], line["companyId"], line["consecutiveFailures"], line["retried"]) == ("error", str(company), 2, True)
    assert len(world.syncs) == 1
    # The retry failing is the same night.
    stored = await world.stored(company)
    assert (stored["consecutive_failures"], stored["sync_started_at"]) == (2, None)

  async def test_takes_over_an_abandoned_manual_claim_without_counting_a_failure(self, world: World, writes: list[dict[str, Any]]) -> None:
    company = await world.schedule(hour_utc=3, consecutive_failures=0, sync_started_at="2026-07-12T11:02:10.000Z", sync_started_by="manual")
    with capture_logs() as logs:
      await jobs.run_auto_sync()
    assert (writes[0]["sync_started_by"], writes[0]["consecutive_failures"]) == ("cron", 0)
    assert "interrupted_at" not in writes[0]
    assert _errors(logs) == []
    assert _line(logs, "a manual backup run never released its claim; taken over")["companyId"] == str(company)
    assert world.mails == []
    stored = await world.stored(company)
    assert (stored["last_auto_sync_status"], stored["consecutive_failures"]) == ("success", 0)

  async def test_records_the_night_as_failed_when_the_retry_was_ended_too(self, world: World, writes: list[dict[str, Any]]) -> None:
    ended = "2026-07-12T11:00:20.000Z"
    company = await world.schedule(hour_utc=3, consecutive_failures=3, interrupted_at=ended, sync_started_at=ended, sync_started_by="cron")
    result = await jobs.run_auto_sync()
    assert world.syncs == []
    expected = {"sync_started_at": None, "last_auto_sync_at": iso(NOW), "last_auto_sync_status": "error", "consecutive_failures": 3}
    assert expected.items() <= writes[0].items()
    assert [(mail.kind, mail.consecutive_failures, mail.error_message) for mail in world.mails] == [
      ("repeated_failures", 3, "Säkerhetskopieringen avbröts innan den blev klar.")
    ]
    assert (await world.stored(company))["last_alert_at"] == iso(NOW)
    assert result["errors"] == 1


class TestOutcomeThatCannotBeRecorded:
  async def test_says_that_a_failure_mail_went_out(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await world.schedule(consecutive_failures=2)
    world.answers = [UPLOAD_FAILED]
    _answer_patch(monkeypatch, "lost")
    with capture_logs() as logs:
      await jobs.run_auto_sync()
    assert len(world.mails) == 1
    line = _line(logs, "failed to persist sync outcome after a failure mail was sent: the next run may count this failure and mail again")
    assert (line["log_level"], line["companyId"], line["failureMailSent"], line["outcome"]) == ("error", str(company), True, "lost")

  async def test_is_an_error_without_that_note_when_none_did(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.schedule()
    world.answers = [UPLOAD_FAILED]
    _answer_patch(monkeypatch, "left")
    with capture_logs() as logs:
      await jobs.run_auto_sync()
    assert world.mails == []
    line = _line(logs, "failed to persist sync outcome")
    assert (line["log_level"], line["failureMailSent"], line["outcome"]) == ("error", False, "left")

  async def test_a_deferral_sends_no_mail_and_says_none_went_out(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.schedule(consecutive_failures=3, last_alert_at="2026-07-10T03:05:00.000Z")
    world.answers = [DEFERRED]
    _answer_patch(monkeypatch, "lost")
    with capture_logs() as logs:
      await jobs.run_auto_sync()
    assert world.mails == []
    line = _line(logs, "failed to persist deferral")
    assert (line["log_level"], line["failureMailSent"], line["outcome"]) == ("error", False, "lost")

  async def test_is_a_warning_when_the_destination_was_disconnected_during_the_run(self, world: World) -> None:
    company = await world.schedule(consecutive_failures=2)
    world.answers = [UPLOAD_FAILED]

    async def disconnect() -> None:
      await world.session.execute(text("DELETE FROM extension_data WHERE company_id = :c"), {"c": company})

    world.during_sync = disconnect
    with capture_logs() as logs:
      await jobs.run_auto_sync()
    assert _errors(logs) == []
    line = _line(logs, "sync outcome not recorded: the destination was disconnected during the run")
    assert (line["log_level"], line["companyId"], line["failureMailSent"]) == ("warning", str(company), True)


class TestLeftOver:
  REPORT = "cloud backups left over at the time budget run after run"

  @staticmethod
  async def _two(world: World, **second: Any) -> UUID:
    """A company that uses the whole budget, and the one behind it."""
    await world.schedule(last_auto_sync_at="2026-07-11T12:01:00.000Z")
    world.during_sync = world.overrun
    return await world.schedule(last_auto_sync_at="2026-07-11T12:05:00.000Z", **second)

  async def test_one_spill_into_the_next_hour_is_counted_and_no_error(self, world: World) -> None:
    second = await self._two(world)
    with capture_logs() as logs:
      await jobs.run_auto_sync()
    assert (await world.stored(second))["left_over_runs"] == 1
    assert _errors(logs) == []

  async def test_the_third_due_run_in_a_row_is_an_error(self, world: World) -> None:
    second = await self._two(world, left_over_runs=2)
    with capture_logs() as logs:
      await jobs.run_auto_sync()
    assert (await world.stored(second))["left_over_runs"] == 3
    line = _line(logs, self.REPORT)
    assert (line["log_level"], line["leftOver"], line["threeRunsInARow"], line["aDayOfRuns"], line["hoursSinceOldestBackupAttempt"]) == ("error", 1, 1, 0, 24)

  async def test_the_fourth_is_counted_on_without_another_error(self, world: World) -> None:
    second = await self._two(world, left_over_runs=3)
    with capture_logs() as logs:
      await jobs.run_auto_sync()
    assert (await world.stored(second))["left_over_runs"] == 4
    assert _errors(logs) == []

  async def test_a_full_day_is_one_more_error(self, world: World) -> None:
    await self._two(world, left_over_runs=23)
    with capture_logs() as logs:
      await jobs.run_auto_sync()
    line = _line(logs, self.REPORT)
    assert (line["threeRunsInARow"], line["aDayOfRuns"]) == (0, 1)

  async def test_counts_them_the_moment_the_cutoff_passes_while_a_file_is_uploading(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    second = await self._two(world, left_over_runs=2)
    monkeypatch.setattr(jobs, "START_CUTOFF_MS", 50)
    counted = asyncio.Event()
    during: list[int | None] = []
    real = run_claim.write_schedule_at_version

    async def write(session: Any, key: Any, *args: Any) -> Any:
      written = await real(session, key, *args)
      if key.company_id == second:
        counted.set()
      return written

    monkeypatch.setattr(run_claim, "write_schedule_at_version", write)

    async def upload_past_the_cutoff() -> None:
      await asyncio.wait_for(counted.wait(), 10)
      during.append((await world.stored(second)).get("left_over_runs"))
      await world.overrun()

    world.during_sync = upload_past_the_cutoff
    with capture_logs() as logs:
      await jobs.run_auto_sync()
    assert during == [3]
    # Counted once, not again after the loop, and without the company whose file it is.
    assert (await world.stored(second))["left_over_runs"] == 3
    assert _line(logs, self.REPORT)["leftOver"] == 1
    assert len(world.syncs) == 1

  async def test_logs_a_count_it_could_not_write(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    second = await self._two(world)
    real = run_claim.write_schedule_at_version

    async def fail_for_second(session: Any, key: Any, *args: Any) -> Any:
      if key.company_id == second:
        raise RuntimeError("connection reset")
      return await real(session, key, *args)

    monkeypatch.setattr(run_claim, "write_schedule_at_version", fail_for_second)
    monkeypatch.setattr(run_claim, "patch_schedule_row", _written)
    with capture_logs() as logs:
      await jobs.run_auto_sync()
    line = _line(logs, "failed to count cloud backups left over at the time budget")
    assert (line["log_level"], line["error"], line["failedWrites"], line["leftOver"]) == ("error", "connection reset", 1, 1)

  async def test_starts_the_count_over_when_the_company_gets_its_turn(self, world: World) -> None:
    company = await world.schedule(left_over_runs=5)
    await jobs.run_auto_sync()
    assert (await world.stored(company))["left_over_runs"] == 0


async def _written(*_args: Any, **_kwargs: Any) -> str:
  return "written"


class TestDeadConnection:
  async def test_skips_it_and_mails_once_per_incident(self, world: World) -> None:
    company = await world.schedule()
    await world.store(company, "google_drive_connection", {"status": "needs_reauth", "needs_reauth_at": DEAD_SINCE})
    result = await jobs.run_auto_sync()
    assert world.syncs == []
    assert result["skipped"] == 1
    assert result["results"] == [{"companyId": str(company), "provider": "google_drive", "status": "skipped", "error": "needs_reauth"}]
    assert [mail.kind for mail in world.mails] == ["needs_reauth"]
    stored = await world.stored(company)
    # The card keeps showing the original failure.
    assert (stored["last_alert_at"], stored["last_auto_sync_at"]) == (iso(NOW), None)

  async def test_mails_the_reason_of_a_missing_scope(self, world: World) -> None:
    company = await world.schedule()
    await world.store(company, "google_drive_connection", {"status": "needs_reauth", "needs_reauth_at": DEAD_SINCE, "needs_reauth_reason": "missing_scope"})
    await jobs.run_auto_sync()
    assert world.syncs == []
    assert [(mail.kind, mail.reauth_reason) for mail in world.mails] == [("needs_reauth", "missing_scope")]

  async def test_does_not_mail_an_incident_again(self, world: World, writes: list[dict[str, Any]]) -> None:
    # Older than the week between mails, so only the incident check holds it back.
    company = await world.schedule(last_alert_at="2026-07-02T04:00:00.000Z")
    await world.store(company, "google_drive_connection", {"status": "needs_reauth", "needs_reauth_at": "2026-07-02T03:00:00.000Z"})
    result = await jobs.run_auto_sync()
    assert (result["skipped"], world.mails, writes) == (1, [], [])

  async def test_skips_only_the_flagged_company(self, world: World) -> None:
    dead, live = await world.schedule(), await world.schedule()
    await world.store(dead, "google_drive_connection", {"status": "needs_reauth", "needs_reauth_at": DEAD_SINCE})
    await world.store(live, "google_drive_connection", {"status": "active"})
    result = await jobs.run_auto_sync()
    assert [params["company_id"] for params in world.syncs] == [live]
    assert (result["skipped"], result["successes"]) == (1, 1)

  async def test_tries_everyone_when_the_connections_cannot_be_read(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await world.schedule()
    await world.store(company, "google_drive_connection", {"status": "needs_reauth", "needs_reauth_at": DEAD_SINCE})
    real = world.session.execute

    async def execute(statement: Any, params: Any = None, **kwargs: Any) -> Any:
      if "SELECT company_id, key, value" in str(statement):
        raise RuntimeError("connection query failed")
      return await real(statement, params, **kwargs)

    monkeypatch.setattr(world.session, "execute", execute)
    world.answers = [DEAD_TOKEN]
    result = await jobs.run_auto_sync()
    assert (len(world.syncs), result["errors"]) == (1, 1)


@pytest.mark.usefixtures("dropbox")
class TestTwoProviders:
  async def test_each_is_a_job_of_its_own(self, world: World) -> None:
    company = await world.schedule()
    await world.schedule(company, "dropbox")
    result = await jobs.run_auto_sync()
    assert [params["provider"].id for params in world.syncs] == ["google_drive", "dropbox"]
    assert [(await world.stored(company, provider))["last_auto_sync_status"] for provider in ("google_drive", "dropbox")] == ["success", "success"]
    assert result["successes"] == 2

  async def test_a_dead_token_at_one_does_not_stop_the_other(self, world: World) -> None:
    company = await world.schedule()
    await world.schedule(company, "dropbox")
    await world.store(company, "dropbox_connection", {"status": "needs_reauth", "needs_reauth_at": DEAD_SINCE})
    await world.store(company, "google_drive_connection", {"status": "active"})
    result = await jobs.run_auto_sync()
    assert [params["provider"].id for params in world.syncs] == ["google_drive"]
    assert (result["successes"], result["skipped"]) == (1, 1)
    assert [(mail.kind, mail.provider_label) for mail in world.mails] == [("needs_reauth", "Dropbox")]


async def test_a_run_that_cannot_list_the_schedules_fails(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
  async def execute(*_args: Any, **_kwargs: Any) -> Any:
    raise RuntimeError("connection reset")

  monkeypatch.setattr(world.session, "execute", execute)
  with pytest.raises(RuntimeError, match="connection reset"):
    await jobs.run_auto_sync()
