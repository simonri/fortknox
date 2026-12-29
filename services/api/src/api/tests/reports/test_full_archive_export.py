"""The full archive (port of src/lib/reports/__tests__/full-archive-export.test.ts, on real rows where the TS queued a mocked client),
and one company's archive, file for file, against Node (docs/port/tools/parity/record_reports_archive.py)."""

import asyncio
import hashlib
import io
import json
import re
import zipfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import date
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import audit_service
from api.bookkeeping import documents_bucket as bucket_module
from api.bookkeeping.documents_bucket import NOT_FOUND_MESSAGE, StoredBlob
from api.common.db import DBContext, current_db_context
from api.common.js_json import to_js_value
from api.reports import balance_sheet, bokslutsbilagor, systemdokumentation, trial_balance
from api.reports import full_archive_export as archive
from api.reports.archive_folder import ArchiveTooLargeError, collect_bytes, js_stringify_pretty
from api.reports.archive_tables import MASTER_DATA_DUMP_TABLES
from api.sie import intake_storage
from api.sie import service as sie_service
from api.tests.bookkeeping.documents_fakes import FakeBucket
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.parity.conftest import load_parity
from api.tests.reports.conftest import YEARS, Books
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

MB = 1024 * 1024
YEAR = "2026-01-01_2026-12-31"
PARITY_COMPANY = "c0000000-0000-4000-8000-000000000001"


@pytest.fixture
def bucket(monkeypatch: pytest.MonkeyPatch) -> FakeBucket:
  """Every documents object there: its bytes are its key."""
  fake = FakeBucket()
  fake.on_download = lambda path: (StoredBlob(path.encode()), None)
  monkeypatch.setattr(bucket_module, "documents_bucket", lambda: fake)
  return fake


