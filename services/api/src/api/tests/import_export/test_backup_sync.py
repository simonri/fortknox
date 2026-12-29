"""Port of src/extensions/general/cloud-backup/lib/__tests__/sync.test.ts and sync-providers.test.ts: the sync on a real
company's rows and records. The archives (reports) and the provider's calls are stand-ins."""

import hashlib
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.backup import google_drive, google_oauth, sync
from api.backup.cloud_provider import (
  CloudScopeMissingError,
  CloudStorageKeys,
  CloudStorageProvider,
  CloudTarget,
  CloudTokenRefreshError,
  FileBytes,
  PreparedTarget,
  PutFileResult,
)
from api.backup.crypto import encrypt_token
from api.backup.google_drive import DriveFile, DriveFileGoneError, FileMeta, UploadResult
from api.backup.google_provider import google_drive_provider
from api.backup.sync import ARCHIVE_FORMAT_VERSION, SIZE_LIMIT_BYTES, SyncDone, SyncFailed, arkiv_file_name, perform_sync
from api.models.user import User
from api.reports import archive_readme, full_archive_export
from api.settings import settings
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, insert_posted_journal_entry
from api.tests.import_export.arcim import Fakes
from api.tests.import_export.backup_records import Records
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CONNECTION, LAST_SYNC = google_drive_provider.keys.connection, google_drive_provider.keys.last_sync
FILES = ["Arkiv 2024.zip", "Grunddata.zip", "LÄSMIG.txt"]
LATER = datetime(2100, 1, 1, tzinfo=UTC)
EARLIER = datetime(2000, 1, 1, tzinfo=UTC)


def connection(**over: Any) -> dict[str, Any]:
  stored = {"refresh_token_encrypted": encrypt_token("plain-refresh-token"), "account_email": "user@example.com", "connected_at": "2026-01-01T00:00:00.000Z"}
  return {**stored, "root_folder_id": "root-1", "company_folder_id": "company-1", **over}


async def read_all(data: FileBytes) -> bytes:
  """Read a file to its end, as a provider does to send it."""
  return b"".join([part async for part in data()])


def uploaded(file_id: str, name: str, size: int) -> UploadResult:
  return UploadResult(file_id, name, size, f"https://drive.google.com/file/d/{file_id}/view", None)


@dataclass
class Archives:
  """reports' archive builders: which archives were read, with what options."""

  periods: list[dict[str, Any]] = field(default_factory=list)
  bases: list[dict[str, Any]] = field(default_factory=list)
  year: Callable[[], bytes] = lambda: bytes(8)

  async def full(self, company_id: UUID, **options: Any) -> AsyncIterator[bytes]:
    self.periods.append({"company_id": company_id, **options})
    yield self.year()

  async def base(self, company_id: UUID, **options: Any) -> AsyncIterator[bytes]:
    self.bases.append({"company_id": company_id, **options})
    yield bytes(16)


