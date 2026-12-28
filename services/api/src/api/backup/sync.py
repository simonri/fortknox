"""One backup of a company to one destination (port of src/extensions/general/cloud-backup/lib/sync.ts):

  <company>/Arkiv <år>.zip   one per räkenskapsår
  <company>/Grunddata.zip    registers, SIE originals, audit trail
  <company>/LÄSMIG.txt       folder map

Every file carries a fingerprint (counts and latest timestamps); only a file whose fingerprint changed is built and
uploaded again, over the old one. What is stored is recorded after every upload, so a run that is cut off is gone on with
by the next. The archives are read through a session of their own (api.reports.full_archive_export)."""

import hashlib
import json
import re
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import partial
from typing import Any, Final, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.backup.cloud_provider import CloudScopeMissingError, CloudTokenRefreshError, FileBytes
from api.backup.crypto import decrypt_token
from api.backup.providers import CloudStorageProvider
from api.backup.schedule import epoch_ms, iso
from api.backup.types import CloudConnection, CloudFileState, CloudLastSync, CloudReauthReason
from api.companies.branding_config import get_branding
from api.reports import archive_readme, full_archive_export

# Per file, not per backup. Memory does not grow with it, as an archive is sent while it is written; what a large one costs
# is the time to build and send it inside one run.
SIZE_LIMIT_BYTES: Final = 300 * 1024 * 1024
# Raise it to have every file uploaded again when the archives' format changes.
ARCHIVE_FORMAT_VERSION: Final = 3

type SyncFailureReason = Literal["not_connected", "needs_reauth", "archive_too_large", "upload_failed", "internal", "deferred"]


@dataclass(frozen=True, slots=True)
class SyncDone:
  last_sync: CloudLastSync
  web_view_link: str
  uploaded_count: int
  skipped_count: int


@dataclass(frozen=True, slots=True)
class SyncFailed:
  """'deferred' is no failure: `start_deadline` passed between two files, the finished ones are kept, and the next run
  goes on from there."""

  reason: SyncFailureReason
  message: str
  size_bytes: int | None = None
  size_limit_bytes: int | None = None
  reauth_reason: CloudReauthReason | None = None


@dataclass(frozen=True, slots=True)
class _Period:
  id: UUID
  period_start: date
  period_end: date


@dataclass(slots=True)
class _Stats:
  """What a file's fingerprint is made of."""

  entry_count: int = 0
  entries_changed_at: datetime | None = None
  doc_count: int = 0
  doc_bytes: int = 0
  docs_added_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class _PlannedFile:
  key: str
  kind: Literal["period", "base", "readme"]
  name: str
  content_type: str
  fingerprint: str
  include_documents: bool
  generate: FileBytes
  period_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class _Company:
  name: str
  org_number: str | None
  label: str


class _TooLargeError(Exception):
  def __init__(self, what: str, size_bytes: int) -> None:
    super().__init__(f"{what} exceeds size limit")
    self.size_bytes = size_bytes


class _HashedReads:
  """A file's bytes, with the SHA-256 of what was read of them. A provider that has to send a file over reads it again from
  its first byte, so `sha256` is the latest read's: None while that read has not reached the end."""

  def __init__(self, source: FileBytes) -> None:
    self._source = source
    self.sha256: str | None = None

  def __call__(self) -> AsyncIterator[bytes]:
    self.sha256 = None
    return self._read()

  async def _read(self) -> AsyncIterator[bytes]:
    digest = hashlib.sha256()
    source = self._source()
    try:
      async for chunk in source:
        digest.update(chunk)
        yield chunk
    finally:
      if isinstance(source, AsyncGenerator):
        await source.aclose()
    self.sha256 = digest.hexdigest()


def _now() -> datetime:
  return datetime.now(UTC)