@pytest.fixture
def sie_files(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  mock = AsyncMock(return_value=(b"test", None))
  monkeypatch.setattr(intake_storage, "download_sie_file", mock)
  return mock


@pytest.fixture(autouse=True)
def own_session(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  @asynccontextmanager
  async def open_session() -> AsyncIterator[AsyncSession]:
    yield session

  monkeypatch.setattr(archive, "_own_session", open_session)


@pytest.fixture(autouse=True)
def pdfs(monkeypatch: pytest.MonkeyPatch) -> None:
  """The two PDFs have tests of their own; here each is a stub, as in the TS."""
  monkeypatch.setattr(archive.systemdokumentation_pdf, "render_systemdokumentation_pdf", AsyncMock(return_value=b"%PDF-1.4 stub"))
  monkeypatch.setattr(bokslutsbilagor, "render_bokslutsbilagor_pdf", AsyncMock(return_value=b"%PDF-1.4 stub"))


class Zip:
  def __init__(self, data: bytes) -> None:
    self.archive = zipfile.ZipFile(io.BytesIO(data))
    assert self.archive.testzip() is None
    self.names = self.archive.namelist()

  def text(self, name: str) -> str:
    return self.archive.read(name).decode()

  def json(self, name: str) -> Any:
    return json.loads(self.text(name))


async def of_period(books: Books, **options: Any) -> Zip:
  period = options.pop("period_id", books.period_id)
  return Zip(await archive.generate_full_archive(books.session, books.company_id, scope="period", period_id=period, **options))


async def of_all(books: Books, **options: Any) -> Zip:
  return Zip(await archive.generate_full_archive(books.session, books.company_id, scope="all", **options))


async def document(books: Books, name: str, entry_id: str | None, *, document_id: str | None = None, path: str | None = None, **columns: Any) -> str:
  return await books.insert(
    "document_attachments",
    id=document_id or str(uuid4()),
    file_name=name,
    storage_path=path or f"documents/{books.company_id}/{books.user_id}/{name}",
    journal_entry_id=entry_id,
    sha256_hash="a" * 64,
    **{"version": 1, **columns},
  )


async def audit_row(books: Books, created_at: str, **columns: Any) -> str:
  row = {"action": "INSERT", "table_name": "journal_entries", "record_id": str(uuid4()), "description": "Created", **columns}
  return await books.insert("audit_log", created_at=created_at, **row)


async def without_history(books: Books) -> None:
  """What the triggers logged while the company was made, gone: the audit log itself refuses a DELETE."""
  await books.session.execute(text("SET LOCAL session_replication_role = replica"))
  await books.session.execute(text("DELETE FROM audit_log WHERE company_id = :c"), {"c": books.company_id})
  await books.session.execute(text("SET LOCAL session_replication_role = origin"))


async def import_row(books: Books, **columns: Any) -> dict[str, Any]:
  row = {
    "id": str(uuid4()),
    "filename": "original.se",
    "file_hash": "abc123",
    "sie_type": 4,
    "status": "completed",
    "fiscal_period_id": str(books.period_id),
    "imported_at": "2026-11-01T10:00:00+00:00",
    "created_at": "2026-11-01T09:55:00+00:00",
    **columns,
  }
  await books.insert("sie_imports", **row)
  return row


class TestLease:
  async def test_refuses_an_archive_before_reading_anything_while_an_import_hold_exists(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sie_service, "with_sie_period_read", AsyncMock(side_effect=RuntimeError("SIE_IMPORT_HOLD")))
    company = AsyncMock()
    monkeypatch.setattr(archive, "_company", company)
    with pytest.raises(RuntimeError, match="SIE_IMPORT_HOLD"):
      await of_all(books)
    company.assert_not_awaited()

  async def test_keeps_the_lease_through_every_report_and_discards_an_expired_archive(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    held: list[str] = []
    real = trial_balance.generate_trial_balance

    async def lease(_session: Any, company_id: UUID, purpose: str, read: Callable[[], Awaitable[Any]]) -> Any:
      if purpose != "report_export":
        return await read()
      assert company_id == books.company_id
      held.append("taken")
      await read()
      held.append("released")
      raise RuntimeError("SIE_READ_LEASE_EXPIRED")

    async def balance(*args: Any, **options: Any) -> Any:
      assert held == ["taken"]
      held.append("balance")
      return await real(*args, **options)

    monkeypatch.setattr(sie_service, "with_sie_period_read", lease)
    monkeypatch.setattr(trial_balance, "generate_trial_balance", balance)
    with pytest.raises(RuntimeError, match="SIE_READ_LEASE_EXPIRED"):
      await of_period(books, include_documents=False)
    assert held == ["taken", "balance", "released"]


class TestScopePeriod:
  async def test_archives_the_systemdokumentation_snapshot_of_the_year_beside_the_archive_wide_json(self, books: Books) -> None:
    files = await of_period(books, include_documents=False)
    snapshot = files.json(f"revision/systemdokumentation/{YEAR}.json")
    assert snapshot["period"]["id"] == str(books.period_id)
    assert files.text(f"revision/systemdokumentation/{YEAR}.pdf") == "%PDF-1.4 stub"
    assert files.json("rapporter/bokslutsbilagor.json")["period"]["end"] == "2026-12-31"
    assert files.text("rapporter/bokslutsbilagor.pdf") == "%PDF-1.4 stub"
    documentation = files.json("revision/systemdokumentation.json")
    assert "revision/systemdokumentation/" in documentation["fullstandig_dokumentation"]["arkiverad_kopia"]

  async def test_builds_the_balance_sheet_from_the_periods_trial_balance_instead_of_a_second_one(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    await books.verifikat("2026-03-01", ("1930", 100, 0), ("3001", 0, 100))
    balances = AsyncMock(side_effect=trial_balance.generate_trial_balance)
    sheets = Mock(side_effect=balance_sheet.balance_sheet_from_trial_balance)
    monkeypatch.setattr(trial_balance, "generate_trial_balance", balances)
    monkeypatch.setattr(balance_sheet, "balance_sheet_from_trial_balance", sheets)
    await of_period(books, include_documents=False)
    balances.assert_awaited_once_with(books.session, books.company_id, str(books.period_id), closing_entry="include")
    [[rows]] = [call.args for call in sheets.call_args_list]
    assert [row["account_number"] for row in rows] == ["1930", "3001"]

  async def test_marks_a_systemdokumentation_snapshot_that_could_not_be_generated(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(systemdokumentation, "generate_systemdokumentation", AsyncMock(return_value=None))
    files = await of_period(books, include_documents=False)
    assert f"revision/systemdokumentation/{YEAR}.json" not in files.names
    assert "hittades inte" in files.text(f"revision/systemdokumentation/{YEAR}.error.txt")

  async def test_a_section_that_fails_in_the_database_leaves_its_error_and_the_rest_is_read(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(session: AsyncSession, *_args: Any, **_options: Any) -> Any:
      return await session.execute(text("SELECT 1/0"))

    monkeypatch.setattr(bokslutsbilagor, "generate_bokslutsbilagor", broken)
    monkeypatch.setattr(systemdokumentation, "generate_systemdokumentation", broken)
    monkeypatch.setattr(archive.vat_declaration, "calculate_vat_declaration", broken)
    files = await of_period(books)
    assert files.text("rapporter/bokslutsbilagor.error.txt") == "division by zero"
    assert files.text(f"revision/systemdokumentation/{YEAR}.error.txt") == "division by zero"
    assert "rapporter/momsdeklaration.json" not in files.names
    assert "LÄSMIG.txt" in files.names

  async def test_exports_supplier_settlement_rules_and_their_legacy_limitation(self, books: Books) -> None:
    rules = (await of_period(books, include_documents=False)).json("revision/systemdokumentation.json")["leverantorsbetalningar_regler"]
    assert "reglerade skulden i fakturans valuta" in rules["bankmatchning"]
    assert "3740" in rules["bankmatchning"]
    assert "PR #2850" in rules["andring"]
    assert "app_releases" in rules["andring"]
    assert "ändrar inte äldre betalningsrader" in rules["historik"]

  async def test_retains_custom_account_classification_past_a_thousand_accounts(self, books: Books) -> None:
    company = {"c": books.company_id, "u": books.user_id}
    await books.session.execute(text("DELETE FROM chart_of_accounts WHERE company_id = :c"), company)
    await books.session.execute(
      text("""
        INSERT INTO chart_of_accounts (company_id, user_id, account_number, account_name, account_class, account_group, account_type, normal_balance)
        SELECT :c, :u, n::text, 'Konto', 1, '10', 'asset', 'debit' FROM generate_series(1000, 1999) n
      """),
      company,
    )
    custom = {
      "account_number": "9999",
      "account_name": "Unused custom account",
      "account_class": 9,
      "account_type": "expense",
      "sru_code": None,
      "description": "Retained source definition",
      "is_active": True,
    }
    await books.insert("chart_of_accounts", account_group="99", normal_balance="debit", **custom)
    chart = (await of_period(books, include_documents=False)).json("revision/systemdokumentation.json")["kontoplan"]
    assert len(chart["accounts"]) == 1001
    assert chart["accounts"][-1] == custom
    assert "1000-8999" in chart["sie_import_regler"]

  async def test_refuses_incomplete_system_documentation_when_the_chart_cannot_be_read(self, books: Books) -> None:
    await books.session.execute(text("ALTER TABLE chart_of_accounts RENAME COLUMN sru_code TO sru_code_gone"))
    with pytest.raises(DBAPIError, match="sru_code"):
      await archive._system_documentation(books.session, books.company_id, [], "all")

  async def test_generates_a_zip_with_the_expected_files(self, company: Books, bucket: FakeBucket) -> None:
    files = await of_period(company, period_id=YEARS["2026"])
    reports = {f"rapporter/{name}.json" for name in ("saldobalans", "resultatrakning", "balansrakning", "huvudbok", "grundbok", "momsdeklaration")}
    twins = {f"rapporter/{name}.csv" for name in ("saldobalans", "resultatrakning", "balansrakning", "huvudbok")}
    others = {"bokforing.se", "dokument/manifest.json", "bilagor/manifest.json", "revision/behandlingshistorik.json", "revision/systemdokumentation.json"}
    assert reports | twins | others | {"LÄSMIG.txt"} <= set(files.names)
    assert files.names[0] == "bokforing.se"
    assert files.names[-1] == "LÄSMIG.txt"
    rounding = files.json("revision/systemdokumentation.json")["leverantorsfakturor_avrundning_regler"]
    assert "oavsett företagsinställning" in rounding["val"]
    assert "3740 utan moms" in rounding["registrering"]
    assert "inte i beskattningsunderlaget" in rounding["moms"]
    assert "app_releases" in rounding["historik"]
    assert "mindre än 1 krona" in rounding["betalning_kontantmetoden"]
    assert "3740 utan moms" in rounding["betalning_kontantmetoden"]
    readme = files.text("LÄSMIG.txt")
    assert "Testbolaget AB" in readme
    assert f"Räkenskapsår {YEAR}" in readme

  async def test_handles_missing_documents_gracefully(self, books: Books, bucket: FakeBucket) -> None:
    entry = await books.verifikat("2026-03-15", voucher_number=17)
    await document(books, "receipt.pdf", entry)
    bucket.on_download = lambda _path: (None, "File not found")
    files = await of_period(books)
    [row] = files.json("dokument/manifest.json")
    assert (row["status"], row["error"], row["fiscal_period_id"]) == ("error", "File not found", str(books.period_id))
    # The path is computed before the download.
    assert (row["voucher_number"], row["entry_date"], row["zip_path"]) == ("A17", "2026-03-15", "dokument/2026/A17_receipt.pdf")
    assert row["zip_path"] not in files.names

  async def test_falls_back_to_the_company_scoped_key_when_the_stored_pointer_is_stale(self, books: Books, bucket: FakeBucket) -> None:
    entry = await books.verifikat("2026-03-15", voucher_number=17)
    legacy, moved = f"documents/{books.user_id}/receipt.pdf", f"documents/{books.company_id}/{books.user_id}/receipt.pdf"
    await document(books, "receipt.pdf", entry, path=legacy)
    bucket.on_download = lambda path: (StoredBlob(b"receipt bytes"), None) if path == moved else (None, NOT_FOUND_MESSAGE)
    files = await of_period(books)
    [row] = files.json("dokument/manifest.json")
    assert row["status"] == "downloaded"
    assert files.text("dokument/2026/A17_receipt.pdf") == "receipt bytes"
    assert bucket.calls["download"] == [legacy, moved]

  async def test_skips_documents_when_include_documents_is_false(self, books: Books) -> None:
    names = (await of_period(books, include_documents=False)).names
    assert "dokument/manifest.json" not in names
    assert "bilagor/manifest.json" not in names
    assert {"bokforing.se", "revision/behandlingshistorik.json"} <= set(names)

  async def test_stops_reading_the_behandlingshistorik_once_it_passes_max_bytes(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    async def page(_session: Any, _company_id: Any, filters: audit_service.AuditLogFilters) -> tuple[list[dict[str, Any]], int]:
      return [{"id": str(uuid4()), "created_at": "2026-09-27T19:22:19+00:00", "new_state": {"note": "x" * 200}} for _ in range(filters.page_size or 0)], 0

    read = AsyncMock(side_effect=page)
    monkeypatch.setattr(archive, "get_audit_log", read)
    # One page is about 150 KB of JSON: the second passes 200 KB.
    with pytest.raises(ArchiveTooLargeError):
      await of_period(books, include_documents=False, max_bytes=200 * 1024)
    assert read.await_count == 2

  async def test_stops_collecting_the_zip_once_it_passes_max_bytes(self, books: Books) -> None:
    with pytest.raises(ArchiveTooLargeError):
      await of_period(books, include_documents=False, max_bytes=1)

  @pytest.mark.parametrize("period_id", ["nonexistent", "f0000000-0000-4000-8000-000000000404"])
  async def test_raises_when_the_fiscal_period_is_not_found(self, books: Books, period_id: str) -> None:
    with pytest.raises(LookupError, match="Fiscal period not found"):
      await of_period(books, period_id=period_id)

  async def test_holds_the_audit_rows_of_the_periods_dates_only(self, books: Books) -> None:
    await without_history(books)
    inside = [await audit_row(books, at) for at in ("2026-01-01T00:00:00+00:00", "2026-12-31T23:59:59+00:00")]
    for at in ("2025-12-31T23:59:59+00:00", "2027-01-01T00:00:00+00:00"):
      await audit_row(books, at)
    history = (await of_period(books, include_documents=False)).json("revision/behandlingshistorik.json")
    assert [row["id"] for row in history] == inside[::-1]

  async def test_includes_the_audit_rows_of_the_periods_entries_booked_outside_the_window(self, books: Books) -> None:
    # The year-end entry is committed in March the next year: its audit rows fall outside the period's dates (BFNAR 2013:2 kap 8).
    entry = await books.verifikat("2026-12-31", ("1930", 100, 0), ("3001", 0, 100))
    line = (await books.session.execute(text("SELECT min(id::text) FROM journal_entry_lines WHERE journal_entry_id = :e"), {"e": entry})).scalar_one()
    await without_history(books)
    in_window = await audit_row(books, "2026-06-01T10:00:00+00:00", record_id=entry)
    late = await audit_row(books, "2027-03-15T09:00:00+00:00", record_id=entry, action="COMMIT", description="Committed journal entry A55")
    # Line audit rows carry company_id NULL.
    of_line = await audit_row(books, "2027-03-15T09:00:01+00:00", record_id=line, company_id=None, table_name="journal_entry_lines")
    # Another company's row, and a row without a company that is not a line's, stay out.
    await audit_row(books, "2027-03-15T09:00:02+00:00", record_id=entry, company_id=str(uuid4()))
    await audit_row(books, "2027-03-15T09:00:03+00:00", record_id=entry, company_id=None)

    files = await of_period(books)
    rows = [
      json.loads(value)
      for value in (
        await books.session.execute(
          text("SELECT CAST(row_to_json(a) AS text) FROM audit_log a WHERE id = ANY(:ids) ORDER BY created_at DESC"), {"ids": [in_window, late, of_line]}
        )
      ).scalars()
    ]
    # Newest first, each once, as JSON.stringify wrote them.
    assert [row["id"] for row in rows] == [of_line, late, in_window]
    assert files.text("revision/behandlingshistorik.json") == js_stringify_pretty(rows)


class TestStreamFullArchive:
  COUNT = 20

  async def documents(self, books: Books) -> list[str]:
    ids = []
    for i in range(self.COUNT):
      entry = await books.verifikat("2026-03-15")
      ids.append(await document(books, f"kvitto-{i}.pdf", entry, document_id=f"d0000000-0000-4000-8000-{i:012d}"))
    return ids

  async def test_writes_the_first_bytes_before_reading_any_underlag_then_a_few_at_a_time_after_the_lease(
    self, books: Books, bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    ids = await self.documents(books)
    count = {"started": 0, "in_flight": 0, "most": 0}
    leased = False
    read_inside_lease = False

    async def lease(session: AsyncSession, _company_id: Any, purpose: str, read: Callable[[], Awaitable[Any]]) -> Any:
      nonlocal leased
      if purpose != "report_export":
        return await read()
      # It reads as the server: no user, scoped to the company.
      assert current_db_context(session) == DBContext(company_id=books.company_id, actor_type="system")
      leased = True
      try:
        return await read()
      finally:
        leased = False

    async def download(path: str) -> tuple[StoredBlob, None]:
      nonlocal read_inside_lease
      read_inside_lease = read_inside_lease or leased
      count["started"] += 1
      count["in_flight"] += 1
      count["most"] = max(count["most"], count["in_flight"])
      await asyncio.sleep(0.001)
      count["in_flight"] -= 1
      return StoredBlob(path.encode()), None

    monkeypatch.setattr(sie_service, "with_sie_period_read", lease)
    bucket.on_download = download
    stream = archive.stream_full_archive(books.company_id, scope="period", period_id=str(books.period_id))
    chunks = [await anext(stream)]
    assert count["started"] == 0
    partial = False
    async for chunk in stream:
      chunks.append(chunk)
      partial = partial or 0 < count["started"] < self.COUNT
    assert partial
    assert not read_inside_lease
    assert 1 < count["most"] <= 7
    files = Zip(b"".join(chunks))
    assert files.text("dokument/2026/A20_kvitto-19.pdf") == f"documents/{books.company_id}/{books.user_id}/kvitto-19.pdf"
    manifest = files.json("dokument/manifest.json")
    assert [row["document_id"] for row in manifest] == ids
    assert {row["status"] for row in manifest} == {"downloaded"}

  async def test_records_a_failed_read_in_the_manifest_in_document_order_and_leaves_the_file_out(self, books: Books, bucket: FakeBucket) -> None:
    ids = await self.documents(books)
    bucket.on_download = lambda path: (None, NOT_FOUND_MESSAGE) if path.endswith("kvitto-3.pdf") else (StoredBlob(path.encode()), None)
    files = await of_period(books)
    manifest = files.json("dokument/manifest.json")
    assert len(manifest) == self.COUNT
    assert (manifest[3]["document_id"], manifest[3]["status"], manifest[3]["error"]) == (ids[3], "error", "Object not found")
    assert (manifest[4]["document_id"], manifest[4]["status"]) == (ids[4], "downloaded")
    assert "dokument/2026/A4_kvitto-3.pdf" not in files.names
    assert "dokument/2026/A5_kvitto-4.pdf" in files.names

  async def test_the_stream_opens_a_session_of_its_own(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()
    async with archive._own_session() as own:
      assert (await own.execute(text("SELECT 1"))).scalar_one() == 1
    engine = archive._own_sessionmaker.kw["bind"] if archive._own_sessionmaker else None
    if engine is not None:
      await engine.dispose()
    monkeypatch.setattr(archive, "_own_sessionmaker", None)


class TestScopeAll:
  async def year_before(self, books: Books) -> UUID:
    year = {"name": "2025", "period_start": date(2025, 1, 1), "period_end": date(2025, 12, 31)}
    return await insert_fiscal_period(books.session, books.user_id, books.company_id, **year)

  async def test_keeps_current_retained_vouchers_and_their_pdf_without_an_original_import_file(self, books: Books, bucket: FakeBucket) -> None:
    await books.accounts(k1930="Bank", k2091="Balanserat")
    entry = await books.verifikat("2026-06-01", ("1930", 100, 0), ("2091", 0, 100), voucher_number=17, description="Retained voucher")
    await document(books, "retained.pdf", entry)
    files = await of_all(books)
    assert re.search(r'#VER "?A"? 17 20260601', files.text(f"sie/{YEAR}.se"))
    [booked] = files.json(f"rapporter/{YEAR}/grundbok.json")["entries"]
    assert (booked["voucher_number"], booked["description"]) == (17, "Retained voucher")
    assert "dokument/2026/A17_retained.pdf" in files.names
    [row] = files.json("dokument/manifest.json")
    assert (row["journal_entry_id"], row["status"]) == (entry, "downloaded")

  async def test_generates_per_period_sie_files_and_report_folders(self, books: Books) -> None:
    await self.year_before(books)
    files = await of_all(books)
    for label in ("2025-01-01_2025-12-31", YEAR):
      wanted = {f"sie/{label}.se", *(f"rapporter/{label}/{name}" for name in ("saldobalans.json", "saldobalans.csv", "huvudbok.csv"))}
      assert wanted | {f"revision/systemdokumentation/{label}.json"} <= set(files.names)
    assert {"revision/behandlingshistorik.json", "revision/systemdokumentation.json"} <= set(files.names)
    assert "Hela bokföringen" in files.text("LÄSMIG.txt")
    assert "bokforing.se" not in files.names

  async def test_walks_the_audit_trail_by_keyset_past_a_page_and_every_date(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    company = {"c": books.company_id}
    await without_history(books)
    await books.session.execute(
      text("""
        INSERT INTO audit_log (company_id, action, table_name, created_at)
        SELECT :c, 'INSERT', 'customers', timestamptz '2019-01-01 00:00Z' + (n / 2) * interval '1 day' FROM generate_series(1, 501) n
      """),
      company,
    )
    read = AsyncMock(side_effect=audit_service.get_audit_log)
    monkeypatch.setattr(archive, "get_audit_log", read)
    history = (await of_all(books, include_documents=False)).json("revision/behandlingshistorik.json")
    expected = await books.session.execute(text("SELECT id::text FROM audit_log WHERE company_id = :c ORDER BY created_at DESC, id DESC"), company)
    assert [row["id"] for row in history] == list(expected.scalars())
    first, second = [call.args[2] for call in read.await_args_list]
    assert (first.after, first.from_date, first.to_date) == (None, None, None)
    assert second == audit_service.AuditLogFilters(
      page_size=500, include_count=False, after=audit_service.AuditLogCursor(created_at=history[499]["created_at"], id=history[499]["id"])
    )

  async def test_tags_each_document_with_its_fiscal_period_across_periods(self, books: Books, bucket: FakeBucket) -> None:
    earlier = await self.year_before(books)
    first = await books.verifikat("2025-06-01", fiscal_period_id=earlier, voucher_number=7)
    second = await books.verifikat("2026-08-20", voucher_series="B", voucher_number=12)
    ids = [await document(books, "r25.pdf", first), await document(books, "r26.pdf", second)]
    files = await of_all(books)
    rows = {row["document_id"]: row for row in files.json("dokument/manifest.json")}
    assert [(rows[i]["fiscal_period_id"], rows[i]["voucher_number"], rows[i]["zip_path"]) for i in ids] == [
      (str(earlier), "A7", "dokument/2025/A7_r25.pdf"),
      (str(books.period_id), "B12", "dokument/2026/B12_r26.pdf"),
    ]
    assert {"dokument/2025/A7_r25.pdf", "dokument/2026/B12_r26.pdf"} <= set(files.names)

  async def test_routes_drafts_and_orphans_to_okopplade_and_tells_collisions_apart(self, books: Books, bucket: FakeBucket) -> None:
    draft = await books.verifikat("2026-04-01", status="draft", voucher_number=0)
    posted = await books.verifikat("2026-05-01", voucher_number=5)
    orphan = await document(books, "inbox.pdf", None)
    unbooked = await document(books, "invoice.pdf", draft)
    first = await document(books, "kvitto.pdf", posted, document_id="1234abcd-0000-4000-8000-000000000001")
    second = await document(books, "kvitto.pdf", posted, document_id="5678ef01-0000-4000-8000-000000000001")
    files = await of_all(books)
    rows = {row["document_id"]: row for row in files.json("dokument/manifest.json")}
    assert {i: (rows[i]["voucher_number"], rows[i]["zip_path"]) for i in (orphan, unbooked, first, second)} == {
      orphan: (None, "dokument/_okopplade/inbox.pdf"),
      unbooked: (None, "dokument/_okopplade/invoice.pdf"),
      first: ("A5", "dokument/2026/A5_kvitto.pdf"),
      second: ("A5", "dokument/2026/A5_kvitto_5678ef01.pdf"),
    }
    assert {row["zip_path"] for row in rows.values()} <= set(files.names)
    # Only a booked verifikat gives its document a räkenskapsår.
    assert [rows[i]["fiscal_period_id"] for i in (orphan, unbooked, first)] == [None, None, str(books.period_id)]

  async def test_keeps_an_archived_company_readable_before_its_first_fiscal_period(self, books: Books) -> None:
    await books.session.execute(text("DELETE FROM fiscal_periods WHERE company_id = :c"), {"c": books.company_id})
    names = (await of_all(books)).names
    assert {"revision/behandlingshistorik.json", "dokument/manifest.json"} <= set(names)

  @pytest.mark.parametrize(
    ("source", "path"),
    [
      ("legacy", "other-company/{id}.se"),
      ("legacy", "{user}/import-2.se"),
      ("legacy", "other-user/{id}.se"),
      ("provided_text", "other-company/sie-jobs/{hash}.se"),
      ("provided_text", "{company}/../other-company/import-2.se"),
      ("provided_text", "{company}/%2e%2e/other-company/import-2.se"),
      ("original_bytes", "other-company/sie-originals/{hash}.se"),
    ],
  )
  async def test_refuses_a_caller_selected_source_path_before_a_download(self, books: Books, sie_files: AsyncMock, source: str, path: str) -> None:
    row_id = str(uuid4())
    path = path.format(id=row_id, user=books.user_id, company=books.company_id, hash="a" * 64)
    manifest = {"originalSource": {"format": source, "path": path, "sha256": "a" * 64}}
    await import_row(books, id=row_id, file_hash="a" * 64, file_storage_path=path, status="failed", manifest=manifest)
    files = await of_all(books)
    sie_files.assert_not_awaited()
    assert f"sie/original/{row_id}_original.se" not in files.names
    [listed] = files.json("sie/original/manifest.json")
    assert (listed["import_id"], listed["status"], listed["zip_file_name"]) == (row_id, "missing", None)

  @pytest.mark.parametrize("source", ["legacy", "legacy_user", "original_bytes", "provided_text"])
  async def test_includes_imported_sie_sources_and_master_data(self, books: Books, sie_files: AsyncMock, source: str) -> None:
    row_id, sha256 = str(uuid4()), hashlib.sha256(b"test").hexdigest()
    job, kept = f"{books.company_id}/sie-jobs/{sha256}.se", f"{books.company_id}/sie-originals/{sha256}.se"
    stored = {"provided_text": job, "legacy_user": f"{books.user_id}/{row_id}.se"}.get(source, f"{books.company_id}/{row_id}.se")
    original = {
      "original_bytes": {"originalSource": {"format": "original_bytes", "path": kept, "sha256": sha256}},
      "provided_text": {"originalSource": {"format": "provided_text"}},
    }.get(source, {})
    file_hash = sha256 if source == "provided_text" else "abc123"
    await import_row(books, id=row_id, file_hash=file_hash, file_storage_path=stored, manifest=original)
    await books.insert("sie_account_mappings", source_account="9999", source_name="Konto", target_account="1510")
    customer = await books.customer()
    await self.invoice_item(books, await books.invoice(customer, "1", 100, exchange_rate=None), "Konsulttid", 100)

    files = await of_all(books)
    assert files.text(f"sie/original/{row_id}_original.se") == "test"
    [listed] = files.json("sie/original/manifest.json")
    durable = source == "original_bytes"
    assert (listed["import_id"], listed["status"]) == (row_id, "downloaded")
    assert (listed["storage_path"], listed["sha256_hash"]) == (kept if durable else stored, sha256 if durable else file_hash)
    assert files.json("sie/imports.json")[0]["filename"] == "original.se"
    [mapping] = files.json("sie/account_mappings.json")
    assert (mapping["source_account"], mapping["target_account"]) == ("9999", "1510")

    # Every table in the dump contract gets a file, even when empty, and none could not be read.
    for table in MASTER_DATA_DUMP_TABLES:
      assert isinstance(files.json(f"data/{table.file}"), list), table.name
    assert [row["name"] for row in files.json("data/customers.json")] == ["Acme AB"]
    # A child table without company_id goes by its parents, with the unit appended.
    [item] = files.json("data/invoice_items.json")
    assert (item["description"], item["invoice_currency"], item["invoice_exchange_rate"]) == ("Konsulttid", "SEK", None)
    assert list(item)[-2:] == ["invoice_currency", "invoice_exchange_rate"]

  async def test_a_sie_source_that_is_not_the_bytes_it_was_is_listed_as_missing(self, books: Books, sie_files: AsyncMock) -> None:
    sha256 = "b" * 64
    original = {"originalSource": {"format": "original_bytes", "path": f"{books.company_id}/sie-originals/{sha256}.se", "sha256": sha256}}
    await import_row(books, file_storage_path="x", manifest=original)
    [listed] = (await of_all(books)).json("sie/original/manifest.json")
    assert (listed["status"], listed["error"]) == ("missing", "Original SIE source checksum mismatch")

  async def invoice_item(self, books: Books, invoice_id: str, description: str, line_total: Any, **columns: Any) -> None:
    await books.insert(
      "invoice_items",
      invoice_id=invoice_id,
      description=description,
      **{"quantity": 1, "unit": "st", "unit_price": line_total, "line_total": line_total, "sort_order": 0, **columns},
    )

  async def test_makes_a_foreign_currency_invoice_line_readable_without_its_parent(self, books: Books) -> None:
    customer = await books.customer()
    in_eur = await books.invoice(customer, "1", 1250, currency="EUR", exchange_rate=11.23)
    in_sek = await books.invoice(customer, "2", 625, exchange_rate=None)
    await self.invoice_item(books, in_eur, "Konsulttid", 1000, quantity=10, unit_price=100, vat_amount=250)
    await self.invoice_item(books, in_sek, "Support", 500, vat_amount=125)
    rows = {row["description"]: row for row in (await of_all(books)).json("data/invoice_items.json")}
    assert (rows["Konsulttid"]["invoice_currency"], rows["Konsulttid"]["invoice_exchange_rate"]) == ("EUR", 11.23)
    assert (rows["Support"]["invoice_currency"], rows["Support"]["invoice_exchange_rate"]) == ("SEK", None)
    # Additive: the row keeps every column of its own.
    line = {"invoice_id": in_eur, "quantity": 10, "unit": "st", "unit_price": 100, "line_total": 1000, "vat_amount": 250}
    assert line.items() <= rows["Konsulttid"].items()

  async def test_carries_the_unit_on_supplier_invoice_lines_and_receipt_lines_too(self, books: Books) -> None:
    supplier = await books.insert("suppliers", name="Leverantör AB", supplier_type="swedish_business")
    invoice = await books.insert(
      "supplier_invoices",
      supplier_id=supplier,
      supplier_invoice_number="1",
      arrival_number=1,
      invoice_date="2026-05-01",
      due_date="2026-06-01",
      currency="USD",
      exchange_rate=9.87,
      vat_treatment="standard_25",
      subtotal=200,
      vat_amount=0,
      total=200,
      remaining_amount=200,
    )
    await books.insert("supplier_invoice_items", supplier_invoice_id=invoice, description="Rad", line_total=200, account_number="4010")
    receipt = await books.insert("receipts", currency="NOK", image_url="x")
    await books.insert("receipt_line_items", receipt_id=receipt, description="Rad", line_total=49)
    files = await of_all(books)
    [item] = files.json("data/supplier_invoice_items.json")
    assert (item["supplier_invoice_currency"], item["supplier_invoice_exchange_rate"]) == ("USD", 9.87)
    [line] = files.json("data/receipt_line_items.json")
    assert line["receipt_currency"] == "NOK"
    assert "receipt_exchange_rate" not in line

  async def test_does_not_invent_a_unit_for_rot_rut_payout_items(self, books: Books) -> None:
    request = await books.insert("rot_rut_payout_requests", **await self.required(books, "rot_rut_payout_requests"))
    await books.insert("rot_rut_payout_request_items", **{**await self.required(books, "rot_rut_payout_request_items"), "request_id": request})
    rows = (await of_all(books)).json("data/rot_rut_payout_request_items.json")
    stored = await books.session.execute(text("SELECT CAST(row_to_json(i) AS text) FROM rot_rut_payout_request_items i WHERE request_id = :r"), {"r": request})
    assert rows == [json.loads(value) for value in stored.scalars()]
    assert len(rows) == 1

  async def required(self, books: Books, table: str) -> dict[str, Any]:
    """A value for each column the table demands and does not default."""
    columns = await books.session.execute(
      text("""
        SELECT column_name, udt_name FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = :t AND is_nullable = 'NO' AND column_default IS NULL
          AND column_name NOT IN ('id', 'company_id', 'user_id')
      """),
      {"t": table},
    )
    values: dict[str, Any] = {"uuid": str(uuid4()), "date": "2026-05-01", "numeric": 5000, "int4": 2026, "text": "rot", "jsonb": {}}
    return {row.column_name: values[row.udt_name] for row in columns}

  async def test_exports_the_chat_answers_behind_a_verifikat_in_full(self, books: Books) -> None:
    # The verifikat's text drops names past 220 characters; Skatteverket wants every deltagare.
    participants = [{"name": f"Deltagare Efternamnsson {i + 1}", "company": "Företagsnamnet Aktiebolag"} for i in range(10)]
    answer = {"participants": participants, "purpose": "avtalsförhandling", "raw_answer": "tio personer, avtalsförhandling"}
    entry = await books.verifikat("2026-06-01")
    await books.insert(
      "invoice_inbox_items",
      source="whatsapp",
      status="received",
      created_journal_entry_id=entry,
      channel_context={"channel": "whatsapp", "representation": answer},
      email_body_text="hemligt",
    )
    [row] = (await of_all(books)).json("data/invoice_inbox_items.json")
    assert row["channel_context"]["representation"] == answer
    assert row["created_journal_entry_id"] == entry
    # A projection: the inbox's workflow state stays out of the archive.
    assert not {"email_body_text", "extracted_data"} & set(row)

  async def test_a_table_that_cannot_be_read_leaves_its_error_in_its_file(self, books: Books) -> None:
    await books.customer()
    await books.session.execute(text("ALTER TABLE receipts RENAME TO receipts_gone"))
    files = await of_all(books)
    assert files.json("data/receipts.json") == {"error": 'relation "receipts" does not exist', "rows": []}
    assert len(files.json("data/customers.json")) == 1

  async def test_there_is_no_archive_without_the_delivery_evidence(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(archive, "export_invoice_delivery_evidence", AsyncMock(side_effect=RuntimeError("owner or admin role required")))
    with pytest.raises(RuntimeError, match="owner or admin role required"):
      await of_all(books)

  async def test_holds_no_other_companys_rows(self, books: Books, bucket: FakeBucket) -> None:
    other = Books(books.session, uuid4(), books.user_id, books.period_id)
    await other.customer("Annan AB")
    receipt = await other.insert("receipts", currency="NOK", image_url="x")
    await other.insert("receipt_line_items", receipt_id=receipt, description="Rad", line_total=49)
    await document(other, "annan.pdf", None)
    await import_row(other, file_storage_path="x")
    files = await of_all(books)
    for name in ("data/customers.json", "data/receipts.json", "data/receipt_line_items.json", "dokument/manifest.json", "sie/imports.json"):
      assert files.json(name) == [], name

  async def test_skips_raw_sie_files_when_include_documents_is_false_but_keeps_metadata(self, books: Books, sie_files: AsyncMock) -> None:
    row = await import_row(books, filename="x.se")
    await books.session.execute(
      text("UPDATE sie_imports SET file_storage_path = :p WHERE id = CAST(:id AS uuid)"), {"p": f"{books.company_id}/{row['id']}.se", "id": row["id"]}
    )
    names = (await of_all(books, include_documents=False)).names
    assert {"sie/imports.json", "sie/account_mappings.json", "data/customers.json"} <= set(names)
    assert not [name for name in names if name.startswith("sie/original/")]
    sie_files.assert_not_awaited()


class TestStreamBaseDataArchive:
  async def test_bundles_unlinked_documents_master_data_sie_sources_and_the_audit_trail(self, books: Books, bucket: FakeBucket) -> None:
    await books.customer()
    entry = await books.verifikat("2026-05-01", voucher_number=5)
    orphan = await document(books, "inbox.pdf", None)
    unbooked = await document(books, "utkast.pdf", await books.verifikat("2026-05-02", status="draft", voucher_number=0))
    await document(books, "kvitto.pdf", entry)  # in the period's archive, not here
    await without_history(books)
    await audit_row(books, "2026-06-01T10:00:00+00:00", new_state={"name": "Acme"})
    await audit_row(books, "2026-06-02T10:00:00+00:00", action="UPDATE", old_state={"name": "Acme"}, new_state={"name": "Acme € Ny"})

    files = Zip(await collect_bytes(archive.stream_base_data_archive(books.company_id)))
    rows, _ = await audit_service.get_audit_log(books.session, books.company_id)
    assert [row["action"] for row in rows] == ["UPDATE", "INSERT"]
    assert files.text("revision/behandlingshistorik.json") == js_stringify_pretty(rows)
    assert {row["document_id"] for row in files.json("dokument/manifest.json")} == {orphan, unbooked}
    wanted = {"dokument/_okopplade/inbox.pdf", "data/customers.json", "sie/imports.json", "revision/systemdokumentation.json"}
    assert wanted <= set(files.names)
    assert "Grunddata" in files.text("LÄSMIG.txt")
    # What belongs to one year stays out.
    assert not [name for name in files.names if name == "bokforing.se" or name.startswith("rapporter/")]


class TestEstimateArchiveSize:
  async def estimate(self, books: Books, scope: archive.ArchiveScope, period_id: Any = None) -> tuple[int, int, int]:
    size = await archive.estimate_archive_size(books.session, books.company_id, scope, period_id)
    return size.document_bytes, size.document_count, size.total_bytes

  async def test_sums_the_documents_of_everything_plus_overhead(self, books: Books) -> None:
    await document(books, "a.pdf", await books.verifikat("2026-05-01"), file_size_bytes=1_000_000)
    await document(books, "b.pdf", None, file_size_bytes=2_500_000)
    await document(books, "c.pdf", None, file_size_bytes=None)
    assert await self.estimate(books, "all") == (3_500_000, 3, 3_500_000 + 8 * MB)

  async def test_is_the_overhead_alone_with_no_documents_in_scope(self, books: Books) -> None:
    assert await self.estimate(books, "period", books.period_id) == (0, 0, 8 * MB)

  async def test_needs_a_period_for_scope_period(self, books: Books) -> None:
    with pytest.raises(ValueError, match="period_id is required for scope=period"):
      await self.estimate(books, "period")

  async def many(self, books: Books, count: int, *, linked: bool) -> None:
    """`count` documents of 1 000 bytes, each on a verifikat of its own when linked."""
    await books.session.execute(text("SET LOCAL session_replication_role = replica"))
    params = {"c": books.company_id, "u": books.user_id, "p": books.period_id, "n": count}
    if linked:
      await books.session.execute(
        text("""
          INSERT INTO journal_entries (id, company_id, user_id, fiscal_period_id, entry_date, status, source_type, voucher_series, voucher_number, description)
          SELECT CAST('e0000000-0000-4000-8000-' || lpad(n::text, 12, '0') AS uuid), :c, :u, :p, date '2026-11-29', 'posted', 'manual', 'A', n, 'Verifikat'
          FROM generate_series(1, :n) n
        """),
        params,
      )
    entry = "CAST('e0000000-0000-4000-8000-' || lpad(n::text, 12, '0') AS uuid)" if linked else "NULL"
    await books.session.execute(
      text(f"""
        INSERT INTO document_attachments (company_id, user_id, file_name, storage_path, sha256_hash, version, journal_entry_id, file_size_bytes)
        SELECT :c, :u, 'x.pdf', 'documents/x/' || n, repeat('a', 64), 1, {entry}, 1000 FROM generate_series(1, :n) n
      """),
      params,
    )
    await books.session.execute(text("SET LOCAL session_replication_role = origin"))

  async def test_counts_every_document_past_a_thousand(self, books: Books) -> None:
    await self.many(books, 1001, linked=False)
    assert (await self.estimate(books, "all"))[:2] == (1_001_000, 1001)

  async def test_counts_the_documents_of_every_entry_of_the_period(self, books: Books) -> None:
    await self.many(books, 250, linked=True)
    # A draft's and an unlinked document are in no period.
    await document(books, "a.pdf", await books.verifikat("2026-05-01", status="draft", voucher_number=0), file_size_bytes=5)
    await document(books, "b.pdf", None, file_size_bytes=5)
    assert (await self.estimate(books, "period", books.period_id))[:2] == (250_000, 250)


class TestAYearPastTwoPagesOfPostedEntries:
  @pytest_asyncio.fixture
  async def late(self, books: Books, bucket: FakeBucket) -> str:
    """The id of a document on the 2 101st of 2 500 verifikat."""
    await books.session.execute(text("SET LOCAL session_replication_role = replica"))
    await books.session.execute(
      text("""
        INSERT INTO journal_entries (id, company_id, user_id, fiscal_period_id, entry_date, status, source_type, voucher_series, voucher_number, description)
        SELECT CAST('e0000000-0000-4000-8000-' || lpad(n::text, 12, '0') AS uuid), :c, :u, :p, date '2026-11-29', 'posted', 'manual', 'A', n, 'Verifikat'
        FROM generate_series(1, 2500) n
      """),
      {"c": books.company_id, "u": books.user_id, "p": books.period_id},
    )
    await books.session.execute(text("SET LOCAL session_replication_role = origin"))
    return await document(books, "kvitto.pdf", f"e0000000-0000-4000-8000-{2101:012d}")

  async def test_keeps_a_document_on_such_an_entry_in_the_year_archive(self, books: Books, late: str) -> None:
    files = await of_period(books)
    assert [row["document_id"] for row in files.json("dokument/manifest.json")] == [late]
    assert files.text("dokument/2026/A2101_kvitto.pdf") == f"documents/{books.company_id}/{books.user_id}/kvitto.pdf"

  async def test_names_the_year_of_a_document_on_such_an_entry_in_the_full_archive(self, books: Books, late: str) -> None:
    [row] = (await of_all(books)).json("dokument/manifest.json")
    assert (row["document_id"], row["fiscal_period_id"]) == (late, str(books.period_id))


def _rebranded(content: str) -> str:
  return content.replace("ACCOUNTED", "FORTKNOX").replace("Accounted", "Fortknox")


CASES = load_parity("reports/full_archive.expected.json.gz").cases


@pytest.mark.parametrize("number", range(len(CASES)))
async def test_the_files_accounted_writes(company: Books, bucket: FakeBucket, sie_files: AsyncMock, number: int) -> None:
  """The same company in the database here and in Accounted's fake ledger there: every file but the ones with tests of their own (the
  pärm, the snapshot, the history and the master data), byte for byte."""
  tables, gone, options = CASES[number].args
  own_id = str(company.company_id)

  def uncounted(content: str) -> str:
    """The fake counts no verifikat per source type."""
    return re.sub(r'"(invoiceCount|transactionCount)": \d+', r'"\1": 0', content)

  def ours(value: Any) -> Any:
    return json.loads(json.dumps(to_js_value(value)).replace(PARITY_COMPANY, own_id))

  await company.settings(**ours(tables["company_settings"][0]))
  for table in ("document_attachments", "account_reconciliation_attachments", "sie_imports"):
    for row in ours(tables[table]):
      await company.insert(table, **row)
  missing = ours(gone)
  bucket.on_download = lambda path: (None, NOT_FOUND_MESSAGE) if path in missing else (StoredBlob(f"documents/{path}".encode()), None)
  sie_files.side_effect = lambda path: (None, NOT_FOUND_MESSAGE) if path in missing else (f"sie-files/{path}".encode(), None)

  files = Zip(await archive.generate_full_archive(company.session, company.company_id, **options))
  elsewhere = re.compile(r"bokslutsbilagor|systemdokumentation|behandlingshistorik|^data/")
  written = {name: files.text(name) for name in files.names if not elsewhere.search(name)}
  expected = {name: _rebranded(content.replace(PARITY_COMPANY, own_id)) for name, content in CASES[number].result}
  assert sorted(written) == sorted(expected)
  if options["scope"] == "period":
    assert list(written) == list(expected)
  for name, content in expected.items():
    if name == "sie/imports.json":
      # The fake answers whole rows, whatever the select, and keeps the key order jsonb does not.
      rows = [{key: value for key, value in row.items() if key != "company_id"} for row in json.loads(content)]
      assert files.json(name) == rows
      assert [list(row) for row in files.json(name)] == [list(row) for row in rows]
      continue
    if name.endswith("huvudbok.json"):
      # Nor does its RPC answer a line's dimensions.
      ledger = json.loads(written[name])
      for line in (line for account in ledger["accounts"] for line in account["lines"]):
        line.pop("dimensions", None)
      written[name] = js_stringify_pretty(ledger)
    normalized = re.sub(r"^#GEN \d+", "#GEN", written[name], count=1, flags=re.M)
    normalized = re.sub(r"^Skapad: .*$", "Skapad:", normalized, count=1, flags=re.M)
    assert uncounted(normalized) == uncounted(content), name