class World:
  def __init__(self, session: AsyncSession, records: Records, fakes: Fakes, archives: Archives, period: UUID, entry: UUID) -> None:
    self.session, self.records, self.fakes, self.archives = session, records, fakes, archives
    self.period, self.entry = period, entry
    self.saves: list[tuple[str, dict[str, Any]]] = []

  async def run(self, provider: CloudStorageProvider = google_drive_provider, **options: Any) -> SyncDone | SyncFailed:
    given = {"origin": "https://app.test", "include_documents": True, **options}
    return await perform_sync(self.session, company_id=self.records.company, user_id=self.records.user_id, provider=provider, **given)

  async def done(self, provider: CloudStorageProvider = google_drive_provider, **options: Any) -> SyncDone:
    result = await self.run(provider, **options)
    assert isinstance(result, SyncDone), result
    return result

  async def failed(self, provider: CloudStorageProvider = google_drive_provider, **options: Any) -> SyncFailed:
    result = await self.run(provider, **options)
    assert isinstance(result, SyncFailed), result
    return result

  async def backed_up(self) -> None:
    """A finished backup, with nothing changed since."""
    await self.done()
    self.forget()

  def forget(self) -> None:
    self.saves.clear()
    self.archives.periods.clear()
    self.archives.bases.clear()
    for name in ("upload_file", "update_file", "get_file_meta", "ensure_folder"):
      getattr(self.fakes, name).calls.clear()

  def saved(self, key: str) -> list[dict[str, Any]]:
    return [value for at, value in self.saves if at == key]

  async def change(self, key: str, change: Callable[[dict[str, Any]], None]) -> None:
    value = await self.records.stored(key)
    change(value)
    await self.records.write_elsewhere(key, **value)

  @property
  def uploads(self) -> list[tuple[str, str]]:
    """Each new file: (folder, name)."""
    return [(args[1], args[2]) for args in self.fakes.upload_file.args]

  @property
  def updates(self) -> list[str]:
    """Each file written over, by id."""
    return [args[1] for args in self.fakes.update_file.args]

  async def document(self, size: int, *, entry: UUID | None, created_at: datetime = EARLIER) -> None:
    await self.session.execute(
      text("""
        INSERT INTO document_attachments (user_id, company_id, storage_path, file_name, file_size_bytes, mime_type, sha256_hash, journal_entry_id, created_at)
        VALUES (:u, :c, 'documents/kvitto.pdf', 'kvitto.pdf', :size, 'application/pdf', :sha, :e, :at)
      """),
      {"u": self.records.user_id, "c": self.records.company, "size": size, "sha": "a" * 64, "e": entry, "at": created_at},
    )

  async def rattelse(self, at: datetime) -> None:
    await self.session.execute(
      text("INSERT INTO journal_entry_rattelse_log (company_id, journal_entry_id, rattelse_type, actor, created_at) VALUES (:c, :e, 'lines', :u, :at)"),
      {"c": self.records.company, "e": self.entry, "u": self.records.user_id, "at": at},
    )

  async def retag(self, at: datetime) -> None:
    await self.session.execute(
      text("""
        INSERT INTO dimension_retag_log (company_id, journal_entry_id, line_id, old_dimensions, new_dimensions, actor, reason, created_at)
        SELECT :c, :e, id, '{}', '{"1": "100"}', :u, 'Kostnadsställe', :at FROM journal_entry_lines WHERE journal_entry_id = :e LIMIT 1
      """),
      {"c": self.records.company, "e": self.entry, "u": self.records.user_id, "at": at},
    )

  async def audit(self, table: str, at: datetime) -> None:
    await self.session.execute(
      text("INSERT INTO audit_log (user_id, company_id, action, table_name, created_at) VALUES (:u, :c, 'UPDATE', :t, :at)"),
      {"u": self.records.user_id, "c": self.records.company, "t": table, "at": at},
    )


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  monkeypatch.setattr(session, "commit", session.flush)
  for name, value in {"GOOGLE_CLIENT_ID": "id", "GOOGLE_CLIENT_SECRET": "secret", "CREDENTIALS_ENCRYPTION_KEY": "the-deployments-secret"}.items():
    monkeypatch.setattr(settings, name, value)
  await session.execute(
    text("""
      INSERT INTO company_settings (user_id, company_id, company_name, org_number) VALUES (:u, :c, 'Testbolag AB', '556000-0000')
      ON CONFLICT (company_id) DO UPDATE SET company_name = EXCLUDED.company_name, org_number = EXCLUDED.org_number
    """),
    {"u": user.id, "c": company},
  )
  period = await insert_fiscal_period(session, user.id, company, period_start=date(2024, 1, 1), period_end=date(2024, 12, 31), name="2024")
  entry = await insert_posted_journal_entry(session, Seeded(user.id, company, period), voucher_number=1, entry_date=date(2024, 6, 1))

  fakes, archives = Fakes(monkeypatch), Archives()
  monkeypatch.setattr(full_archive_export, "stream_full_archive", archives.full)
  monkeypatch.setattr(full_archive_export, "stream_base_data_archive", archives.base)
  monkeypatch.setattr(archive_readme, "build_drive_folder_readme", lambda **_: "README TEXT")

  async def upload(_token: str, _folder: str, name: str, data: FileBytes, _type: str) -> UploadResult:
    return uploaded(f"created-{name}", name, len(await read_all(data)))

  async def update(_token: str, file_id: str, data: FileBytes, _type: str) -> UploadResult:
    return uploaded(file_id, file_id.removeprefix("created-"), len(await read_all(data)))

  fakes.patch(google_oauth, "refresh_access_token", "fresh-token")
  fakes.patch(google_drive, "get_file_meta", lambda _token, folder: FileMeta(folder, "Testbolag", trashed=False))
  fakes.patch(google_drive, "ensure_folder")
  fakes.patch(google_drive, "upload_file", upload)
  fakes.patch(google_drive, "update_file", update)
  world = World(session, Records(session, company, user.id, monkeypatch), fakes, archives, period, entry)
  real_save = sync._save_record

  async def save(session: AsyncSession, company_id: UUID, user_id: UUID, key: str, value: Any) -> None:
    world.saves.append((key, {**value, "files": list(value["files"])} if "files" in value else dict(value)))
    await real_save(session, company_id, user_id, key, value)

  monkeypatch.setattr(sync, "_save_record", save)
  return world


