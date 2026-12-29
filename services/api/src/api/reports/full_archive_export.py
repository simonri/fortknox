"""The full archive (säkerhetsbackup) as a ZIP (port of src/lib/reports/full-archive-export.ts): SIE4, the reports, the underlag, the
master data, the behandlingshistorik and the systemdokumentation of one räkenskapsår or of the whole company.

- `generate_full_archive`: the ZIP held in memory, for callers with a size cap of their own (the MCP audit package).
- `stream_full_archive`: the same bytes produced while they are read, for the downloads and the cloud backup.
- `stream_base_data_archive`: the "Grunddata" that belongs to no single year, beside one period archive per räkenskapsår.
- `estimate_archive_size`: the size shown before a download.

The ledger part is read inside one SIE read lease before the first byte. The underlag files are read from storage after the lease,
when the writer reaches them and a few ahead of it, so memory holds a handful of files rather than the archive.

Which tables go in is archive_tables.py's contract. The sections Accounted read side by side are read one after another: they share
one session. A section that may fail runs in a savepoint, so what follows it still reads.
"""

import hashlib
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Final, Literal
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.audit_service import AuditLogCursor, AuditLogFilters, get_audit_log
from api.bookkeeping.rows import pg_error_message
from api.bookkeeping.storage_key import DocumentObjectDownload, download_company_folder_object, download_document_object
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.db import DBContext, set_session_context
from api.common.db.postgres import AsyncSessionMaker, create_async_sessionmaker
from api.common.js_error import js_slice
from api.common.js_json import js_stringify, to_js_value
from api.companies.branding_config import get_branding
from api.companies.scoping import scope_session
from api.invoices.delivery_evidence import export_invoice_delivery_evidence
from api.postgres import create_async_engine
from api.reconciliation.attachments_store import list_attachment_rows_in_range
from api.reports import balance_sheet, bokslutsbilagor, systemdokumentation, systemdokumentation_pdf, trial_balance, vat_declaration
from api.reports import general_ledger as ledger
from api.reports import income_statement as result
from api.reports import journal_register as register
from api.reports import sie_export as sie_file
from api.reports.app_version import current_app_version
from api.reports.archive_csv import balance_sheet_to_csv, general_ledger_to_csv, income_statement_to_csv, trial_balance_to_csv
from api.reports.archive_folder import (
  ArchiveContent,
  ArchiveFolder,
  ArchiveRead,
  ArchiveTooLargeError,
  DeflatedBytes,
  collect_bytes,
  deflated_json_array,
  deflated_json_array_elements,
  js_stringify_pretty,
  json_array,
  read_ahead,
)
from api.reports.archive_readme import build_archive_readme, build_drive_folder_readme
from api.reports.archive_tables import ARCHIVE_COVERED_ELSEWHERE_TABLES, ARCHIVE_EXCLUDED_TABLES, MASTER_DATA_DUMP_TABLES, Denormalize, MasterDataTableSpec, Via
from api.reports.repository import ReportRepository
from api.reports.system_rules import (
  ANNUAL_REPORT_RULES,
  ARCHIVE_RULES,
  BEHANDLINGSHISTORIK_RULES,
  INVOICE_NUMBER_RULES,
  SIE_IMPORT_RULES,
  SUPPLIER_INVOICE_ROUNDING_RULES,
  SUPPLIER_PAYMENT_RULES,
  VOUCHER_SERIES_RULES,
)
from api.reports.zip_writer import ZipPart
from api.sie import intake_storage
from api.sie import service as sie

__all__ = [
  "ARCHIVE_COVERED_ELSEWHERE_TABLES",
  "ARCHIVE_EXCLUDED_TABLES",
  "ARCHIVE_OVERHEAD_BYTES",
  "MASTER_DATA_DUMP_TABLES",
  "ArchiveScope",
  "ArchiveSizeEstimate",
  "ArchiveTooLargeError",
  "Denormalize",
  "MasterDataTableSpec",
  "Via",
  "estimate_archive_size",
  "generate_full_archive",
  "stream_base_data_archive",
  "stream_full_archive",
]

log = structlog.get_logger("full-archive")

type ArchiveScope = Literal["period", "all"]
type _DocumentMode = Literal["period", "all", "unlinked"]
type _Row = dict[str, Any]

STORAGE_READ_AHEAD: Final = 6
"""Storage reads kept in flight ahead of the ZIP writer: a document is at most 10 MB (a few older ones reach 20)."""

ARCHIVE_OVERHEAD_BYTES: Final = 8 * 1024 * 1024
"""SIE, reports, audit trail, system documentation, master data and the raw SIE files, in an estimate."""

_AUDIT_PAGE: Final = 500
_CHUNK: Final = 100
"""Ids per read of the audit rows by record, and the parents whose child rows are ordered together."""

_SHA256 = re.compile(r"[a-f0-9]{64}")
_UNSAFE_IN_FILE_NAME = re.compile(r'[\\/:*?"<>|]')


@dataclass(frozen=True, slots=True)
class ArchiveSizeEstimate:
  total_bytes: int
  document_bytes: int
  document_count: int