async def perform_sync(
  session: AsyncSession,
  *,
  company_id: UUID,
  user_id: UUID,
  origin: str,
  provider: CloudStorageProvider,
  include_documents: bool,
  allow_document_fallback: bool = False,
  start_deadline: int | None = None,
) -> SyncDone | SyncFailed:
  """performSync: build the company's archives and upload those that changed. `allow_document_fallback` builds a file over
  the size limit without its documents instead of failing. No file is started after `start_deadline` (epoch ms).

  Commits each record as it is written, so that a run ended halfway keeps the files it finished, and before the uploads, so
  that no transaction stands open while an archive is sent."""
  keys = provider.keys

  async def save(key: str, value: CloudConnection | CloudLastSync) -> None:
    await _save_record(session, company_id, user_id, key, value)
    await session.commit()

  connection: CloudConnection | None = await _load_record(session, company_id, keys.connection)
  if not connection:
    return SyncFailed("not_connected", f"{provider.label} not connected")

  async def flag_needs_reauth(current: CloudConnection, reason: CloudReauthReason, message: str) -> SyncFailed:
    """The cron stops retrying a flagged connection, and the page asks to reconnect. A connection flagged already keeps its
    `needs_reauth_at`: the cron mails once per incident, told apart by it."""
    since = current.get("needs_reauth_at") if current.get("status") == "needs_reauth" else None
    await save(keys.connection, {**current, "status": "needs_reauth", "needs_reauth_at": since or iso(_now()), "needs_reauth_reason": reason})
    return SyncFailed("needs_reauth", message, reauth_reason=reason)

  async def scope_missing(current: CloudConnection) -> SyncFailed:
    return await flag_needs_reauth(current, "missing_scope", f"{provider.label} access was granted without the storage permission; reconnect required")

  try:
    access_token = await provider.refresh_access_token(decrypt_token(connection["refresh_token_encrypted"]), origin)
  except CloudTokenRefreshError as err:
    # Any other refusal (network, 5xx) passes, and is worth trying again.
    if not err.is_invalid_grant:
      raise
    return await flag_needs_reauth(connection, "token_revoked", f"{provider.label} authorization expired; reconnect required")

  company = await _company_info(session, company_id)
  try:
    prepared = await provider.prepare_target(access_token=access_token, connection=connection, company_label=company.label)
  except CloudScopeMissingError:
    return await scope_missing(connection)
  target, patch = prepared.target, prepared.connection_patch
  if patch or connection.get("status") == "needs_reauth":
    connection = {**connection, **(patch or {}), "status": "active"}  # type: ignore[typeddict-item]
    connection.pop("needs_reauth_at", None)
    connection.pop("needs_reauth_reason", None)
    await save(keys.connection, connection)

  try:
    planned = await _plan(session, company_id, company, include_documents=include_documents, allow_document_fallback=allow_document_fallback)
  except _TooLargeError as err:
    return SyncFailed("archive_too_large", str(err), size_bytes=err.size_bytes, size_limit_bytes=SIZE_LIMIT_BYTES)

  previous: CloudLastSync = await _load_record(session, company_id, keys.last_sync) or {}
  await session.commit()
  # What is recorded holds only for the destination it was written to. In a new folder (the old one trashed, the company
  # renamed in Dropbox) or another account no file is there, so none is unchanged.
  account = previous.get("account_email")
  same_destination = previous.get("folder_id") == target.folder_id and (not account or account == connection["account_email"])
  stored = {_file_key(file): file for file in previous.get("files") or ()} if same_destination else {}

  async def persist_snapshot() -> CloudLastSync:
    files = list(stored.values())
    last_sync: CloudLastSync = {
      "at": iso(_now()),
      "folder_id": target.folder_id,
      "web_view_link": target.web_view_link,
      "account_email": connection["account_email"],
      "files": files,
      "total_size_bytes": sum(file["size_bytes"] for file in files),
    }
    await save(keys.last_sync, last_sync)
    return last_sync

  uploaded_count = skipped_count = 0
  for plan in planned:
    before = stored.get(plan.key)
    same_name = before is not None and before["file_name"] == plan.name
    if before is not None and same_name and before["fingerprint"] == plan.fingerprint:
      skipped_count += 1
      continue
    if start_deadline is not None and epoch_ms(_now()) >= start_deadline:
      return SyncFailed("deferred", f"time budget reached after {uploaded_count} file(s); the next run resumes")

    data = _HashedReads(plan.generate)
    try:
      uploaded = await provider.put_file(
        access_token=access_token,
        target=target,
        name=plan.name,
        # Not a file of another name: the archive of a fiscal year that changed shape must not go over the old one's.
        previous_id=(before["file_id"] or None) if before is not None and same_name else None,
        data=data,
        content_type=plan.content_type,
      )
    except CloudScopeMissingError:
      return await scope_missing(connection)
    if data.sha256 is None:
      raise RuntimeError(f"{provider.label} stored {plan.name} without reading it to its end")

    state: CloudFileState = {
      "kind": plan.kind,
      "file_id": uploaded.id,
      "file_name": uploaded.name,
      "size_bytes": uploaded.size_bytes,
      "fingerprint": plan.fingerprint,
      "sha256": data.sha256,
      "included_documents": plan.include_documents,
      "uploaded_at": iso(_now()),
    }
    if plan.period_id is not None:
      state["period_id"] = str(plan.period_id)
    stored[plan.key] = state
    uploaded_count += 1
    await persist_snapshot()

  # A fiscal year removed since has no file planned.
  for key in stored.keys() - {plan.key for plan in planned}:
    del stored[key]
  return SyncDone(await persist_snapshot(), target.web_view_link, uploaded_count, skipped_count)