@pytest_asyncio.fixture
async def drive(world: World) -> World:
  """Connected to Google Drive."""
  await world.records.store(CONNECTION, connection())
  return world


class TestNeedsReauth:
  async def test_flags_the_connection_when_google_answers_400_invalid_grant(self, drive: World) -> None:
    drive.fakes.refresh_access_token.answer = CloudTokenRefreshError(
      "Google", 400, '{"error":"invalid_grant","error_description":"Token has been expired or revoked."}'
    )
    result = await drive.failed()
    assert (result.reason, result.reauth_reason) == ("needs_reauth", "token_revoked")
    [(key, value)] = drive.saves
    assert (key, value["status"], value["needs_reauth_reason"], value["account_email"]) == (CONNECTION, "needs_reauth", "token_revoked", "user@example.com")
    assert isinstance(value["needs_reauth_at"], str)
    assert drive.archives.periods == drive.uploads == []

  async def test_raises_a_transient_refresh_failure_without_flagging(self, drive: World) -> None:
    drive.fakes.refresh_access_token.answer = CloudTokenRefreshError("Google", 500, "Internal Server Error")
    with pytest.raises(CloudTokenRefreshError, match="500"):
      await drive.run()
    assert drive.saves == []

  async def test_clears_a_stale_flag_with_its_reason_after_a_successful_refresh(self, world: World) -> None:
    flagged = connection(status="needs_reauth", needs_reauth_at="2026-07-01T03:00:00.000Z", needs_reauth_reason="missing_scope")
    await world.records.store(CONNECTION, flagged)
    await world.done()
    [value] = world.saved(CONNECTION)
    assert value["status"] == "active"
    assert not {"needs_reauth_at", "needs_reauth_reason"} & value.keys()

  async def test_not_connected(self, world: World) -> None:
    assert (await world.failed()).reason == "not_connected"
    assert world.fakes.refresh_access_token.calls == []