@dataclass(frozen=True, slots=True)
class _Options:
  scope: ArchiveScope
  period_id: str | None
  include_documents: bool
  max_bytes: int | None = None


_own_sessionmaker: AsyncSessionMaker | None = None


def _own_session() -> AbstractAsyncContextManager[AsyncSession]:
  """A session of the stream's own: the worker's in an actor, else one from an engine this module creates once."""
  from api.worker import SQLAlchemyMiddleware

  global _own_sessionmaker
  try:
    return SQLAlchemyMiddleware.get_async_session()
  except RuntimeError:
    pass
  if _own_sessionmaker is None:
    _own_sessionmaker = create_async_sessionmaker(create_async_engine("app"))
  return _own_sessionmaker()


async def generate_full_archive(
  session: AsyncSession,
  company_id: UUID,
  *,
  scope: ArchiveScope,
  period_id: UUID | str | None = None,
  include_documents: bool = True,
  max_bytes: int | None = None,
) -> bytes:
  """generateFullArchive: the whole ZIP, for a caller with a cap of its own. Past `max_bytes` the build stops with
  ArchiveTooLargeError, before the behandlingshistorik or the ZIP is held whole.

  `scope='period'`: `bokforing.se`, flat `rapporter/*`, `dokument/*`, `bilagor/*` and `revision/*` of one räkenskapsår.
  `scope='all'`: one SIE4 file per period under `sie/`, `rapporter/<period>/`, every document, the imported SIE files, the master
  data under `data/` and the whole behandlingshistorik."""
  options = _Options(scope, None if period_id is None else str(period_id), include_documents, max_bytes)
  archive = await sie.with_sie_period_read(session, company_id, "report_export", lambda: _build_full_archive(session, company_id, options))
  return await collect_bytes(archive.zip(), max_bytes)


async def stream_full_archive(
  company_id: UUID, *, scope: ArchiveScope, period_id: UUID | str | None = None, include_documents: bool = True
) -> AsyncIterator[bytes]:
  """streamFullArchive: the full archive as ZIP bytes, produced while they are read, so it has no size ceiling but time. The caller
  has authorized the reader: it reads as the server, through a session of its own (Accounted's service client), since the stream
  outlives the request's."""
  options = _Options(scope, None if period_id is None else str(period_id), include_documents)
  async for chunk in _stream(company_id, lambda session: _build_full_archive(session, company_id, options)):
    yield chunk


async def stream_base_data_archive(company_id: UUID, *, include_documents: bool = True) -> AsyncIterator[bytes]:
  """streamBaseDataArchive: the "Grunddata" archive of the per-räkenskapsår backup, everything no period archive carries: the master
  data, the imported SIE files, the unlinked and draft documents, the whole behandlingshistorik and the systemdokumentation."""
  async for chunk in _stream(company_id, lambda session: _build_base_data_archive(session, company_id, include_documents)):
    yield chunk


async def _stream(company_id: UUID, build: Callable[[AsyncSession], Awaitable[ArchiveFolder]]) -> AsyncIterator[bytes]:
  async with _own_session() as session:
    await set_session_context(session, DBContext(company_id=company_id, actor_type="system"))
    scope_session(session, company_id)
    archive = await sie.with_sie_period_read(session, company_id, "report_export", lambda: build(session))
    await session.commit()
  async for chunk in archive.zip():
    yield chunk


async def _build_full_archive(session: AsyncSession, company_id: UUID, options: _Options) -> ArchiveFolder:
  company = await _company(session, company_id)
  every_year = options.scope == "all"
  # A retained source can have documents and history before its first räkenskapsår: an archive of everything needs no period.
  periods = await _all_periods(session, company_id) if every_year else [await _single_period(session, company_id, options.period_id)]

  archive = ArchiveFolder()
  for period in periods:
    file = await sie_file.generate_sie_export(
      session, company_id, {"fiscal_period_id": period["id"], "company_name": company["company_name"] or "Unknown", "org_number": company["org_number"]}
    )
    archive.file(f"sie/{_period_label(period)}.se" if every_year else "bokforing.se", file)
    folder = archive.folder("rapporter")
    if every_year:
      folder = folder.folder(_period_label(period))
    await _write_reports(folder, session, company_id, period)
    await _write_bokslutsbilagor(folder, session, company_id, period["id"])

  if options.include_documents:
    await _write_documents(archive, session, company_id, options.scope, options.period_id)
    if periods:
      await _write_reconciliation_attachments(archive, session, company_id, periods)

  if every_year:
    await _write_sie_source_files(archive, session, company_id, options.include_documents)
    await _write_master_data(archive, session, company_id)

  revision = archive.folder("revision")
  budget = _AuditBudget(options.max_bytes) if options.max_bytes is not None else None
  history = await (_all_audit_json(session, company_id, budget) if every_year else _period_audit_json(session, company_id, periods[0], budget))
  revision.file("behandlingshistorik.json", history)
  revision.file("systemdokumentation.json", _json(await _system_documentation(session, company_id, periods, options.scope)))
  # The snapshot per räkenskapsår (BFNAR 2013:2 kap. 9): members, keys and integrations change later, and the live report with them.
  for period in periods:
    await _write_systemdokumentation(revision, session, company_id, period)

  archive.file(
    "LÄSMIG.txt",
    build_archive_readme(
      company_name=company["company_name"] or "Okänt företag",
      org_number=company["org_number"],
      generated_at=_now(),
      scope=options.scope,
      period_label=None if every_year else _period_label(periods[0]),
      app_name=get_branding().app_name,
    ),
  )
  return archive