def _file_key(file: CloudFileState) -> str:
  return f"period:{file.get('period_id')}" if file["kind"] == "period" else file["kind"]


def arkiv_file_name(period_start: date, period_end: date) -> str:
  """arkivFileName: `Arkiv 2024.zip` for a calendar year, the full dates for a broken one."""
  year = period_start.year
  if (period_start, period_end) == (date(year, 1, 1), date(year, 12, 31)):
    return f"Arkiv {period_start:%Y}.zip"
  return f"Arkiv {period_start.isoformat()}_{period_end.isoformat()}.zip"


def _fingerprint(*parts: object) -> str:
  def spell(part: object) -> str:
    if isinstance(part, datetime):
      return part.astimezone(UTC).isoformat()
    return "" if part is None else str(part)

  return "|".join([f"v{ARCHIVE_FORMAT_VERSION}", *map(spell, parts)])


async def _plan(session: AsyncSession, company_id: UUID, company: _Company, *, include_documents: bool, allow_document_fallback: bool) -> list[_PlannedFile]:
  """The files a full backup consists of, in upload order. Raises _TooLargeError."""

  def with_documents(stats: _Stats, what: str) -> bool:
    size = full_archive_export.ARCHIVE_OVERHEAD_BYTES + stats.doc_bytes
    if not include_documents or size <= SIZE_LIMIT_BYTES:
      return include_documents
    if not allow_document_fallback:
      raise _TooLargeError(what, size)
    return False

  periods, stats_by_period, base = await _read_stats(session, company_id)
  planned: list[_PlannedFile] = []
  for period in periods:
    stats = stats_by_period[period.id]
    documents = with_documents(stats, f"Archive for {period.period_start}..{period.period_end}")
    planned.append(
      _PlannedFile(
        key=f"period:{period.id}",
        kind="period",
        name=arkiv_file_name(period.period_start, period.period_end),
        content_type="application/zip",
        fingerprint=_fingerprint(stats.entry_count, stats.entries_changed_at, stats.doc_count, stats.docs_added_at, f"docs:{int(documents)}"),
        include_documents=documents,
        generate=partial(full_archive_export.stream_full_archive, company_id, scope="period", period_id=period.id, include_documents=documents),
        period_id=period.id,
      )
    )

  documents = with_documents(base, "Grunddata archive")
  # Every change of the registers is in the audit log.
  audited_at = await _latest_audit_at(session, company_id)
  planned.append(
    _PlannedFile(
      key="base",
      kind="base",
      name="Grunddata.zip",
      content_type="application/zip",
      fingerprint=_fingerprint(audited_at, base.doc_count, base.docs_added_at, f"docs:{int(documents)}"),
      include_documents=documents,
      generate=partial(full_archive_export.stream_base_data_archive, company_id, include_documents=documents),
    )
  )

  # No date in the text, so it is uploaded again only when the text or the company's name changes.
  readme = archive_readme.build_drive_folder_readme(
    company_name=company.name, org_number=company.org_number, generated_at="", app_name=get_branding().app_name
  ).encode()

  async def read_readme() -> AsyncIterator[bytes]:
    yield readme

  planned.append(
    _PlannedFile(
      key="readme",
      kind="readme",
      name="LÄSMIG.txt",
      content_type="text/plain",
      fingerprint=_fingerprint(hashlib.sha256(readme).hexdigest()[:16]),
      include_documents=True,
      generate=read_readme,
    )
  )
  return planned


