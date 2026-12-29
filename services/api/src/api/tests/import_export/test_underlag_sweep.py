"""Port of src/extensions/general/arcim-migration/__tests__/import-documents.test.ts, its verifikat half (the customer
invoice copies are in test_underlag_invoice_copies.py). The TS mocked the database and the document service; here both
are real (underlag_sweep.py), so `linked` is a document on the verifikat, not a call that asked for one."""

import json
from typing import Any
from uuid import UUID

import pytest
from api.common.db_error import DatabaseError
from api.common.execution_budget import ExecutionBudgetExceeded
from api.documents import repository
from api.documents.repository import Fetched
from api.migration_providers.bokio_attachments import BokioVoucherRef
from api.migration_providers.fortnox_attachments import FortnoxFinancialYear
from api.migration_providers.import_documents import FortnoxDocumentScopesRequiredError, ProviderConnectionRefusedError
from api.migration_providers.provider_errors import BokioApiError, FortnoxApiError, ProviderCallError
from api.migration_providers.provider_http import BinaryResource
from api.tests.import_export.underlag_sweep import Underlag, connection, counts, pdf, pdf_resource, second_company, ticking
from api.tests.import_export.underlag_sweep import bare as bare
from api.tests.import_export.underlag_sweep import bucket_fixture as bucket_fixture
from api.tests.import_export.underlag_sweep import underlag as underlag
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

DAY = "2021-03-01"
YEAR = ("2021-02-04", "2021-12-31")
LINK = {"link_basis": "import_carried_over", "link_evidence": {"source_system": "provider_migration"}}
UNAUTHORIZED = FortnoxApiError("unauthorized", 401)


def upload(upload_id: str = "up-1", *, description: str = "Kvitto", content_type: str = "application/pdf", entry: str = "bokio-je-1") -> dict[str, Any]:
  return {"id": upload_id, "description": description, "contentType": content_type, "journalEntryId": entry}


async def bokio(kit: Underlag, *, day: str = DAY) -> str:
  """A Bokio connection whose one receipt sits on V33, and that verifikat migrated."""
  await kit.connect("bokio")
  await kit.period(*YEAR)
  kit.fakes.fetch_bokio_uploads.answer = [upload()]
  kit.fakes.fetch_bokio_voucher_index.answer = {"bokio-je-1": BokioVoucherRef("V", 33, day)}
  return await kit.verifikat("V", 33, DAY)


async def fortnox(kit: Underlag, *files: Any) -> str:
  """A Fortnox connection whose files sit on A12, and that verifikat migrated."""
  await kit.connect("fortnox")
  await kit.period(*YEAR)
  kit.fakes.fetch_fortnox_file_connections.answer = list(files) or [connection("fortnox-file-1")]
  return await kit.verifikat("A", 12, DAY)


def distinct_files(kit: Underlag) -> None:
  """Each file its own content: the same content on one verifikat is one document."""
  kit.fakes.download_fortnox_archive_file.answer = lambda _client, _token, file_id: pdf_resource(file_id)