async def _build_base_data_archive(session: AsyncSession, company_id: UUID, include_documents: bool) -> ArchiveFolder:
  company = await _company(session, company_id)
  periods = await _all_periods(session, company_id)

  archive = ArchiveFolder()
  if include_documents:
    await _write_documents(archive, session, company_id, "unlinked", None)
  await _write_sie_source_files(archive, session, company_id, include_documents)
  await _write_master_data(archive, session, company_id)

  revision = archive.folder("revision")
  revision.file("behandlingshistorik.json", await _all_audit_json(session, company_id, None))
  revision.file("systemdokumentation.json", _json(await _system_documentation(session, company_id, periods, "all")))
  archive.file(
    "LÄSMIG.txt",
    build_drive_folder_readme(
      company_name=company["company_name"] or "Okänt företag",
      org_number=company["org_number"],
      generated_at=_now(),
      app_name=get_branding().app_name,
    ),
  )
  return archive


async def estimate_archive_size(session: AsyncSession, company_id: UUID, scope: ArchiveScope, period_id: UUID | str | None = None) -> ArchiveSizeEstimate:
  """estimateArchiveSize: the documents in scope plus a fixed overhead for the rest. scope='all' counts every document, linked or
  not, as the archive carries them."""
  if scope == "period" and not period_id:
    raise ValueError("period_id is required for scope=period")
  params: dict[str, Any] = {"c": str(company_id)}
  in_period = ""
  if scope == "period":
    params["p"] = str(period_id)
    in_period = """AND journal_entry_id IN (
      SELECT id FROM journal_entries
      WHERE company_id = CAST(:c AS uuid) AND fiscal_period_id = CAST(:p AS uuid) AND status IN ('posted', 'reversed'))"""
  row = (
    await session.execute(
      text(f"SELECT count(*), coalesce(sum(file_size_bytes), 0) FROM document_attachments WHERE company_id = CAST(:c AS uuid) {in_period}"), params
    )
  ).one()
  document_bytes = int(row[1])
  return ArchiveSizeEstimate(total_bytes=document_bytes + ARCHIVE_OVERHEAD_BYTES, document_bytes=document_bytes, document_count=int(row[0]))


# --- What is read ---


async def _json_rows(session: AsyncSession, select: str, params: Mapping[str, Any]) -> list[_Row]:
  """The rows of an ordered select as PostgREST answered them: Postgres' own row_to_json, columns in their order."""
  rows = await session.execute(text(f"SELECT CAST(row_to_json(t) AS text) FROM ({select}) t"), dict(params))
  return [json.loads(value) for value in rows.scalars()]


async def _company(session: AsyncSession, company_id: UUID) -> _Row:
  row = await ReportRepository(session).company_settings(company_id)
  if row is None:
    raise LookupError("Company settings not found")
  return row


async def _single_period(session: AsyncSession, company_id: UUID, period_id: str | None) -> _Row:
  row = await ReportRepository(session).fiscal_period(company_id, period_id or "")
  if row is None:
    raise LookupError("Fiscal period not found")
  return row


async def _all_periods(session: AsyncSession, company_id: UUID) -> list[_Row]:
  return await _json_rows(
    session,
    "SELECT id, period_start, period_end FROM fiscal_periods WHERE company_id = CAST(:c AS uuid) ORDER BY period_start",
    {"c": str(company_id)},
  )


# --- What is written ---


async def _write_reports(folder: ArchiveFolder, session: AsyncSession, company_id: UUID, period: _Row) -> None:
  period_id = period["id"]
  balance = await trial_balance.generate_trial_balance(session, company_id, period_id, closing_entry="include")
  statement = await result.generate_income_statement(session, company_id, period_id)
  general_ledger = await ledger.generate_general_ledger(session, company_id, period_id)
  journal = await register.generate_journal_register(session, company_id, period_id)
  # The balance sheet reads the same 'include' trial balance: built from it.
  sheet = balance_sheet.balance_sheet_from_trial_balance(balance["rows"])

  folder.file("saldobalans.json", _json(balance))
  folder.file("resultatrakning.json", _json(statement))
  folder.file("balansrakning.json", _json(sheet))
  folder.file("huvudbok.json", _json(general_ledger))
  folder.file("grundbok.json", _json(journal))
  try:
    async with session.begin_nested():
      # The fiscal period is passed so an extended or shortened räkenskapsår is not cut to the calendar year it starts in.
      vat = await vat_declaration.calculate_vat_declaration(session, company_id, "yearly", int(period["period_start"][:4]), 1, fiscal_period_id=period_id)
    folder.file("momsdeklaration.json", _json(vat))
  except Exception as error:
    log.warning("archive without its momsdeklaration", companyId=str(company_id), periodId=period_id, error=str(error))

  # The CSV twins are for people: the JSON is complete but unreadable in Excel. One that cannot be formatted is left out.
  twins: tuple[tuple[str, Callable[[], str]], ...] = (
    ("saldobalans.csv", lambda: trial_balance_to_csv(balance)),
    ("resultatrakning.csv", lambda: income_statement_to_csv(statement)),
    ("balansrakning.csv", lambda: balance_sheet_to_csv(sheet)),
    ("huvudbok.csv", lambda: general_ledger_to_csv(general_ledger)),
  )
  for name, render in twins:
    try:
      folder.file(name, render())
    except Exception as error:
      log.warning("archive without a csv twin", companyId=str(company_id), periodId=period_id, file=name, error=str(error))