class TestAGrantWithoutTheDriveScope:
  REFUSED = CloudScopeMissingError("Google Drive", "Drive API 403: Request had insufficient authentication scopes.")

  async def test_flags_it_when_the_first_drive_call_is_refused(self, world: World) -> None:
    """The production shape: connected, never got a folder, refused every night."""
    await world.records.store(CONNECTION, connection(root_folder_id=None, company_folder_id=None))
    world.fakes.ensure_folder.answer = self.REFUSED
    result = await world.failed()
    assert (result.reason, result.reauth_reason) == ("needs_reauth", "missing_scope")
    [(key, value)] = world.saves
    assert (key, value["status"], value["needs_reauth_reason"], value["account_email"]) == (CONNECTION, "needs_reauth", "missing_scope", "user@example.com")
    assert isinstance(value["needs_reauth_at"], str)
    assert world.archives.periods == []

  async def test_flags_it_when_an_upload_is_refused(self, drive: World) -> None:
    drive.fakes.upload_file.answer = self.REFUSED
    result = await drive.failed()
    assert (result.reason, result.reauth_reason) == ("needs_reauth", "missing_scope")
    assert drive.saved(CONNECTION)[0]["needs_reauth_reason"] == "missing_scope"

  async def test_keeps_the_time_of_an_incident_already_flagged(self, world: World) -> None:
    since = "2026-07-01T03:00:00.000Z"
    await world.records.store(CONNECTION, connection(status="needs_reauth", needs_reauth_at=since, needs_reauth_reason="missing_scope"))
    world.fakes.get_file_meta.answer = self.REFUSED
    await world.run()
    assert world.saves[0][1]["needs_reauth_at"] == since

  async def test_an_ordinary_drive_failure_is_raised_and_leaves_the_connection(self, drive: World) -> None:
    drive.fakes.get_file_meta.answer = RuntimeError("Drive API 500: backend error")
    with pytest.raises(RuntimeError, match="500"):
      await drive.run()
    assert drive.saves == []