_BOOKED = "e.company_id = :company_id AND e.status IN ('posted', 'reversed')"


async def _read_stats(session: AsyncSession, company_id: UUID) -> tuple[list[_Period], dict[UUID, _Stats], _Stats]:
  """The fiscal years, what each one's archive holds, and what Grunddata holds: the documents of no booked entry."""

  async def rows(statement: str) -> list[Any]:
    return list(await session.execute(text(statement), {"company_id": company_id}))

  periods = [
    _Period(row.id, row.period_start, row.period_end)
    for row in await rows("SELECT id, period_start, period_end FROM fiscal_periods WHERE company_id = :company_id ORDER BY period_start")
  ]
  by_period = {period.id: _Stats() for period in periods}
  base = _Stats()

  # Inline rättelse and dimension retag rewrite lines without touching the entry's row, so their logs tell that a year's
  # lines changed.
  for row in await rows(f"""
    SELECT e.fiscal_period_id, count(*) AS entries, greatest(max(e.updated_at), max(l.changed_at)) AS changed_at
    FROM journal_entries e
    LEFT JOIN (
      SELECT journal_entry_id, max(created_at) AS changed_at
      FROM (
        SELECT journal_entry_id, created_at FROM journal_entry_rattelse_log WHERE company_id = :company_id
        UNION ALL
        SELECT journal_entry_id, created_at FROM dimension_retag_log WHERE company_id = :company_id
      ) changes
      GROUP BY journal_entry_id
    ) l ON l.journal_entry_id = e.id
    WHERE {_BOOKED}
    GROUP BY e.fiscal_period_id
  """):
    if stats := by_period.get(row.fiscal_period_id):
      stats.entry_count, stats.entries_changed_at = row.entries, row.changed_at

  for row in await rows(f"""
    SELECT p.id AS period_id, count(*) AS docs, coalesce(sum(d.file_size_bytes), 0) AS bytes, max(d.created_at) AS added_at
    FROM document_attachments d
    LEFT JOIN journal_entries e ON e.id = d.journal_entry_id AND {_BOOKED}
    LEFT JOIN fiscal_periods p ON p.id = e.fiscal_period_id AND p.company_id = :company_id
    WHERE d.company_id = :company_id
    GROUP BY p.id
  """):
    stats = by_period.get(row.period_id, base)
    stats.doc_count, stats.doc_bytes, stats.docs_added_at = row.docs, int(row.bytes), row.added_at
  return periods, by_period, base


async def _latest_audit_at(session: AsyncSession, company_id: UUID) -> datetime | None:
  """extension_data holds, among others, this backup's own records: counting those, every finished backup would have
  Grunddata uploaded again by the next."""
  return await session.scalar(
    text("""
      SELECT created_at FROM audit_log WHERE company_id = :company_id AND table_name <> 'extension_data'
      ORDER BY created_at DESC, id DESC LIMIT 1
    """),
    {"company_id": company_id},
  )


async def _load_record(session: AsyncSession, company_id: UUID, key: str) -> Any:
  return await session.scalar(
    text("SELECT value FROM extension_data WHERE company_id = :company_id AND extension_id = 'cloud-backup' AND key = :key"),
    {"company_id": company_id, "key": key},
  )


async def _save_record(session: AsyncSession, company_id: UUID, user_id: UUID, key: str, value: Any) -> None:
  await session.execute(
    text("""
      INSERT INTO extension_data (user_id, company_id, extension_id, key, value) VALUES (:user_id, :company_id, 'cloud-backup', :key, CAST(:value AS jsonb))
      ON CONFLICT (company_id, extension_id, key) DO UPDATE SET user_id = EXCLUDED.user_id, value = EXCLUDED.value
    """),
    {"user_id": user_id, "company_id": company_id, "key": key, "value": json.dumps(value)},
  )


async def _company_info(session: AsyncSession, company_id: UUID) -> _Company:
  found = await session.execute(text("SELECT company_name, org_number FROM company_settings WHERE company_id = :company_id"), {"company_id": company_id})
  row = found.one_or_none()
  name = (row.company_name if row else None) or "företag"
  org_number = (row.org_number if row else None) or None
  return _Company(name, org_number, re.sub(r"[\\/]", "-", f"{name} ({org_number or str(company_id)[:8]})"))