async def _write_bokslutsbilagor(folder: ArchiveFolder, session: AsyncSession, company_id: UUID, period_id: str) -> None:
  """The pärm of one period as JSON and PDF. An archive has no acting user, so the checklist's readiness-derived items are left as
  stored. A failure leaves an .error.txt rather than aborting the archive."""
  try:
    async with session.begin_nested():
      report = await bokslutsbilagor.generate_bokslutsbilagor(session, company_id, period_id, app_version=current_app_version())
    if report is None:
      return
    folder.file("bokslutsbilagor.json", _json(report))
    folder.file("bokslutsbilagor.pdf", await bokslutsbilagor.render_bokslutsbilagor_pdf(report))
  except Exception as error:
    folder.file("bokslutsbilagor.error.txt", _message(error))


async def _write_systemdokumentation(revision: ArchiveFolder, session: AsyncSession, company_id: UUID, period: _Row) -> None:
  """The systemdokumentation of one räkenskapsår as it stands at archive time. A failure leaves an .error.txt, like the pärm."""
  base = f"systemdokumentation/{_period_label(period)}"
  try:
    async with session.begin_nested():
      report = await systemdokumentation.generate_systemdokumentation(session, company_id, period["id"], app_version=current_app_version())
    if report is None:
      # The period vanished between enumeration and generation: said rather than left silently missing.
      revision.file(f"{base}.error.txt", "Räkenskapsåret hittades inte när arkivet skapades.")
      return
    revision.file(f"{base}.json", _json(report))
    revision.file(f"{base}.pdf", await systemdokumentation_pdf.render_systemdokumentation_pdf(report))
  except Exception as error:
    revision.file(f"{base}.error.txt", _message(error))


async def _write_documents(archive: ArchiveFolder, session: AsyncSession, company_id: UUID, mode: _DocumentMode, period_id: str | None) -> None:
  """The underlag and their manifest. Backups ('all', 'unlinked') carry the documents linked to no posted verifikat too: inbox items
  and unbooked receipts are räkenskapsinformation. 'unlinked' is what no period archive carries."""
  in_mode = {
    "all": "",
    "period": "AND e.booked AND e.fiscal_period_id = CAST(:p AS uuid)",
    "unlinked": "AND e.booked IS NOT TRUE",
  }[mode]
  manifest: list[_Row] = []
  files: list[tuple[str, ArchiveRead]] = []
  try:
    async with session.begin_nested():
      documents = await _json_rows(
        session,
        f"""
          SELECT d.id, d.file_name, d.storage_path, d.journal_entry_id, d.sha256_hash, d.version, d.digitization_date, d.upload_source,
            d.mime_type, d.file_size_bytes, e.voucher_number, e.voucher_series, e.entry_date,
            CASE WHEN e.booked THEN e.fiscal_period_id END AS fiscal_period_id
          FROM document_attachments d
          LEFT JOIN LATERAL (
            SELECT je.voucher_number, je.voucher_series, je.entry_date, je.fiscal_period_id,
              je.company_id = CAST(:c AS uuid) AND je.status IN ('posted', 'reversed') AS booked
            FROM journal_entries je WHERE je.id = d.journal_entry_id
          ) e ON true
          WHERE d.company_id = CAST(:c AS uuid) {in_mode}
          ORDER BY d.id
        """,
        {"c": str(company_id), **({"p": period_id} if mode == "period" else {})},
      )
    used: set[str] = set()
    for doc in documents:
      # A draft (no voucher number yet) is an orphan in the ZIP's layout.
      voucher = format_voucher(doc) if doc["voucher_number"] else None
      path = _document_path(doc, voucher, used)
      entry = {
        "document_id": doc["id"],
        **{name: doc[name] for name in ("file_name", "storage_path", "sha256_hash", "journal_entry_id", "fiscal_period_id", "version")},
        **{name: doc[name] for name in ("digitization_date", "upload_source", "mime_type", "file_size_bytes")},
        "voucher_number": voucher,
        "entry_date": doc["entry_date"],
        "zip_path": path,
      }
      failed = _entered(manifest, entry, {"status": "downloaded"}, {"status": "error"})
      files.append((path, _storage_read(_document_download(doc["storage_path"], company_id), failed)))
  except Exception as error:
    log.warning("archive documents could not be listed", companyId=str(company_id), error=str(error))

  _add_storage_files(archive, files)
  archive.file("dokument/manifest.json", _deferred_json(manifest))