class TestLinking:
  async def test_resolves_a_receipt_to_its_verifikat_and_archives_it_linked(self, underlag: Underlag) -> None:
    entry = await bokio(underlag)
    result = await underlag.sweep()

    expected = {"provider": "bokio", "scanned": 1, "linked": 1, "skipped": 0, "unmatched": 0, "failed": 0, "total": 1, "partial": False, "nextCursor": None}
    assert {key: result[key] for key in expected} == expected
    assert "customerInvoicePdfs" not in result
    [document] = await underlag.documents()
    assert document == {
      "id": document["id"],
      "entry": entry,
      "file_name": "Kvitto.pdf",
      "mime_type": "application/pdf",
      "upload_source": "api",
      **LINK,
    }
    # No paid model pass on a file that arrives linked to a posted verifikat.
    assert underlag.uploads[0][1]["extractionOwner"] == "none"
    [arrival] = await underlag.rows("""
      SELECT a.source, CAST(o.output_id AS text) AS document, a.fetched_by, a.source_meta
      FROM arrivals a JOIN arrival_outputs o ON o.arrival_id = a.id WHERE a.company_id = :c
    """)
    assert (arrival["source"], arrival["document"]) == ("migration", document["id"])
    assert arrival["fetched_by"] == {"type": "user", "user_id": str(underlag.user_id), "label": "bokio-migration"}
    assert arrival["source_meta"] == {
      "provider": "bokio",
      "provider_attachment_id": "up-1",
      "journal_entry_id": entry,
      "document_id": document["id"],
      "file_name": "Kvitto.pdf",
    }

  async def test_skips_a_receipt_already_archived_on_the_same_verifikat(self, underlag: Underlag) -> None:
    entry = await bokio(underlag)
    existing = await underlag.attach(entry, pdf(), own=True)
    result = await underlag.sweep()

    assert counts(result, "scanned", "linked", "skipped") == (1, 0, 1)
    assert await underlag.rows("SELECT source_id, CAST(target_id AS text) AS target FROM migration_source_records WHERE company_id = :c") == [
      {"source_id": "up-1", "target": existing}
    ]
    assert len(underlag.fakes.download_bokio_upload.calls) == 1
    assert not underlag.uploads
    assert not await underlag.rows("SELECT id FROM arrivals WHERE company_id = :c")

  async def test_archives_content_already_attached_to_a_different_verifikat(self, underlag: Underlag) -> None:
    await bokio(underlag)
    await underlag.attach(await underlag.verifikat("V", 90, DAY), pdf())
    assert counts(await underlag.sweep(), "scanned", "linked", "skipped") == (1, 1, 0)

  async def test_does_not_link_a_bokio_receipt_whose_entry_date_differs(self, underlag: Underlag) -> None:
    await bokio(underlag, day="2021-03-02")
    result = await underlag.sweep()
    assert counts(result, "scanned", "linked", "unmatched", "failed") == (1, 0, 1, 0)
    assert result["unmatchedSamples"] == [{"uploadId": "up-1", "voucher": "V33", "date": "2021-03-02", "reason": "date_mismatch"}]
    assert not underlag.fakes.download_bokio_upload.calls

  async def test_accepts_a_bokio_entry_date_with_a_time_part(self, underlag: Underlag) -> None:
    await bokio(underlag, day="2021-03-01T00:00:00")
    assert counts(await underlag.sweep(), "linked", "unmatched") == (1, 0)

  async def test_a_receipt_no_verifikat_resolves_is_unmatched(self, underlag: Underlag) -> None:
    await underlag.connect("bokio")
    await underlag.period("2020-01-01", "2020-12-31")
    await underlag.period("2021-01-01", "2021-12-31")
    # The number exists in another fiscal year only.
    await underlag.verifikat("V", 33, "2020-03-01")
    underlag.fakes.fetch_bokio_uploads.answer = [upload()]
    underlag.fakes.fetch_bokio_voucher_index.answer = {"bokio-je-1": BokioVoucherRef("V", 33, DAY)}
    result = await underlag.sweep()
    assert counts(result, "scanned", "linked", "unmatched") == (1, 0, 1)
    assert result["unmatchedSamples"] == [{"uploadId": "up-1", "voucher": "V33", "date": DAY, "reason": "no_verifikat"}]
    assert not underlag.fakes.download_bokio_upload.calls

  async def test_a_dry_run_resolves_the_plan_without_downloading_or_writing(self, underlag: Underlag) -> None:
    await bokio(underlag)
    assert counts(await underlag.sweep(dry_run=True), "dryRun", "scanned", "linked") == (True, 1, 1)
    assert not underlag.fakes.download_bokio_upload.calls
    assert not await underlag.documents()

  async def test_imports_a_fortnox_receipt_with_its_real_filename(self, underlag: Underlag) -> None:
    entry = await fortnox(underlag)
    result = await underlag.sweep()
    assert counts(result, "provider", "scanned", "linked", "skipped", "unmatched", "failed") == ("fortnox", 1, 1, 0, 0, 0)
    assert underlag.fakes.fetch_fortnox_financial_years.args[0][1:] == ("token",)
    assert underlag.fakes.fetch_fortnox_file_connections.args[0][1:] == ("token", [3])
    [document] = await underlag.documents()
    assert (document["file_name"], document["mime_type"], document["entry"], document["link_basis"]) == (
      "kvitto.pdf",
      "application/pdf",
      entry,
      LINK["link_basis"],
    )

  @pytest.mark.parametrize("provider", ["bjornlunden", "visma"])
  async def test_a_provider_without_files_is_a_no_op(self, underlag: Underlag, provider: str) -> None:
    await underlag.connect(provider)
    assert counts(await underlag.sweep(), "provider", "scanned", "linked") == (provider, 0, 0)
    assert not underlag.fakes.fetch_bokio_uploads.calls
    assert not underlag.fakes.fetch_fortnox_financial_years.calls

  async def test_a_connection_with_an_unknown_financial_year_is_unmatched(self, underlag: Underlag) -> None:
    await fortnox(underlag, connection("fortnox-file-1", year=99))
    result = await underlag.sweep()
    assert counts(result, "scanned", "linked", "unmatched", "failed") == (1, 0, 1, 0)
    assert result["unmatchedSamples"] == [{"uploadId": "fortnox-file-1", "voucher": "(unresolved)", "date": "", "reason": "no_voucher_ref"}]
    assert not underlag.fakes.download_fortnox_archive_file.calls

  async def test_a_financial_year_outside_every_local_period_is_unmatched(self, underlag: Underlag) -> None:
    await fortnox(underlag)
    underlag.fakes.fetch_fortnox_financial_years.answer = [FortnoxFinancialYear(3, "2020-01-01", "2020-12-31")]
    result = await underlag.sweep()
    assert counts(result, "linked", "unmatched", "failed") == (0, 1, 0)
    assert (result["unmatchedSamples"][0]["voucher"], result["unmatchedSamples"][0]["date"]) == ("A12", "2020-01-01")
    assert not underlag.fakes.download_fortnox_archive_file.calls

  async def test_dry_runs_fortnox_matches_without_downloading_or_writing(self, underlag: Underlag) -> None:
    await fortnox(underlag)
    assert counts(await underlag.sweep(dry_run=True), "dryRun", "scanned", "linked", "failed") == (True, 1, 1, 0)
    assert not underlag.fakes.download_fortnox_archive_file.calls
    assert not underlag.uploads

  async def test_matches_a_voucher_by_its_booking_date_across_split_local_periods(self, underlag: Underlag) -> None:
    await underlag.connect("fortnox")
    await underlag.period("2021-02-04", "2021-06-30")
    await underlag.period("2021-07-01", "2021-12-31")
    await underlag.verifikat("A", 12, "2021-09-15")
    underlag.fakes.fetch_fortnox_file_connections.answer = [connection("fortnox-file-1")]
    assert counts(await underlag.sweep(dry_run=True), "scanned", "linked", "unmatched") == (1, 1, 0)

  async def test_does_not_link_when_the_source_identity_is_ambiguous(self, underlag: Underlag) -> None:
    await fortnox(underlag)
    await underlag.verifikat("A", 12, DAY, legacy=True)
    result = await underlag.sweep()
    assert counts(result, "scanned", "linked", "unmatched", "failed") == (1, 0, 1, 0)
    assert (result["unmatchedSamples"][0]["voucher"], result["unmatchedSamples"][0]["reason"]) == ("A12", "several_posted")
    assert not underlag.fakes.download_fortnox_archive_file.calls

  async def test_a_receipt_missing_from_the_voucher_index_is_unmatched(self, underlag: Underlag) -> None:
    await bokio(underlag)
    underlag.fakes.fetch_bokio_voucher_index.answer = {}
    result = await underlag.sweep()
    assert counts(result, "scanned", "linked", "unmatched") == (1, 0, 1)
    assert (result["unmatchedSamples"][0]["uploadId"], result["unmatchedSamples"][0]["voucher"]) == ("up-1", "(unresolved)")
    assert not underlag.fakes.download_bokio_upload.calls

  async def test_a_company_with_no_uploads_is_an_all_zero_no_op(self, underlag: Underlag) -> None:
    await bokio(underlag)
    underlag.fakes.fetch_bokio_uploads.answer = []
    assert counts(await underlag.sweep(), "scanned", "linked", "skipped", "unmatched", "failed") == (0, 0, 0, 0, 0)

  async def test_a_failed_receipt_is_counted_and_the_sweep_continues(self, underlag: Underlag) -> None:
    await bokio(underlag)
    second = await underlag.verifikat("V", 34, "2021-04-01")
    underlag.fakes.fetch_bokio_uploads.answer = [upload(), upload("up-2", entry="bokio-je-2")]
    underlag.fakes.fetch_bokio_voucher_index.answer["bokio-je-2"] = BokioVoucherRef("V", 34, "2021-04-01")
    underlag.fakes.download_bokio_upload.once = [RuntimeError("boom")]
    assert counts(await underlag.sweep(), "scanned", "linked", "failed") == (2, 1, 1)
    assert [document["entry"] for document in await underlag.documents()] == [second]

  async def test_archives_identical_content_onto_each_of_several_verifikat_in_one_run(self, underlag: Underlag) -> None:
    first = await bokio(underlag)
    second = await underlag.verifikat("V", 34, "2021-04-01")
    underlag.fakes.fetch_bokio_uploads.answer = [upload(), upload("up-2", description="Kontrakt", entry="bokio-je-2")]
    underlag.fakes.fetch_bokio_voucher_index.answer["bokio-je-2"] = BokioVoucherRef("V", 34, "2021-04-01")
    assert counts(await underlag.sweep(), "scanned", "linked", "skipped") == (2, 2, 0)
    assert underlag.linked_to == [first, second]