class TestStartDeadline:
  async def test_starts_no_archive_once_it_has_passed(self, drive: World) -> None:
    assert (await drive.failed(start_deadline=1)).reason == "deferred"
    assert drive.archives.periods == drive.uploads == drive.saves == []

  async def test_keeps_the_archives_finished_before_it_and_stops_at_the_next(self, drive: World, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1000.0
    monkeypatch.setattr(sync, "_now", lambda: datetime.fromtimestamp(now, UTC))

    def slow() -> bytes:
      """Building the year's archive takes longer than the time left."""
      nonlocal now
      now += 200
      return bytes(8)

    drive.archives.year = slow
    assert (await drive.failed(start_deadline=1_100_000)).reason == "deferred"
    assert (len(drive.uploads), drive.archives.bases) == (1, [])
    [snapshot] = drive.saved(LAST_SYNC)
    assert len(snapshot["files"]) == 1
    drive.forget()
    # The next run goes on from there.
    assert (await drive.done()).uploaded_count == 2

  async def test_an_up_to_date_backup_finishes_whatever_the_deadline(self, drive: World) -> None:
    await drive.backed_up()
    assert (await drive.done(start_deadline=1)).uploaded_count == 0


class TestOneArchivePerFiscalYear:
  async def test_the_backups_own_records_are_no_change_of_grunddata(self, drive: World) -> None:
    await drive.backed_up()
    await drive.audit("extension_data", LATER)
    assert (await drive.done()).uploaded_count == 0
    await drive.audit("customers", LATER)
    assert (await drive.done()).uploaded_count == 1
    assert drive.updates == ["created-Grunddata.zip"]

  async def test_the_first_backup_uploads_every_file(self, drive: World) -> None:
    result = await drive.done()
    assert (result.uploaded_count, result.skipped_count) == (3, 0)
    assert result.web_view_link == "https://drive.google.com/drive/folders/company-1"
    assert drive.uploads == [("company-1", name) for name in FILES]
    company = drive.records.company
    assert drive.archives.periods == [{"company_id": company, "scope": "period", "period_id": drive.period, "include_documents": True}]
    assert drive.archives.bases == [{"company_id": company, "include_documents": True}]

    # One snapshot per upload, and the final one.
    snapshots = drive.saved(LAST_SYNC)
    assert [len(snapshot["files"]) for snapshot in snapshots] == [1, 2, 3, 3]
    final = await drive.records.stored(LAST_SYNC)
    assert final == snapshots[-1] == result.last_sync
    assert final["total_size_bytes"] == 8 + 16 + len("README TEXT")
    year, base, readme = final["files"]
    assert (year["kind"], year["period_id"], year["included_documents"]) == ("period", str(drive.period), True)
    assert year["sha256"] == hashlib.sha256(bytes(8)).hexdigest()
    entry_changed = await drive.session.scalar(text("SELECT updated_at FROM journal_entries WHERE id = :id"), {"id": drive.entry})
    audited = await drive.session.scalar(
      text("SELECT max(created_at) FROM audit_log WHERE company_id = :c AND table_name <> 'extension_data'"), {"c": drive.records.company}
    )
    version = f"v{ARCHIVE_FORMAT_VERSION}"
    assert year["fingerprint"] == f"{version}|1|{entry_changed.isoformat()}|0||docs:1"
    assert base["fingerprint"] == f"{version}|{audited.isoformat()}|0||docs:1"
    assert readme["fingerprint"] == f"{version}|{hashlib.sha256(b'README TEXT').hexdigest()[:16]}"
    assert "period_id" not in base

  async def test_builds_each_archive_only_while_the_provider_reads_it(self, drive: World) -> None:
    built_before: list[int] = []

    async def upload(_token: str, _folder: str, name: str, data: FileBytes, _type: str) -> UploadResult:
      built_before.append(len(drive.archives.periods) + len(drive.archives.bases))
      return uploaded(name, name, len(await read_all(data)))

    drive.fakes.upload_file.answer = upload
    await drive.done()
    assert built_before == [0, 1, 2]

  async def test_records_the_hash_of_the_read_that_was_stored_when_a_file_is_read_twice(self, drive: World) -> None:
    drive.archives.year = lambda: bytes([len(drive.archives.periods)]) * 8

    async def sent_over(_token: str, _folder: str, name: str, data: FileBytes, _type: str) -> UploadResult:
      """The checksum did not match the first time."""
      await read_all(data)
      return uploaded(name, name, len(await read_all(data)))

    drive.fakes.upload_file.once = [sent_over]
    result = await drive.done()
    assert result.last_sync["files"][0]["sha256"] == hashlib.sha256(bytes([2]) * 8).hexdigest()

  async def test_fails_rather_than_record_a_file_the_provider_did_not_read_to_its_end(self, drive: World) -> None:
    drive.fakes.upload_file.answer = uploaded("id", "Arkiv 2024.zip", 8)
    with pytest.raises(RuntimeError, match="without reading it to its end"):
      await drive.run()
    assert drive.saved(LAST_SYNC) == []

  async def test_does_not_record_the_hash_of_an_earlier_read_for_one_that_was_cut_off(self, drive: World) -> None:
    async def cut_off(_token: str, _folder: str, name: str, data: FileBytes, _type: str) -> UploadResult:
      await read_all(data)
      data()
      return uploaded(name, name, 8)

    drive.fakes.upload_file.answer = cut_off
    with pytest.raises(RuntimeError, match="without reading it to its end"):
      await drive.run()

  async def test_skips_every_file_when_nothing_changed(self, drive: World) -> None:
    await drive.backed_up()
    # A record from before the account was stored is trusted, and then stamped.
    await drive.change(LAST_SYNC, lambda value: value.update(account_email=None))
    result = await drive.done()
    assert (result.uploaded_count, result.skipped_count) == (0, 3)
    assert drive.archives.periods == drive.archives.bases == drive.uploads == drive.updates == []
    [snapshot] = drive.saved(LAST_SYNC)
    assert snapshot["account_email"] == "user@example.com"

  async def test_uploads_everything_again_to_another_account_with_the_same_path(self, drive: World) -> None:
    """Dropbox names the folder after the company alone, so another account has the same folder and none of the files."""
    await drive.backed_up()
    await drive.change(CONNECTION, lambda value: value.update(account_email="new@example.com"))
    result = await drive.done()
    assert (result.uploaded_count, result.skipped_count, drive.updates) == (3, 0, [])

  @pytest.mark.parametrize("log", [World.rattelse, World.retag])
  async def test_uploads_a_year_again_after_a_change_of_its_lines(self, drive: World, log: Any) -> None:
    """An inline rättelse and a dimension retag leave the entry's own row as it is."""
    await drive.backed_up()
    await log(drive, LATER)
    assert (await drive.done()).uploaded_count == 1
    assert drive.updates == ["created-Arkiv 2024.zip"]

  async def test_keeps_a_year_whose_line_changes_are_older_than_its_entries(self, drive: World) -> None:
    await drive.backed_up()
    await drive.rattelse(EARLIER)
    assert (await drive.done()).uploaded_count == 0

  async def test_writes_only_the_changed_year_over_the_old_one(self, drive: World) -> None:
    other = await insert_fiscal_period(
      drive.session, drive.records.user_id, drive.records.company, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025"
    )
    await drive.backed_up()
    await insert_posted_journal_entry(
      drive.session, Seeded(drive.records.user_id, drive.records.company, other), voucher_number=1, entry_date=date(2025, 2, 1), description="Nytt"
    )
    result = await drive.done()
    assert (result.uploaded_count, result.skipped_count) == (1, 3)
    assert (drive.updates, drive.uploads) == (["created-Arkiv 2025.zip"], [])

  async def test_uploads_a_new_file_for_one_the_person_deleted_in_drive(self, drive: World) -> None:
    await drive.backed_up()
    await drive.rattelse(LATER)
    drive.fakes.update_file.answer = DriveFileGoneError("gone")
    await drive.done()
    assert drive.uploads == [("company-1", "Arkiv 2024.zip")]

  async def test_uploads_everything_for_a_record_of_the_single_file_layout(self, drive: World) -> None:
    legacy = {"at": "2026-07-01T00:00:00Z", "folder_id": "company-1", "file_id": "legacy", "file_name": "arkiv_full_x.zip", "file_size_bytes": 123}
    await drive.records.store(LAST_SYNC, legacy)
    assert (await drive.done()).uploaded_count == 3
    assert drive.updates == []

  async def test_forgets_the_file_of_a_year_that_is_no_more(self, drive: World) -> None:
    await drive.backed_up()

    def add_old_year(value: dict[str, Any]) -> None:
      value["files"].append({**value["files"][0], "period_id": "gone", "file_name": "Arkiv 2019.zip"})

    await drive.change(LAST_SYNC, add_old_year)
    result = await drive.done()
    assert [file["file_name"] for file in result.last_sync["files"]] == FILES


class TestSizeLimitAndDocuments:
  async def test_fails_when_a_year_cannot_fit(self, drive: World) -> None:
    await drive.document(SIZE_LIMIT_BYTES, entry=drive.entry)
    result = await drive.failed()
    assert (result.reason, result.size_limit_bytes) == ("archive_too_large", SIZE_LIMIT_BYTES)
    assert result.size_bytes == SIZE_LIMIT_BYTES + full_archive_export.ARCHIVE_OVERHEAD_BYTES
    assert drive.uploads == []

  async def test_fails_when_the_documents_of_no_entry_cannot_fit(self, drive: World) -> None:
    await drive.document(SIZE_LIMIT_BYTES, entry=None)
    result = await drive.failed()
    assert (result.reason, result.message) == ("archive_too_large", "Grunddata archive exceeds size limit")

  async def test_builds_the_oversized_year_without_documents_with_the_fallback(self, drive: World) -> None:
    await drive.document(SIZE_LIMIT_BYTES, entry=drive.entry)
    result = await drive.done(allow_document_fallback=True)
    assert drive.archives.periods[0]["include_documents"] is False
    # Grunddata keeps its own.
    assert drive.archives.bases[0]["include_documents"] is True
    year = result.last_sync["files"][0]
    assert year["included_documents"] is False
    assert year["fingerprint"].endswith(f"|1|{EARLIER.isoformat()}|docs:0")

  async def test_no_file_has_documents_when_none_are_asked_for(self, drive: World) -> None:
    await drive.document(SIZE_LIMIT_BYTES, entry=drive.entry)
    await drive.done(include_documents=False)
    assert drive.archives.periods[0]["include_documents"] is drive.archives.bases[0]["include_documents"] is False


class TestTheDriveFolder:
  async def test_makes_the_folders_again_when_they_were_trashed(self, drive: World) -> None:
    drive.fakes.get_file_meta.answer = lambda _token, folder: FileMeta(folder, "x", trashed=True)
    drive.fakes.ensure_folder.once = [DriveFile("root-2", "gnubok"), DriveFile("company-2", "Testbolag AB (556000-0000)")]
    await drive.done()
    assert [args[1:] for args in drive.fakes.ensure_folder.args] == [("gnubok", None), ("Testbolag AB (556000-0000)", "root-2")]
    stored = await drive.records.stored(CONNECTION)
    assert (stored["root_folder_id"], stored["company_folder_id"]) == ("root-2", "company-2")
    assert drive.uploads[0][0] == "company-2"

  async def test_fills_the_new_folder_with_every_file(self, drive: World) -> None:
    await drive.backed_up()
    drive.fakes.get_file_meta.answer = lambda _token, folder: FileMeta(folder, "x", trashed=folder == "company-1")
    drive.fakes.ensure_folder.once = [DriveFile("company-2", "Testbolag AB")]
    assert (await drive.done()).uploaded_count == 3
    # Never over the old ids: those files are in the trashed folder.
    assert drive.updates == []
    assert {folder for folder, _ in drive.uploads} == {"company-2"}

  async def test_leaves_the_folders_alone_while_the_companys_is_there(self, drive: World) -> None:
    await drive.done()
    assert (len(drive.fakes.get_file_meta.calls), drive.fakes.ensure_folder.calls) == (1, [])


async def test_an_archive_is_named_after_its_year_or_the_dates_of_a_broken_one() -> None:
  assert arkiv_file_name(date(2024, 1, 1), date(2024, 12, 31)) == "Arkiv 2024.zip"
  assert arkiv_file_name(date(2024, 7, 1), date(2025, 6, 30)) == "Arkiv 2024-07-01_2025-06-30.zip"


# ── sync-providers.test.ts ───────────────────────────────────────────────────────────────────────────────────────


class FakeProvider(CloudStorageProvider):
  """Records what the sync asked it to do."""

  id = "dropbox"
  label = "dropbox"
  keys = CloudStorageKeys("dropbox_connection", "dropbox_last_sync", "dropbox_schedule")
  callback_path = "/oauth/dropbox/callback"

  def __init__(self) -> None:
    self.refreshes = 0
    self.refusal: Exception | None = None
    self.prepared = PreparedTarget(CloudTarget("folder-dropbox", "https://dropbox.test/folder"), None)
    self.puts: list[dict[str, Any]] = []

  def is_configured(self) -> bool:
    return True

  def build_authorization_url(self, origin: str, state: str) -> str:
    raise NotImplementedError

  async def exchange_code(self, origin: str, code: str) -> Any:
    raise NotImplementedError

  async def revoke(self, refresh_token: str, origin: str) -> None:
    raise NotImplementedError

  async def refresh_access_token(self, refresh_token: str, origin: str) -> str:
    assert (refresh_token, origin) == ("plain-refresh-token", "https://app.test")
    self.refreshes += 1
    if self.refusal:
      raise self.refusal
    return "fresh-token"

  async def prepare_target(self, **_: Any) -> PreparedTarget:
    return self.prepared

  async def put_file(self, **given: Any) -> PutFileResult:
    self.puts.append(given)
    return PutFileResult(f"dropbox:{given['name']}", given["name"], len(await read_all(given["data"])))


@pytest.fixture
def dropbox() -> FakeProvider:
  return FakeProvider()


class TestAnotherProvider:
  @pytest_asyncio.fixture(autouse=True)
  async def connected(self, world: World) -> None:
    await world.records.store("dropbox_connection", connection())

  async def test_reads_and_writes_only_its_own_records(self, world: World, dropbox: FakeProvider) -> None:
    await world.done(dropbox)
    assert {key for key, _ in world.saves} == {"dropbox_last_sync"}

  async def test_is_not_connected_when_only_the_other_one_is(self, drive: World, dropbox: FakeProvider) -> None:
    await drive.records.remove("dropbox_connection")
    assert (await drive.failed(dropbox)).reason == "not_connected"
    assert dropbox.refreshes == 0

  async def test_uploads_every_file_through_it_and_records_its_folder(self, world: World, dropbox: FakeProvider) -> None:
    result = await world.done(dropbox)
    assert (result.uploaded_count, result.web_view_link) == (3, "https://dropbox.test/folder")
    assert [put["name"] for put in dropbox.puts] == FILES
    assert {put["target"].folder_id for put in dropbox.puts} == {"folder-dropbox"}
    snapshot = await world.records.stored("dropbox_last_sync")
    assert (snapshot["web_view_link"], snapshot["folder_id"]) == ("https://dropbox.test/folder", "folder-dropbox")

  async def test_a_dead_token_flags_only_its_own_connection(self, drive: World, dropbox: FakeProvider) -> None:
    dropbox.refusal = CloudTokenRefreshError("Dropbox", 400, '{"error":"invalid_grant"}')
    assert (await drive.failed(dropbox)).reason == "needs_reauth"
    assert (await drive.records.stored("dropbox_connection"))["status"] == "needs_reauth"
    assert "status" not in await drive.records.stored(CONNECTION)
    assert {key for key, _ in drive.saves} == {"dropbox_connection"}

  async def test_raises_a_transient_refresh_failure(self, world: World, dropbox: FakeProvider) -> None:
    dropbox.refusal = CloudTokenRefreshError("Dropbox", 500, "Server Error")
    with pytest.raises(CloudTokenRefreshError, match="500"):
      await world.run(dropbox)
    assert world.saves == []

  async def test_keeps_what_the_provider_changed_in_the_connection(self, world: World, dropbox: FakeProvider) -> None:
    dropbox.prepared = PreparedTarget(CloudTarget("/Bolag", "https://dropbox.test/folder"), {"company_folder_path": "/Bolag"})
    await world.done(dropbox)
    assert (await world.records.stored("dropbox_connection"))["company_folder_path"] == "/Bolag"

  async def test_skips_unchanged_files_by_its_own_last_sync(self, world: World, dropbox: FakeProvider) -> None:
    await world.done(dropbox)
    dropbox.puts.clear()
    second = await world.done(dropbox)
    assert (second.uploaded_count, second.skipped_count, dropbox.puts) == (0, 3, [])

  async def test_passes_the_previous_file_only_while_its_name_is_the_same(self, world: World, dropbox: FakeProvider) -> None:
    await world.done(dropbox)
    assert [put["previous_id"] for put in dropbox.puts] == [None, None, None]
    dropbox.puts.clear()

    def stale(value: dict[str, Any]) -> None:
      value["files"][0]["fingerprint"] = "stale"
      value["files"][1]["file_name"] = "Annat.zip"

    await world.change("dropbox_last_sync", stale)
    await world.done(dropbox)
    assert [(put["name"], put["previous_id"]) for put in dropbox.puts] == [("Arkiv 2024.zip", "dropbox:Arkiv 2024.zip"), ("Grunddata.zip", None)]