async def _write_reconciliation_attachments(archive: ArchiveFolder, session: AsyncSession, company_id: UUID, periods: Sequence[_Row]) -> None:
  """The underlag behind the reconciliation sign-offs, as `bilagor/<period>/<account_key>/<through_date>_<file>` with a manifest. A
  removed file is listed with its stamp but not copied: the manifest records that it was attached and then withdrawn."""
  manifest: list[_Row] = []
  files: list[tuple[str, ArchiveRead]] = []
  used: set[str] = set()
  years = sorted(periods, key=lambda p: p["period_start"])
  try:
    async with session.begin_nested():
      rows = await list_attachment_rows_in_range(session, company_id, years[0]["period_start"], years[-1]["period_end"], include_removed=True)
    for row in rows:
      entry = {
        "attachment_id": row["id"],
        "account_key": row["account_key"],
        "through_date": row["through_date"],
        "file_name": row["file_name"],
        "storage_path": row["storage_path"],
        "sha256": row["sha256"],
        "mime_type": row["mime_type"],
        "size_bytes": row["size_bytes"],
        "note": row["note"],
        "uploaded_at": row["uploaded_at"],
        "removed_at": row["removed_at"],
        "removed_reason": row["removed_reason"],
      }
      if row["removed_at"]:
        manifest.append({**entry, "zip_path": None, "status": "removed"})
        continue
      period = next((p for p in years if p["period_start"] <= row["through_date"] <= p["period_end"]), None)
      if period is None:
        continue
      path = f"bilagor/{_period_label(period)}/{row['account_key'].replace(':', '_', 1)}/{row['through_date']}_{row['file_name']}"
      if path in used:
        path = _with_suffix(path, f"_{row['id'][:8]}", path.rfind("/") + 1)
      used.add(path)
      download = _attachment_download(row["storage_bucket"], row["storage_path"], company_id)
      failed = _entered(manifest, entry, {"zip_path": path, "status": "downloaded"}, {"zip_path": None, "status": "error"})
      files.append((path, _storage_read(download, failed)))
  except Exception as error:
    log.warning("archive attachments could not be listed", companyId=str(company_id), error=str(error))

  _add_storage_files(archive, files)
  archive.file("bilagor/manifest.json", _deferred_json(manifest))


async def _write_sie_source_files(archive: ArchiveFolder, session: AsyncSession, company_id: UUID, include_files: bool) -> None:
  """The SIE files the company imported, byte for byte, under `sie/original/` (`sie/<period>.se` is generated from the journal). The
  import list and the account mappings are written whatever `include_files` says: they are small, and the import history needs them."""
  folder = archive.folder("sie")
  company = {"c": str(company_id)}
  try:
    async with session.begin_nested():
      imports = await _json_rows(
        session,
        """
          SELECT id, user_id, filename, file_hash, file_storage_path, org_number, company_name, sie_type, fiscal_year_start, fiscal_year_end,
            accounts_count, transactions_count, status, fiscal_period_id, imported_at, created_at, job_state, manifest, supersedes_import_id,
            migration_documentation
          FROM sie_imports WHERE company_id = CAST(:c AS uuid) ORDER BY created_at
        """,
        company,
      )
    folder.file("imports.json", _json(imports))
    if include_files and imports:
      _add_sie_originals(folder.folder("original"), company_id, imports)
    async with session.begin_nested():
      mappings = await _json_rows(session, "SELECT * FROM sie_account_mappings WHERE company_id = CAST(:c AS uuid) ORDER BY source_account, id", company)
    folder.file("account_mappings.json", _json(mappings))
  except Exception as error:
    log.warning("archive without its SIE import history", companyId=str(company_id), error=str(error))


_MISSING: Final = {"status": "missing", "zip_file_name": None}


def _add_sie_originals(folder: ArchiveFolder, company_id: UUID, imports: Sequence[_Row]) -> None:
  manifest: list[_Row] = []
  files: list[tuple[str, ArchiveRead]] = []
  for row in imports:
    original = (row["manifest"] or {}).get("originalSource") or {}
    has_original = original.get("format") == "original_bytes"
    path = original.get("path") if has_original else row["file_storage_path"]
    sha256 = original.get("sha256") if has_original else row["file_hash"]
    entry = {
      "import_id": row["id"],
      "filename": row["filename"],
      "storage_path": path,
      "sha256_hash": sha256,
      **{name: row[name] for name in ("sie_type", "fiscal_year_start", "fiscal_year_end", "imported_at")},
    }

    if not row["file_storage_path"]:
      manifest.append({**entry, "storage_path": None, "status": "skipped", "zip_file_name": None, "error": "No storage path on record"})
    elif not _is_import_source(row, company_id, path, sha256, has_original=has_original):
      error = "Invalid original SIE source reference" if has_original else "Invalid SIE source reference"
      manifest.append({**entry, **_MISSING, "error": error})
    else:
      name = f"{row['id']}_{_safe_file_name(row['filename'] or f'{row["id"]}.se')}"
      failed = _entered(manifest, entry, {"status": "downloaded", "zip_file_name": name}, _MISSING)
      files.append((name, _storage_read(_sie_download(str(path)), failed, sha256 if has_original else None)))
  _add_storage_files(folder, files)
  folder.file("manifest.json", _deferred_json(manifest))