class TestExistingAttachmentPages:
  """The read of the documents a company already has, over several pages."""

  FILLER = "00000000-0000-4000-8000-"

  @staticmethod
  async def archive(kit: Underlag, size: int) -> str:
    """`size` rows of the company, every fourth id another company's between them, and the company's last row this import's
    own copy of the receipt: found only by a read that reaches the last page."""
    entry = await bokio(kit)
    other = await second_company(kit)
    await kit.session.execute(
      text("""
        INSERT INTO document_attachments (id, user_id, company_id, storage_path, file_name, sha256_hash, upload_source)
        SELECT CAST(:filler || lpad(to_hex(n), 12, '0') AS uuid), :u, CASE WHEN n % 4 = 3 THEN CAST(:other AS uuid) ELSE CAST(:c AS uuid) END,
               'test/' || n, 'x.pdf', md5(CAST(n AS text)) || md5(CAST(n AS text)), 'file_upload'
        FROM generate_series(0, :last) AS n
      """),
      {"filler": TestExistingAttachmentPages.FILLER, "u": kit.user_id, "c": kit.company_id, "other": other, "last": (size - 1) * 4 // 3 - 1},
    )
    return await kit.attach(entry, pdf(), own=True)

  @pytest.fixture
  def pages(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Records each page's `after`, and can fail a page or drop the keyset filter."""
    state: dict[str, Any] = {"after": [], "sizes": [], "fail_on": None, "ignore_after": False}
    fetch = repository.fetch

    async def spy(session: Any, sql: str, params: dict[str, Any] | None = None) -> Fetched:
      if "FROM document_attachments" not in sql:
        return await fetch(session, sql, params)
      sent = dict(params or {})
      state["after"].append(sent.get("after"))
      if state["fail_on"] == len(state["after"]):
        return Fetched(rows=[], error={"message": "canceling statement due to statement timeout", "code": "57014", "details": None, "hint": None})
      if state["ignore_after"] and "after" in sent:
        sent["after"] = str(UUID(int=0))
      fetched = await fetch(session, sql, sent)
      state["sizes"].append(len(fetched.rows))
      return fetched

    monkeypatch.setattr(repository, "fetch", spy)
    return state

  def id_of(self, n: int) -> str:
    return f"{self.FILLER}{n:012x}"

  async def test_finds_the_receipt_an_earlier_run_archived_on_the_last_page(self, underlag: Underlag, pages: dict[str, Any]) -> None:
    own = await self.archive(underlag, 2251)
    assert counts(await underlag.sweep(), "scanned", "linked", "skipped", "failed") == (1, 0, 1, 0)
    [record] = await underlag.rows("SELECT CAST(target_id AS text) AS target FROM migration_source_records WHERE company_id = :c")
    assert record["target"] == own
    # Each page starts after the last id of the one before: the company's 1000th and 2000th in id order.
    assert pages["after"] == [None, self.id_of(1332), self.id_of(2665)]
    assert pages["sizes"] == [1000, 1000, 251]

  async def test_ends_on_the_empty_page_after_a_full_last_page(self, underlag: Underlag, pages: dict[str, Any]) -> None:
    own = await self.archive(underlag, 2000)
    assert counts(await underlag.sweep(), "scanned", "linked", "skipped") == (1, 0, 1)
    assert pages["after"] == [None, self.id_of(1332), own]
    assert pages["sizes"] == [1000, 1000, 0]

  async def test_stops_instead_of_asking_for_the_same_full_page_again(self, underlag: Underlag, pages: dict[str, Any]) -> None:
    await self.archive(underlag, 2251)
    pages["ignore_after"] = True
    with pytest.raises(RuntimeError, match="a full page gave no id to continue after"):
      await underlag.sweep()
    assert len(pages["after"]) == 2
    assert not underlag.uploads

  async def test_keeps_the_statement_timeout_code_when_a_page_fails(self, underlag: Underlag, pages: dict[str, Any]) -> None:
    await self.archive(underlag, 2251)
    pages["fail_on"] = 2
    with pytest.raises(DatabaseError, match="^canceling statement due to statement timeout$") as raised:
      await underlag.sweep()
    assert raised.value.code == "57014"  # type: ignore[attr-defined]
    assert not underlag.uploads


class TestUnderlagFromAnotherPath:
  """A verifikat that already carries underlag from another path is left alone (crm#200)."""

  @pytest.mark.parametrize("source", ["file_upload", "api"])
  async def test_is_left_untouched_without_a_download(self, underlag: Underlag, source: str) -> None:
    await underlag.attach(await bokio(underlag), pdf("merged"), upload_source=source)
    assert counts(await underlag.sweep(), "scanned", "linked", "skipped", "unmatched", "failed") == (1, 0, 1, 0, 0)
    assert not underlag.fakes.download_bokio_upload.calls
    assert not await underlag.rows("SELECT id FROM migration_source_records WHERE company_id = :c")

  async def test_a_wizard_file_keyed_to_the_verifikat_is_not_this_imports(self, underlag: Underlag) -> None:
    # The wizard keys its row to the verifikat too; only the upload source tells them apart.
    await underlag.attach(await bokio(underlag), pdf("merged"), own=True, upload_source="file_upload")
    assert counts(await underlag.sweep(), "linked", "skipped") == (0, 1)
    assert not underlag.uploads

  async def test_a_re_run_adds_the_rest_of_a_verifikat_with_only_its_own_files(self, underlag: Underlag) -> None:
    await underlag.attach(await bokio(underlag), pdf("first"), own=True)
    assert counts(await underlag.sweep(), "linked", "skipped") == (1, 0)

  async def test_is_skipped_in_the_dry_run_not_a_would_link(self, underlag: Underlag) -> None:
    await underlag.attach(await bokio(underlag), pdf("merged"))
    assert counts(await underlag.sweep(dry_run=True), "dryRun", "scanned", "linked", "skipped") == (True, 1, 0, 1)

  async def test_applies_to_fortnox_too(self, underlag: Underlag) -> None:
    await underlag.attach(await fortnox(underlag), pdf("other"))
    assert counts(await underlag.sweep(), "provider", "linked", "skipped") == ("fortnox", 0, 1)
    assert not underlag.fakes.download_fortnox_archive_file.calls

  async def test_ignores_unlinked_archive_documents(self, underlag: Underlag) -> None:
    await bokio(underlag)
    await underlag.attach(None, pdf("other"))
    assert counts(await underlag.sweep(), "linked", "skipped") == (1, 0)


class TestLockedYears:
  """Verifikat in a klarmarkerat or locked year (crm#251, crm#1410)."""

  BROKEN, OPEN = "2022-12-29", "2024-01-01"

  async def two_years(self, kit: Underlag) -> tuple[str, str]:
    """A broken first year and a calendar year after it, one file on a verifikat in each."""
    await kit.connect("fortnox")
    await kit.period(self.BROKEN, "2023-12-31")
    await kit.period(self.OPEN, "2024-12-31")
    kit.fakes.fetch_fortnox_financial_years.answer = [
      FortnoxFinancialYear(7, self.BROKEN, "2023-12-31"),
      FortnoxFinancialYear(8, self.OPEN, "2024-12-31"),
    ]
    kit.fakes.fetch_fortnox_file_connections.answer = [connection("file-a", year=7), connection("file-b", number=3, year=8)]
    return await kit.verifikat("A", 12, "2023-05-02"), await kit.verifikat("A", 3, "2024-02-01")

  def downloaded(self, kit: Underlag) -> list[str]:
    return [args[2] for args in kit.fakes.download_fortnox_archive_file.args]

  async def test_reports_a_receipt_in_a_closed_year_as_locked_and_links_the_rest(self, underlag: Underlag) -> None:
    _, open_entry = await self.two_years(underlag)
    await underlag.lock(self.BROKEN)
    result = await underlag.sweep()
    assert counts(result, "scanned", "linked", "locked", "failed", "lockedPeriods") == (2, 1, 1, 0, ["2022/2023"])
    assert self.downloaded(underlag) == ["file-b"]
    assert underlag.linked_to == [open_entry]

  async def test_treats_a_locked_year_that_is_not_closed_as_locked_too(self, underlag: Underlag) -> None:
    broken_entry, _ = await self.two_years(underlag)
    await underlag.lock(self.OPEN, closed=False)
    result = await underlag.sweep()
    assert counts(result, "linked", "locked", "failed", "lockedPeriods") == (1, 1, 0, ["2024"])
    assert underlag.linked_to == [broken_entry]

  async def test_counts_locked_receipts_apart_in_the_dry_run_oldest_year_first(self, underlag: Underlag) -> None:
    await self.two_years(underlag)
    await underlag.lock(self.OPEN)
    await underlag.lock(self.BROKEN)
    result = await underlag.sweep(dry_run=True)
    assert counts(result, "scanned", "linked", "locked", "failed", "lockedPeriods") == (2, 0, 2, 0, ["2022/2023", "2024"])
    assert not self.downloaded(underlag)

  async def test_a_locked_verifikat_with_other_underlag_is_skipped_not_locked(self, underlag: Underlag) -> None:
    broken_entry, _ = await self.two_years(underlag)
    await underlag.attach(broken_entry, pdf("other"))
    await underlag.lock(self.BROKEN)
    assert counts(await underlag.sweep(), "linked", "skipped", "locked", "lockedPeriods") == (1, 1, 0, [])

  async def test_a_file_already_on_its_verifikat_is_there_not_locked(self, underlag: Underlag) -> None:
    broken_entry, open_entry = await self.two_years(underlag)
    await underlag.attach(broken_entry, pdf(), own=True)
    await underlag.lock(self.BROKEN)
    result = await underlag.sweep()
    assert counts(result, "scanned", "linked", "skipped", "locked", "lockedPeriods") == (2, 1, 1, 0, [])
    # The locked verifikat's file is read only to compare its content.
    assert underlag.linked_to == [open_entry]

  async def test_a_file_that_never_reached_the_verifikat_is_still_locked(self, underlag: Underlag) -> None:
    broken_entry, _ = await self.two_years(underlag)
    await underlag.attach(broken_entry, pdf("another file"), own=True)
    await underlag.lock(self.BROKEN)
    result = await underlag.sweep()
    assert counts(result, "linked", "skipped", "locked", "lockedPeriods") == (1, 0, 1, ["2022/2023"])
    assert len(underlag.uploads) == 1

  async def test_keeps_a_file_locked_when_its_content_cannot_be_read(self, underlag: Underlag) -> None:
    broken_entry, _ = await self.two_years(underlag)
    await underlag.attach(broken_entry, pdf(), own=True)
    await underlag.lock(self.BROKEN)
    underlag.fakes.download_fortnox_archive_file.once = [RuntimeError("socket hang up")]
    assert counts(await underlag.sweep(), "linked", "locked", "failed") == (1, 1, 0)

  async def test_takes_them_as_already_there_in_the_dry_run(self, underlag: Underlag) -> None:
    broken_entry, _ = await self.two_years(underlag)
    await underlag.attach(broken_entry, pdf(), own=True)
    await underlag.lock(self.BROKEN)
    assert counts(await underlag.sweep(dry_run=True), "linked", "skipped", "locked") == (1, 1, 0)
    assert not self.downloaded(underlag)

  async def test_a_locked_verifikat_without_files_from_this_import_is_locked_without_a_download(self, underlag: Underlag) -> None:
    _, open_entry = await self.two_years(underlag)
    await underlag.attach(open_entry, pdf(), own=True)
    await underlag.lock(self.BROKEN)
    assert counts(await underlag.sweep(), "locked", "lockedPeriods") == (1, ["2022/2023"])
    assert "file-a" not in self.downloaded(underlag)


class TestFileNames:
  async def test_keeps_a_dotted_bokio_description_as_a_basename(self, underlag: Underlag) -> None:
    await bokio(underlag)
    underlag.fakes.fetch_bokio_uploads.answer = [upload(description="Kvitto 1.2")]
    await underlag.sweep()
    assert underlag.uploaded_names == ["Kvitto 1.2.pdf"]

  async def test_sanitizes_an_extensionless_fortnox_filename(self, underlag: Underlag) -> None:
    await fortnox(underlag, connection("fortnox-file-1", name="../A12"))
    await underlag.sweep()
    assert underlag.uploaded_names == ["A12.pdf"]

  async def test_trusts_sniffed_bytes_over_a_wrong_declared_type(self, underlag: Underlag) -> None:
    await bokio(underlag)
    underlag.fakes.fetch_bokio_uploads.answer = [upload(content_type="image/png")]
    underlag.fakes.download_bokio_upload.answer = BinaryResource(b"\xff\xd8\xff\xe0 jpeg", "application/octet-stream")
    assert counts(await underlag.sweep(), "scanned", "linked", "failed") == (1, 1, 0)
    [document] = await underlag.documents()
    assert (document["file_name"], document["mime_type"]) == ("Kvitto.jpg", "image/jpeg")


class TestRefusedConnection:
  """A connection the provider refuses (B11)."""

  THREE = (connection("f-1"), connection("f-2"), connection("f-3"))

  def downloads(self, kit: Underlag) -> list[tuple[str, str]]:
    return [(args[1], args[2]) for args in kit.fakes.download_fortnox_archive_file.args]

  async def test_refreshes_once_after_a_401_and_retries_the_same_attachment(self, underlag: Underlag) -> None:
    await fortnox(underlag)
    underlag.tokens("expired-token", "fresh-token")
    underlag.fakes.download_fortnox_archive_file.once = [UNAUTHORIZED]
    assert counts(await underlag.sweep(), "scanned", "linked", "failed") == (1, 1, 0)
    # A real refresh of the refused token, not a re-read that hands it back.
    assert underlag.resolve.calls == [
      ((str(underlag.company_id), underlag.consent_id), {}),
      ((str(underlag.company_id), underlag.consent_id), {"rejected_access_token": "expired-token"}),
    ]
    assert self.downloads(underlag) == [("expired-token", "fortnox-file-1"), ("fresh-token", "fortnox-file-1")]

  async def test_stops_once_when_the_refreshed_token_is_refused_too(self, underlag: Underlag) -> None:
    await fortnox(underlag, *self.THREE)
    underlag.tokens("expired-token", "refused-token")
    underlag.fakes.download_fortnox_archive_file.answer = UNAUTHORIZED
    with pytest.raises(ProviderConnectionRefusedError) as raised:
      await underlag.sweep()
    assert (raised.value.provider, raised.value.code, raised.value.provider_status) == ("fortnox", "PROVIDER_AUTH_EXPIRED", 401)
    assert len(self.downloads(underlag)) == 2
    assert not underlag.uploads

  async def test_outlives_the_token_expiring_mid_slice(self, underlag: Underlag) -> None:
    await fortnox(underlag, *self.THREE)
    underlag.tokens("old-token", "new-token")

    def download(_client: Any, token: str, file_id: str) -> BinaryResource:
      if token == "old-token" and file_id != "f-1":
        raise UNAUTHORIZED
      return pdf_resource(file_id)

    underlag.fakes.download_fortnox_archive_file.answer = download
    assert counts(await underlag.sweep(), "scanned", "linked", "failed") == (3, 3, 0)
    assert len(underlag.resolve.calls) == 2
    assert self.downloads(underlag)[-1] == ("new-token", "f-3")

  async def test_a_later_401_on_the_refreshed_token_is_a_refused_connection(self, underlag: Underlag) -> None:
    await fortnox(underlag, *self.THREE)
    underlag.tokens("old-token", "new-token")
    underlag.fakes.download_fortnox_archive_file.once = [UNAUTHORIZED, pdf_resource("1")]
    underlag.fakes.download_fortnox_archive_file.answer = UNAUTHORIZED
    with pytest.raises(ProviderConnectionRefusedError):
      await underlag.sweep()
    assert len(underlag.resolve.calls) == 2
    assert len(self.downloads(underlag)) == 3
    # The file stored before the refusal stays.
    assert len(await underlag.documents()) == 1

  @pytest.mark.parametrize(
    "failure",
    [
      ProviderCallError("PROVIDER_AUTH_EXPIRED", "fortnox", "refresh refused", provider_code="invalid_grant"),
      ProviderCallError("PROVIDER_UPSTREAM_ERROR", "fortnox", "refresh 503", status=503),
      RuntimeError("credential refresh timed out"),
    ],
    ids=["expired consent", "transient", "timed out"],
  )
  async def test_ends_the_slice_on_a_refresh_that_failed(self, underlag: Underlag, failure: Exception) -> None:
    await fortnox(underlag, *self.THREE)
    underlag.tokens("old-token", "unused")
    underlag.resolve.answer = failure
    underlag.fakes.download_fortnox_archive_file.answer = UNAUTHORIZED
    with pytest.raises(type(failure)) as raised:
      await underlag.sweep()
    assert raised.value is failure
    assert len(self.downloads(underlag)) == 1

  async def test_refreshes_and_lists_again_when_the_token_died_before_the_listing(self, underlag: Underlag) -> None:
    await fortnox(underlag)
    underlag.tokens("old-token", "new-token")
    underlag.fakes.fetch_fortnox_financial_years.once = [UNAUTHORIZED]
    assert counts(await underlag.sweep(), "scanned", "linked", "failed") == (1, 1, 0)
    assert underlag.resolve.calls[-1][1] == {"rejected_access_token": "old-token"}

  async def test_a_file_that_fails_for_its_own_reason_is_counted(self, underlag: Underlag) -> None:
    await fortnox(underlag, *self.THREE)
    underlag.fakes.download_fortnox_archive_file.once = [pdf_resource("1"), FortnoxApiError("not found", 404), pdf_resource("3")]
    assert counts(await underlag.sweep(), "scanned", "linked", "failed") == (3, 2, 1)
    assert len(underlag.resolve.calls) == 1

  async def test_stops_at_a_bokio_token_the_provider_refuses(self, underlag: Underlag) -> None:
    await bokio(underlag)
    underlag.fakes.fetch_bokio_uploads.answer = [upload(), upload("up-2")]
    underlag.fakes.download_bokio_upload.answer = BokioApiError("Bokio API error: 401 Unauthorized", 401)
    with pytest.raises(ProviderConnectionRefusedError) as raised:
      await underlag.sweep()
    assert (raised.value.provider, raised.value.code, raised.value.provider_status) == ("bokio", "PROVIDER_AUTH_EXPIRED", 401)
    assert len(underlag.fakes.download_bokio_upload.calls) == 1
    assert len(underlag.resolve.calls) == 1

  async def test_stops_at_a_bokio_listing_refused_for_lack_of_rights(self, underlag: Underlag) -> None:
    await bokio(underlag)
    underlag.fakes.fetch_bokio_uploads.answer = BokioApiError("Bokio API error: 403 Forbidden", 403)
    with pytest.raises(ProviderConnectionRefusedError) as raised:
      await underlag.sweep()
    assert (raised.value.code, raised.value.provider_status) == ("PROVIDER_RESOURCE_FORBIDDEN", 403)
    assert not underlag.fakes.download_bokio_upload.calls


def information(message: str, code: int) -> str:
  return json.dumps({"ErrorInformation": {"error": 1, "message": message, "code": code}})


class TestDocumentScopes:
  RECONNECT = "Fortnox consent lacks archive/connectfile scope: reconnect required"

  @pytest.mark.parametrize(
    ("reader", "refusal", "kept"),
    [
      (
        "fetch_fortnox_financial_years",
        FortnoxApiError("forbidden", 403),
        {"providerStatus": 403, "providerCode": None, "providerMessage": None, "reason": "permission"},
      ),
      # Fortnox answers an unscoped attachment listing with a 400 plus a behörighet message, not only with a 403.
      (
        "fetch_fortnox_financial_years",
        FortnoxApiError("bad request", 400, information("Otillräcklig behörighet för att utföra anropet", 2000663)),
        {
          "providerStatus": 400,
          "providerCode": "2000663",
          "providerMessage": "Otillräcklig behörighet för att utföra anropet",
          "reason": "permission",
        },
      ),
      (
        "fetch_fortnox_financial_years",
        FortnoxApiError("bad request", 400, information("Det finns ingen aktiv licens för önskat scope", 2001101)),
        {"providerStatus": 400, "providerCode": "2001101", "providerMessage": "Det finns ingen aktiv licens för önskat scope", "reason": "license"},
      ),
      (
        "download_fortnox_archive_file",
        FortnoxApiError("forbidden", 403),
        {"providerStatus": 403, "providerCode": None, "providerMessage": None, "reason": "permission"},
      ),
    ],
    ids=["listing 403", "listing 400 permission", "listing 400 licence", "download 403"],
  )
  async def test_a_refusal_asks_for_a_reconnect_and_keeps_what_fortnox_answered(
    self, underlag: Underlag, reader: str, refusal: FortnoxApiError, kept: dict[str, Any]
  ) -> None:
    await fortnox(underlag)
    getattr(underlag.fakes, reader).answer = refusal
    with pytest.raises(FortnoxDocumentScopesRequiredError, match=self.RECONNECT) as raised:
      await underlag.sweep()
    assert raised.value.refusal == kept


class TestReSyncedYear:
  """A reversed copy of each verifikat beside the live one (PH 163): replacing a year by an SIE re-sync reverses the first
  import's copy, and both copies carry the same source ref."""

  async def copies(self, kit: Underlag) -> tuple[str, str]:
    """The reversed first copy and the live one of A12."""
    first = await fortnox(kit)
    await kit.reverse(first, DAY)
    return first, await kit.verifikat("A", 12, DAY)

  async def test_links_the_file_to_the_live_copy(self, underlag: Underlag) -> None:
    _, live = await self.copies(underlag)
    assert counts(await underlag.sweep(), "scanned", "linked", "unmatched", "failed") == (1, 1, 0, 0)
    assert (underlag.linked_to, underlag.uploads[0][1]["idempotency_key"]) == ([live], live)

  async def test_counts_the_live_copy_as_a_would_link_in_the_dry_run(self, underlag: Underlag) -> None:
    await self.copies(underlag)
    assert counts(await underlag.sweep(dry_run=True), "dryRun", "linked", "unmatched") == (True, 1, 0)
    assert not underlag.fakes.download_fortnox_archive_file.calls

  async def test_links_a_bokio_receipt_to_the_live_copy_too(self, underlag: Underlag) -> None:
    await underlag.reverse(await bokio(underlag), DAY)
    live = await underlag.verifikat("V", 33, DAY)
    assert counts(await underlag.sweep(), "provider", "linked", "unmatched") == ("bokio", 1, 0)
    assert underlag.linked_to == [live]

  async def test_leaves_a_ref_only_reversed_copies_carry_unmatched(self, underlag: Underlag) -> None:
    await underlag.reverse(await fortnox(underlag), DAY)
    result = await underlag.sweep()
    assert counts(result, "scanned", "linked", "unmatched", "failed") == (1, 0, 1, 0)
    assert result["unmatchedSamples"] == [{"uploadId": "fortnox-file-1", "voucher": "A12", "date": "2021-02-04", "reason": "only_reversed"}]
    assert not underlag.fakes.download_fortnox_archive_file.calls

  async def test_refuses_two_live_copies_beside_a_reversed_one(self, underlag: Underlag) -> None:
    await self.copies(underlag)
    await underlag.verifikat("A", 12, DAY, legacy=True)
    result = await underlag.sweep()
    assert counts(result, "linked", "unmatched") == (0, 1)
    assert result["unmatchedSamples"][0]["reason"] == "several_posted"
    assert not underlag.uploads

  async def test_reports_the_live_copy_in_a_closed_year_as_locked(self, underlag: Underlag) -> None:
    await self.copies(underlag)
    await underlag.lock(YEAR[0])
    assert counts(await underlag.sweep(), "linked", "locked", "unmatched", "failed") == (0, 1, 0, 0)
    assert not underlag.fakes.download_fortnox_archive_file.calls

  async def test_leaves_the_live_copy_alone_when_it_carries_other_underlag(self, underlag: Underlag) -> None:
    _, live = await self.copies(underlag)
    await underlag.attach(live, pdf("other"))
    assert counts(await underlag.sweep(), "linked", "skipped", "unmatched") == (0, 1, 0)
    assert not underlag.fakes.download_fortnox_archive_file.calls

  async def test_links_the_live_copy_although_the_reversed_one_kept_the_file(self, underlag: Underlag) -> None:
    first, live = await self.copies(underlag)
    await underlag.attach(first, pdf(), own=True)
    assert counts(await underlag.sweep(), "linked", "skipped") == (1, 0)
    assert underlag.linked_to == [live]


class TestBokioUploadOnAReversedCopy:
  """A Bokio upload recorded against its file on the reversed copy (#51): record_bokio_upload keeps an upload's first
  document, so the live copy's is refused as a conflict. The file is on the live verifikat by then."""

  async def resynced(self, kit: Underlag) -> tuple[str, str]:
    """An earlier run linked and recorded the receipt on the first copy, which the re-run migration then reversed."""
    first = await bokio(kit)
    await kit.sweep()
    await kit.reverse(first, DAY)
    kit.uploads.clear()
    return first, await kit.verifikat("V", 33, DAY)

  async def test_links_the_file_to_the_live_copy_and_counts_it_linked(self, underlag: Underlag) -> None:
    first, live = await self.resynced(underlag)
    assert counts(await underlag.sweep(), "provider", "linked", "skipped", "failed") == ("bokio", 1, 0, 0)
    assert underlag.linked_to == [live]
    documents = {document["entry"]: document["id"] for document in await underlag.documents()}
    # The upload keeps naming its first document; each run that linked has its arrival.
    assert await underlag.rows("SELECT CAST(target_id AS text) AS target FROM migration_source_records WHERE company_id = :c") == [{"target": documents[first]}]
    assert len(await underlag.rows("SELECT id FROM arrivals WHERE company_id = :c")) == 2

  async def test_skips_it_on_the_next_run_without_a_failure(self, underlag: Underlag) -> None:
    await self.resynced(underlag)
    await underlag.sweep()
    underlag.uploads.clear()
    assert counts(await underlag.sweep(), "linked", "skipped", "failed") == (0, 1, 0)
    assert not underlag.uploads

  async def test_a_conflict_no_reversed_copy_explains_is_a_failure(self, underlag: Underlag) -> None:
    await self.resynced(underlag)
    underlag.fakes.download_bokio_upload.answer = pdf_resource("other content")
    assert counts(await underlag.sweep(), "linked", "failed") == (0, 1)
    assert len(await underlag.rows("SELECT id FROM arrivals WHERE company_id = :c")) == 1


class TestTimeBudgetAndCursor:
  THREE = (connection("file-c", name="c.pdf"), connection("file-a", name="a.pdf"), connection("file-b", name="b.pdf"))

  def costs(self, kit: Underlag, *, listing: float = 0) -> list[float]:
    """Each download costs 100 ms of the injected clock, and the listing `listing`."""
    clock = [0.0]
    kit.fakes.download_fortnox_archive_file.answer = ticking(clock, 100, lambda: str(clock[0]))

    def connections(*_args: Any) -> list[Any]:
      clock[0] += listing
      return list(self.THREE)

    kit.fakes.fetch_fortnox_file_connections.answer = connections
    return clock

  async def test_stops_once_the_budget_is_spent_and_hands_back_a_cursor(self, underlag: Underlag) -> None:
    await fortnox(underlag)
    clock = self.costs(underlag)
    first = await underlag.sweep(time_budget_ms=50, now=lambda: clock[0])
    assert counts(first, "total", "scanned", "linked", "partial", "nextCursor") == (3, 1, 1, True, "file-a")
    second = await underlag.sweep(cursor=first["nextCursor"], time_budget_ms=1_000_000, now=lambda: clock[0])
    assert counts(second, "total", "scanned", "linked", "partial", "nextCursor") == (3, 2, 2, False, None)
    assert underlag.uploaded_names == ["a.pdf", "b.pdf", "c.pdf"]

  async def test_spends_the_budget_on_attachments_not_on_the_listing(self, underlag: Underlag) -> None:
    await fortnox(underlag)
    clock = self.costs(underlag, listing=1000)
    result = await underlag.sweep(time_budget_ms=150, now=lambda: clock[0])
    assert counts(result, "total", "scanned", "linked", "partial", "nextCursor") == (3, 2, 2, True, "file-b")

  async def test_stops_at_an_absolute_sweep_deadline_the_listing_counts_against(self, underlag: Underlag) -> None:
    await fortnox(underlag)
    clock = self.costs(underlag, listing=1000)
    result = await underlag.sweep(time_budget_ms=1_000_000, sweep_deadline=1150, now=lambda: clock[0])
    assert counts(result, "total", "scanned", "linked", "partial", "nextCursor") == (3, 2, 2, True, "file-b")

  async def test_always_handles_at_least_one_attachment(self, underlag: Underlag) -> None:
    await fortnox(underlag, *self.THREE)
    result = await underlag.sweep(time_budget_ms=0, now=lambda: 0)
    assert counts(result, "scanned", "linked", "partial", "nextCursor") == (1, 1, True, "file-a")

  async def test_a_cursor_past_the_last_id_is_a_complete_empty_slice(self, underlag: Underlag) -> None:
    await fortnox(underlag, *self.THREE)
    result = await underlag.sweep(cursor="file-z")
    assert counts(result, "total", "scanned", "linked", "partial", "nextCursor") == (3, 0, 0, False, None)

  @pytest.mark.parametrize(("provider", "names"), [("fortnox", ["c.pdf"]), ("bokio", ["b.pdf", "c.pdf"])])
  async def test_a_retried_slice_starts_where_the_saved_run_of_the_same_provider_reached(self, underlag: Underlag, provider: str, names: list[str]) -> None:
    await fortnox(underlag, *self.THREE)
    distinct_files(underlag)
    result = await underlag.sweep(cursor="file-a", saved_run={"provider": provider, "complete": False, "nextCursor": "file-b"})
    assert counts(result, "total", "scanned", "linked", "partial") == (3, len(names), len(names), False)
    assert underlag.uploaded_names == names

  async def test_resumes_after_the_last_handled_id_when_the_list_changed(self, underlag: Underlag) -> None:
    # A file sorting before the resume point appeared and file-b is gone: an index cursor would skip one.
    await fortnox(underlag, *(connection(f"file-{n}", name=f"{n}.pdf") for n in "0acd"))
    distinct_files(underlag)
    result = await underlag.sweep(cursor="file-a")
    assert counts(result, "total", "scanned", "linked", "partial") == (4, 2, 2, False)
    assert underlag.uploaded_names == ["c.pdf", "d.pdf"]

  async def test_retries_the_file_in_flight_when_the_execution_budget_is_cut(self, underlag: Underlag) -> None:
    await fortnox(underlag, *self.THREE)
    underlag.fakes.download_fortnox_archive_file.once = [pdf_resource("a"), ExecutionBudgetExceeded("underlag-test")]
    result = await underlag.sweep()
    # The retried file is scanned once, by the slice that finishes it.
    assert counts(result, "partial", "nextCursor", "failed", "linked", "scanned") == (True, "file-a", 0, 1, 1)
    assert len(underlag.fakes.download_fortnox_archive_file.calls) == 2

  async def test_a_file_cut_as_the_first_of_its_slice_is_failed_and_passed(self, underlag: Underlag) -> None:
    await fortnox(underlag, *self.THREE)
    distinct_files(underlag)
    underlag.fakes.download_fortnox_archive_file.once = [ExecutionBudgetExceeded("underlag-test")]
    assert counts(await underlag.sweep(), "failed", "linked", "partial") == (1, 2, False)

  async def test_a_cut_ends_a_slice_whose_listing_ran_past_the_sweep_deadline(self, underlag: Underlag) -> None:
    await fortnox(underlag)
    clock = self.costs(underlag, listing=1000)
    underlag.fakes.download_fortnox_archive_file.answer = ExecutionBudgetExceeded("underlag-test")
    # The file never had a sweep to fail in: it stays next in line instead of being counted failed.
    with pytest.raises(ExecutionBudgetExceeded):
      await underlag.sweep(time_budget_ms=1_000_000, sweep_deadline=900, now=lambda: clock[0])
    assert len(underlag.fakes.download_fortnox_archive_file.calls) == 1

  async def test_a_late_slice_still_moves_by_the_one_file_that_finishes(self, underlag: Underlag) -> None:
    await fortnox(underlag)
    clock = self.costs(underlag, listing=1000)
    result = await underlag.sweep(time_budget_ms=1_000_000, sweep_deadline=900, now=lambda: clock[0])
    assert counts(result, "scanned", "linked", "failed", "partial", "nextCursor") == (1, 1, 0, True, "file-a")

  async def test_stops_before_the_next_file_when_the_continuation_loses_the_run(self, underlag: Underlag) -> None:
    await fortnox(underlag, *self.THREE)
    answers = [True, False]

    async def should_continue() -> bool:
      return answers.pop(0)

    result = await underlag.sweep(should_continue=should_continue)
    assert counts(result, "partial", "nextCursor", "failed", "linked") == (True, "file-a", 0, 1)
    assert answers == []
    assert len(underlag.fakes.download_fortnox_archive_file.calls) == 1
