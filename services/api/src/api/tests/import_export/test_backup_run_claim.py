"""Port of src/extensions/general/cloud-backup/lib/__tests__/run-claim.test.ts, on real extension_data rows. The case of an
unreadable record has no counterpart: a failed query raises here by itself."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.backup import run_claim
from api.backup.run_claim import ScheduleKey, ScheduleRow, patch_schedule_row, read_schedule_row, with_manual_run_claim, write_schedule_at_version
from api.backup.schedule import iso
from api.models.user import User
from api.settings import settings
from api.tests.import_export.arcim import LogSpy
from api.tests.import_export.backup_records import SCHEDULE, Records, move_versions
from api.tests.tenancy.conftest import make_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def ago(**time: float) -> str:
  return iso(datetime.now(UTC) - timedelta(**time))


@pytest_asyncio.fixture
async def records(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Records:
  await move_versions(session)

  async def keep() -> None:
    """The test's transaction outlives the run's."""

  monkeypatch.setattr(session, "commit", session.flush)
  monkeypatch.setattr(session, "rollback", keep)
  return Records(session, company, user.id, monkeypatch)


@pytest.fixture
def key(company: UUID) -> ScheduleKey:
  return ScheduleKey(company, "google_drive_schedule")


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> LogSpy:
  spy = LogSpy()
  monkeypatch.setattr(run_claim, "log", spy)
  return spy


async def read(records: Records, key: ScheduleKey) -> ScheduleRow:
  row = await read_schedule_row(records.session, key)
  assert row is not None
  return row


class TestVersions:
  async def test_reads_the_record_of_this_company_and_key_only(self, records: Records, user: User, key: ScheduleKey) -> None:
    await records.store("google_drive_schedule", SCHEDULE)
    await records.store("dropbox_schedule", {**SCHEDULE, "hour_utc": 9})
    await records.store("google_drive_schedule", {**SCHEDULE, "hour_utc": 8}, company=await make_company(records.session, user, active=False))
    assert (await read(records, key)).value == SCHEDULE

  async def test_writes_at_the_version_read_and_answers_the_new_one(self, records: Records, key: ScheduleKey) -> None:
    await records.store("google_drive_schedule", SCHEDULE)
    row = await read(records, key)
    changed: Any = {**SCHEDULE, "sync_started_at": ago(), "sync_started_by": "cron"}
    written = await write_schedule_at_version(records.session, key, row.version, changed)
    assert written not in (None, row.version)
    assert await read(records, key) == ScheduleRow(changed, written)

  async def test_writes_nothing_once_someone_else_has(self, records: Records, key: ScheduleKey) -> None:
    await records.store("google_drive_schedule", SCHEDULE)
    row = await read(records, key)
    await records.write_elsewhere(consecutive_failures=3)
    assert await write_schedule_at_version(records.session, key, row.version, {**row.value, "sync_started_at": ago()}) is None
    assert await records.stored() == {**SCHEDULE, "consecutive_failures": 3}


class TestPatch:
  async def test_writes_on_the_version_the_caller_holds(self, records: Records, key: ScheduleKey, monkeypatch: pytest.MonkeyPatch) -> None:
    await records.store("google_drive_schedule", SCHEDULE)
    row = await read(records, key)
    monkeypatch.setattr(run_claim, "read_schedule_row", None)
    assert await patch_schedule_row(records.session, key, row, lambda current: {**current, "consecutive_failures": 1}) == "written"
    assert (await records.stored())["consecutive_failures"] == 1

  async def test_patches_the_record_as_someone_else_left_it(self, records: Records, key: ScheduleKey) -> None:
    await records.store("google_drive_schedule", {**SCHEDULE, "hour_local": 5})
    row = await read(records, key)
    await records.write_elsewhere(hour_local=22, enabled=False)
    assert await patch_schedule_row(records.session, key, row, lambda current: {**current, "last_auto_sync_status": "success"}) == "written"
    assert await records.stored() == {**SCHEDULE, "hour_local": 22, "enabled": False, "last_auto_sync_status": "success"}

  async def test_leaves_a_record_the_patch_declines(self, records: Records, key: ScheduleKey) -> None:
    await records.store("google_drive_schedule", {**SCHEDULE, "sync_started_at": "a"})
    row = await read(records, key)
    await records.write_elsewhere(sync_started_at="b")
    patch: Any = lambda current: {**current, "sync_started_at": None} if current["sync_started_at"] == "a" else None  # noqa: E731
    assert await patch_schedule_row(records.session, key, row, patch) == "left"
    assert (await records.stored())["sync_started_at"] == "b"

  async def test_answers_gone_for_a_record_removed_meanwhile(self, records: Records, key: ScheduleKey) -> None:
    await records.store("google_drive_schedule", SCHEDULE)
    row = await read(records, key)
    await records.remove()
    assert await patch_schedule_row(records.session, key, row, lambda current: current) == "gone"

  async def test_answers_lost_when_every_try_loses(self, records: Records, key: ScheduleKey) -> None:
    await records.store("google_drive_schedule", SCHEDULE)
    row = await read(records, key)
    await records.write_elsewhere(hour_local=1)
    records.after_read(lambda: records.write_elsewhere(hour_local=2), every=True)
    assert await patch_schedule_row(records.session, key, row, lambda current: {**current, "consecutive_failures": 9}) == "lost"
    assert "consecutive_failures" not in await records.stored()


class TestManualRun:
  async def test_claims_runs_and_releases_on_the_schedule_as_it_is_then(self, records: Records, key: ScheduleKey, log: LogSpy) -> None:
    await records.store("google_drive_schedule", {**SCHEDULE, "consecutive_failures": 1, "hour_local": 5})

    async def sync() -> str:
      held = await records.stored()
      assert (held["sync_started_by"], ago(minutes=1) < held["sync_started_at"] <= ago()) == ("manual", True)
      # The person moves the hour while the backup runs.
      await records.write_elsewhere(hour_local=7)
      return "done"

    assert await with_manual_run_claim(records.session, key, sync) == "done"
    assert await records.stored() == {**SCHEDULE, "consecutive_failures": 1, "hour_local": 7, "sync_started_at": None, "sync_started_by": None}
    assert log.lines == []

  @staticmethod
  async def never() -> str:
    raise AssertionError("must not run")

  async def test_is_busy_while_the_nightly_run_holds_the_destination(self, records: Records, key: ScheduleKey) -> None:
    held = {**SCHEDULE, "sync_started_at": ago(minutes=2), "sync_started_by": "cron"}
    await records.store("google_drive_schedule", held)
    assert await with_manual_run_claim(records.session, key, self.never) is None
    assert await records.stored() == held

  async def test_is_busy_when_another_run_claims_right_after_the_read(self, records: Records, key: ScheduleKey) -> None:
    await records.store("google_drive_schedule", SCHEDULE)
    records.after_read(lambda: records.write_elsewhere(sync_started_at=ago(), sync_started_by="cron"))
    assert await with_manual_run_claim(records.session, key, self.never) is None
    assert (await records.stored())["sync_started_by"] == "cron"

  async def test_releases_the_claim_when_the_sync_raises(self, records: Records, key: ScheduleKey) -> None:
    await records.store("google_drive_schedule", SCHEDULE)

    async def sync() -> str:
      raise RuntimeError("Drive quota exceeded")

    with pytest.raises(RuntimeError, match="Drive quota exceeded"):
      await with_manual_run_claim(records.session, key, sync)
    assert (await records.stored())["sync_started_at"] is None

  async def test_says_when_the_release_does_not_land(self, records: Records, key: ScheduleKey, log: LogSpy) -> None:
    await records.store("google_drive_schedule", SCHEDULE)

    async def sync() -> str:
      await records.write_elsewhere(hour_local=1)
      records.after_read(lambda: records.write_elsewhere(hour_local=2), every=True)
      return "done"

    assert await with_manual_run_claim(records.session, key, sync) == "done"
    about = {"companyId": str(key.company_id), "scheduleKey": "google_drive_schedule"}
    assert log.lines == [("error", ("backup run claim not released: the schedule record kept changing", None, about))]

  async def test_only_warns_when_the_destination_was_disconnected(self, records: Records, key: ScheduleKey, log: LogSpy) -> None:
    await records.store("google_drive_schedule", SCHEDULE)

    async def sync() -> str:
      await records.remove()
      return "done"

    await with_manual_run_claim(records.session, key, sync)
    [(level, (message, _))] = log.lines
    assert (level, message) == ("warn", "backup run claim not released: the schedule record was removed")

  async def test_just_runs_without_a_schedule_record(self, records: Records, key: ScheduleKey) -> None:
    async def sync() -> str:
      return "done"

    assert await with_manual_run_claim(records.session, key, sync) == "done"
    assert await records.keys() == []

  async def test_self_hosted_a_manual_run_of_hours_is_still_running(self, records: Records, key: ScheduleKey, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SELF_HOSTED", "true")
    await records.store("google_drive_schedule", {**SCHEDULE, "sync_started_at": ago(hours=3), "sync_started_by": "manual"})
    assert await with_manual_run_claim(records.session, key, self.never) is None