def _is_import_source(row: _Row, company_id: UUID, path: str | None, sha256: str | None, *, has_original: bool) -> bool:
  """Whether a stored source is an object the import writers name. The archive reads storage as the server, and both legacy rows and
  submitted job manifests can carry a path the caller chose. Before multi-tenancy the writer's prefix was the user's id: that path is
  accepted only for this import's own id."""
  hashed = bool(sha256 and _SHA256.fullmatch(sha256))
  if has_original:
    return hashed and path == f"{company_id}/sie-originals/{sha256}.se"
  return (
    path == f"{company_id}/{row['id']}.se"
    or bool(row["user_id"] and path == f"{row['user_id']}/{row['id']}.se")
    or (hashed and path == f"{company_id}/sie-jobs/{sha256}.se")
  )


async def _write_master_data(archive: ArchiveFolder, session: AsyncSession, company_id: UUID) -> None:
  """The structured master data as JSON under `data/`: implicit in the SIE export but not recoverable from it as domain objects. A
  table that cannot be read leaves its error in its file; the delivery evidence must be there, or there is no archive."""
  data = archive.folder("data")
  for table in MASTER_DATA_DUMP_TABLES:
    if table.name == "invoice_deliveries":
      rows = await export_invoice_delivery_evidence(session, company_id)
      data.file(table.file, _json(sorted(rows, key=lambda row: (row["created_at"], row["id"]))))
      continue
    try:
      async with session.begin_nested():
        content = _json(await _table_rows(session, company_id, table))
    except Exception as error:
      content = _json({"error": _message(error), "rows": []})
    data.file(table.file, content)


async def _table_rows(session: AsyncSession, company_id: UUID, table: MasterDataTableSpec) -> list[_Row]:
  """Every row of the table for the company. The order always ends on the unique key."""
  company = {"c": str(company_id)}
  key = table.page_key or "id"
  if table.via is None:
    order = f"{table.order_by}, {key}" if table.order_by else key
    return await _json_rows(session, f"SELECT {table.columns or '*'} FROM {table.name} WHERE company_id = CAST(:c AS uuid) ORDER BY {order}", company)

  # A child table without company_id goes by its parents, a hundred at a time in the parents' order, and carries the parent's columns
  # it needs to be read alone (a line's money unit).
  copied = table.denormalize.columns if table.denormalize else ()
  order = f"c.{table.order_by}, c.{key}" if table.order_by else f"c.{key}"
  rows = await session.execute(
    text(f"""
      SELECT CAST(row_to_json(c) AS text) AS child, CAST(row_to_json(p) AS text) AS parent
      FROM {table.name} c
      JOIN (
        SELECT {", ".join(("id", *copied))}, (row_number() OVER (ORDER BY id) - 1) / {_CHUNK} AS chunk
        FROM {table.via.parent} WHERE company_id = CAST(:c AS uuid)
      ) p ON p.id = c.{table.via.fk}
      ORDER BY p.chunk, {order}
    """),
    company,
  )
  found = []
  for child, parent in rows.all():
    row = json.loads(child)
    if table.denormalize:
      unit = json.loads(parent)
      for column in copied:
        # The table's own column wins over a copied one of the same name.
        row.setdefault(f"{table.denormalize.prefix}{column}", unit[column])
    found.append(row)
  return found


# --- Behandlingshistorik ---


class _AuditBudget:
  """What the behandlingshistorik may take of an archive with a ceiling: each page is charged its JSON length as read, so the build
  stops at the ceiling instead of holding every row. The archive writes the rows indented, longer than charged, so the charge never
  refuses a file that would have fit."""

  def __init__(self, max_bytes: int) -> None:
    self.max_bytes = max_bytes
    self.used = 0

  def charge(self, rows: Iterable[_Row]) -> None:
    for row in rows:
      self.used += len(js_stringify(row).encode("utf-16-le")) // 2
    if self.used > self.max_bytes:
      raise ArchiveTooLargeError(self.max_bytes)


async def _period_audit_json(session: AsyncSession, company_id: UUID, period: _Row, budget: _AuditBudget | None) -> list[ZipPart]:
  """The behandlingshistorik of one räkenskapsår. A date window alone is not enough: bokslut entries and stornos are routinely
  committed months after period_end, and BFNAR 2013:2 kap. 8 expects the year's archive to carry the history of its bokföringsposter.
  So the window is complemented with every audit row of the period's verifikat and their lines, whenever it was logged."""
  held: dict[str, tuple[str, DeflatedBytes]] = {}
  hold = deflated_json_array_elements()

  def keep(rows: Iterable[_Row]) -> None:
    for row in rows:
      held[row["id"]] = (row["created_at"], hold(row))

  window = AuditLogFilters(from_date=period["period_start"], to_date=f"{period['period_end']}T23:59:59.999Z")
  await _each_audit_page(session, company_id, window, budget, keep)

  booked = {"c": str(company_id), "p": period["id"]}
  entries = "SELECT id FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND fiscal_period_id = CAST(:p AS uuid) AND status IN ('posted', 'reversed')"
  entry_ids = list((await session.execute(text(f"{entries} ORDER BY id"), booked)).scalars())
  line_ids = list((await session.execute(text(f"SELECT id FROM journal_entry_lines WHERE journal_entry_id IN ({entries}) ORDER BY id"), booked)).scalars())

  # write_audit_log takes company_id from the audited row, and journal_entry_lines has none: line rows carry company_id NULL. The ids
  # are the company's already; the OR admits rows without a company for the lines only.
  records = [*entry_ids, *line_ids]
  for at in range(0, len(records), _CHUNK):
    rows = await _json_rows(
      session,
      """
        SELECT * FROM audit_log WHERE record_id = ANY(CAST(:ids AS uuid[]))
          AND (company_id = CAST(:c AS uuid) OR (company_id IS NULL AND table_name = 'journal_entry_lines'))
        ORDER BY id
      """,
      {"c": str(company_id), "ids": records[at : at + _CHUNK]},
    )
    if budget:
      budget.charge(row for row in rows if row["id"] not in held)
    keep(rows)

  # Newest first, as get_audit_log answers. localeCompare put the point of a fraction before the '+' of the offset.
  newest_first = sorted(held.values(), key=lambda row: row[0].replace(".", "!"), reverse=True)
  return json_array([element for _, element in newest_first])


async def _all_audit_json(session: AsyncSession, company_id: UUID, budget: _AuditBudget | None) -> list[ZipPart]:
  """The whole behandlingshistorik, newest first, as the parts of its JSON: each row becomes text as its page arrives, held deflated
  until the archive writes it."""

  async def fill(push: Callable[[Any], None]) -> None:
    def push_page(rows: list[_Row]) -> None:
      for row in rows:
        push(row)

    await _each_audit_page(session, company_id, AuditLogFilters(), budget, push_page)

  return await deflated_json_array(fill)


async def _each_audit_page(
  session: AsyncSession, company_id: UUID, filters: AuditLogFilters, budget: _AuditBudget | None, on_page: Callable[[list[_Row]], None]
) -> None:
  """Keyset, not page numbers: each page starts after the last row of the one before."""
  after: AuditLogCursor | None = None
  while True:
    rows, _ = await get_audit_log(session, company_id, replace(filters, page_size=_AUDIT_PAGE, include_count=False, after=after))
    if budget:
      budget.charge(rows)
    on_page(rows)
    if len(rows) < _AUDIT_PAGE:
      return
    after = AuditLogCursor(created_at=rows[-1]["created_at"], id=rows[-1]["id"])


async def _system_documentation(session: AsyncSession, company_id: UUID, periods: Sequence[_Row], scope: ArchiveScope) -> _Row:
  accounts = await _json_rows(
    session,
    """
      SELECT account_number, account_name, account_class, account_type, sru_code, description, is_active
      FROM chart_of_accounts WHERE company_id = CAST(:c AS uuid) ORDER BY account_number
    """,
    {"c": str(company_id)},
  )
  one_period = "AND fiscal_period_id = CAST(:p AS uuid)" if scope == "period" else ""
  series = await _json_rows(
    session,
    f"""
      SELECT voucher_series AS serie, last_number AS senaste_nummer, fiscal_period_id FROM voucher_sequences
      WHERE company_id = CAST(:c AS uuid) {one_period} ORDER BY fiscal_period_id, voucher_series
    """,
    {"c": str(company_id), **({"p": periods[0]["id"]} if one_period else {})},
  )
  branding = get_branding()
  return {
    "system": {
      "name": branding.app_name.lower(),
      "description": "Bokforingssystem for enskild firma och aktiebolag",
      "url": branding.app_url,
      # BFNAR 2013:2 p. 9.16: a program version is a system change that affects processing.
      "version": current_app_version(),
    },
    "kontoplan": {"standard": "BAS 2026", "accounts": accounts, "sie_import_regler": SIE_IMPORT_RULES},
    "leverantorsfakturor_avrundning_regler": SUPPLIER_INVOICE_ROUNDING_RULES,
    "verifikationsserier": series,
    # BFNAR 2013:2 p. 9.2-9.15: how verifikationer get their series is a behandlingsregel. The mappings themselves are in
    # company_settings.default_voucher_series_per_source_type and cash_accounts.voucher_series.
    "verifikationsserier_regler": VOUCHER_SERIES_RULES,
    "fakturanummer_regler": INVOICE_NUMBER_RULES,
    "leverantorsbetalningar_regler": SUPPLIER_PAYMENT_RULES,
    "arkivering": ARCHIVE_RULES,
    "arsredovisning": ANNUAL_REPORT_RULES,
    # Access, delsystem and integrations are company state: the generated systemdokumentation carries them.
    "fullstandig_dokumentation": {
      "arkiverad_kopia": (
        "revision/systemdokumentation/<räkenskapsår>.json och .pdf i detta arkiv: kontoplan, delsystem, verifikationsserier, "
        + "behandlingsregler, behörigheter och integrationer som de var när arkivet skapades"
      ),
      "aktuell_rapport": (
        "Rapporter > Export & arkiv > Systemdokumentation: samma dokument framtaget ur företagets inställningar just nu, inte en ögonblicksbild"
      ),
    },
    "behandlingshistorik": BEHANDLINGSHISTORIK_RULES,
    "generated_at": _now(),
    "fiscal_periods": [{"id": p["id"], "start": p["period_start"], "end": p["period_end"]} for p in periods],
  }


# --- Files read from storage ---

type _Download = Callable[[], Awaitable[tuple[bytes | None, str | None]]]


def _found(object_: DocumentObjectDownload) -> tuple[bytes | None, str | None]:
  return object_.data, object_.error


def _document_download(storage_path: str, company_id: UUID) -> _Download:
  """The stored pointer first, then the other key layout: a backfill can re-home an object while the archive is written."""

  async def download() -> tuple[bytes | None, str | None]:
    return _found(await download_document_object(storage_path, company_id))

  return download


def _attachment_download(bucket: str, storage_path: str, company_id: UUID) -> _Download:
  """Only the company's own folder of the documents bucket, where the attachments are stored."""

  async def download() -> tuple[bytes | None, str | None]:
    return _found(await download_company_folder_object(bucket, storage_path, company_id))

  return download


def _sie_download(storage_path: str) -> _Download:
  async def download() -> tuple[bytes | None, str | None]:
    return await intake_storage.download_sie_file(storage_path)

  return download


def _entered(manifest: list[_Row], entry: _Row, downloaded: _Row, failed: _Row) -> Callable[[str], None]:
  """Enter a file as downloaded; the callback replaces the entry when its read fails. The manifest is written after its files, so it
  holds the outcome."""
  index = len(manifest)
  manifest.append({**entry, **downloaded})

  def fail(error: str) -> None:
    manifest[index] = {**entry, **failed, "error": error}

  return fail


def _storage_read(download: _Download, failed: Callable[[str], None], sha256: str | None = None) -> ArchiveRead:
  """A storage object that goes into the archive when the writer reaches it. A failed read leaves the file out and is told to `failed`
  for the manifest; it never aborts the archive."""

  async def read() -> ArchiveContent | None:
    try:
      data, error = await download()
      if error or data is None:
        failed(error or "Download returned no data")
        return None
      if sha256 is not None and hashlib.sha256(data).hexdigest() != sha256:
        failed("Original SIE source checksum mismatch")
        return None
      return data
    except Exception as error:
      failed(_message(error))
      return None

  return read


def _add_storage_files(folder: ArchiveFolder, files: Sequence[tuple[str, ArchiveRead]]) -> None:
  """Deferred files in their order, the reads overlapping a few ahead of the writer."""
  for (path, _), read in zip(files, read_ahead([read for _, read in files], STORAGE_READ_AHEAD), strict=True):
    folder.file(path, read)


def _document_path(doc: _Row, voucher: str | None, used: set[str]) -> str:
  """`dokument/<year>/<voucher>_<file>`, `dokument/_okopplade/<file>` without a posted verifikat. Two of one name are told apart by a
  short id before the extension."""
  name = _safe_file_name(doc["file_name"] or f"{doc['id']}.bin")
  if voucher:
    year = int(doc["entry_date"][:4]) if doc["entry_date"] else "_okant-ar"
    prefix = f"dokument/{year}/{voucher}_"
  else:
    prefix = "dokument/_okopplade/"
  path = prefix + name
  if path in used:
    path = prefix + _with_suffix(name, f"_{doc['id'][:8]}", 1)
  used.add(path)
  return path


def _with_suffix(name: str, suffix: str, first_dot: int) -> str:
  """`suffix` before the extension, a dot at `first_dot` or later; else last."""
  dot = name.rfind(".")
  return f"{name[:dot]}{suffix}{name[dot:]}" if dot >= first_dot else name + suffix


def _safe_file_name(name: str) -> str:
  return js_slice(_UNSAFE_IN_FILE_NAME.sub("_", name), 120)


def _period_label(period: _Row) -> str:
  return f"{period['period_start']}_{period['period_end']}"


def _json(value: Any) -> str:
  return js_stringify_pretty(to_js_value(value))


def _deferred_json(rows: list[_Row]) -> ArchiveRead:
  async def read() -> ArchiveContent:
    return _json(rows)

  return read


def _message(error: Exception) -> str:
  return pg_error_message(error) if isinstance(error, DBAPIError) else str(error)


def _now() -> str:
  return to_js_value(datetime.now(UTC))
