"""Port of the customer-invoice half of src/extensions/general/arcim-migration/__tests__/import-documents.test.ts (#165):
each migrated customer invoice gets the provider's own PDF of it, on the invoice and on the verifikat that booked it.
Against the real database (underlag_sweep.py), so the deliveries, the deletions and the refused links are the real ones."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from api.common.execution_budget import ExecutionBudgetExceeded
from api.migration_providers import import_documents
from api.migration_providers.fortnox_attachments import FortnoxBookingVoucher
from api.migration_providers.import_documents import ProviderConnectionRefusedError
from api.migration_providers.provider_errors import FortnoxApiError
from api.migration_providers.provider_http import BinaryResource
from api.migration_providers.visma_attachments import VismaFileDownloadError
from api.migration_providers.visma_client import VismaApiError
from api.tests.import_export.underlag_sweep import ACCOUNT, Underlag, counts, pdf, pdf_resource
from api.tests.import_export.underlag_sweep import bare as bare
from api.tests.import_export.underlag_sweep import bucket_fixture as bucket_fixture
from api.tests.import_export.underlag_sweep import underlag as underlag
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

DAY = "2021-03-05"
YEAR = "2021-02-04"
B7 = FortnoxBookingVoucher("B", 7, 3)
NOTHING = {"scanned": 0, "linked": 0, "invoiceOnly": 0, "skipped": 0, "locked": 0, "failed": 0, "refused": 0}


def copies(**some: int) -> dict[str, int]:
  return {**NOTHING, **some}


async def books(kit: Underlag, provider: str = "fortnox", *tokens: str) -> str:
  """A connection and the migrated verifikat B7, no files on verifikat."""
  await kit.connect(provider, *tokens)
  await kit.period(YEAR, "2021-12-31")
  return await kit.verifikat("B", 7, DAY)


async def two_linked_invoices(kit: Underlag) -> None:
  """Invoices 1001 and 1002, on verifikat of their own."""
  await kit.invoice("1001", await books(kit))
  await kit.invoice("1002", await kit.verifikat("B", 8, DAY))


async def deliveries(kit: Underlag) -> list[dict[str, Any]]:
  return await kit.rows("""
    SELECT CAST(invoice_id AS text) AS invoice, channel, provider, provider_message_id, CAST(document_attachment_id AS text) AS document
    FROM invoice_deliveries WHERE company_id = :c ORDER BY provider_message_id
  """)


async def entries_of_documents(kit: Underlag) -> list[str | None]:
  return [document["entry"] for document in await kit.documents()]


class TestFortnoxCopies:
  async def test_stores_the_copy_records_the_delivery_and_anchors_it(self, underlag: Underlag) -> None:
    entry = await books(underlag)
    invoice = await underlag.invoice("1001", entry)
    result = await underlag.sweep()

    assert result["customerInvoicePdfs"] == copies(scanned=1, linked=1)
    assert counts(result, "scanned", "linked", "unmatched", "failed") == (1, 1, 0, 0)
    # The invoice's own link is a live migrated verifikat: Fortnox is not asked.
    assert not underlag.fakes.fetch_fortnox_invoice_booking_voucher.calls
    assert underlag.fakes.fetch_fortnox_invoice_preview.args[0][1:] == ("token", "1001")
    # Stored unlinked: only a file its delivery holds may reach the verifikat.
    [(file, metadata)] = underlag.uploads
    assert (file["name"], file["type"]) == ("Faktura 1001.pdf", "application/pdf")
    assert metadata == {"upload_source": "api", "idempotency_key": entry, "extractionOwner": "none"}
    [document] = await underlag.documents()
    assert (document["entry"], document["link_basis"], document["link_evidence"]) == (
      entry,
      "import_carried_over",
      {"source_system": "provider_migration"},
    )
    assert await deliveries(underlag) == [
      {"invoice": invoice, "channel": "import", "provider": "fortnox", "provider_message_id": f"invoice:1001:{invoice}", "document": document["id"]}
    ]
    [arrival] = await underlag.rows("SELECT source, source_meta FROM arrivals WHERE company_id = :c")
    assert (arrival["source"], arrival["source_meta"]["invoice_id"], arrival["source_meta"]["journal_entry_id"]) == ("migration", invoice, entry)

  @pytest.mark.parametrize("status", ["paid", "sent", "credited"])
  async def test_archives_every_issued_invoice(self, underlag: Underlag, status: str) -> None:
    await underlag.invoice("1001", await books(underlag), status=status)
    assert (await underlag.sweep())["customerInvoicePdfs"] == copies(scanned=1, linked=1)
    assert len(await deliveries(underlag)) == 1

  async def test_leaves_out_drafts_and_cancelled_invoices(self, underlag: Underlag) -> None:
    await books(underlag)
    await underlag.invoice("1001", status="draft")
    await underlag.invoice("1002", status="cancelled")
    assert counts(await underlag.sweep(), "total", "scanned") == (0, 0)
    assert not underlag.fakes.fetch_fortnox_invoice_preview.calls

  async def test_leaves_out_the_invoices_of_another_connection(self, underlag: Underlag) -> None:
    await underlag.invoice("1001", await books(underlag), account="5569999999")
    assert (await underlag.sweep())["total"] == 0

  async def test_resolves_the_verifikat_fortnox_names_never_the_invoice_number(self, underlag: Underlag) -> None:
    entry = await books(underlag)
    await underlag.period("2022-01-01", "2022-12-31")
    # The invoice number read as a voucher number, and B7 again in the next year: neither may be picked.
    await underlag.verifikat("A", 1001, DAY)
    await underlag.verifikat("B", 7, "2022-03-05")
    await underlag.invoice("1001", status="sent")
    underlag.fakes.fetch_fortnox_invoice_booking_voucher.answer = B7
    assert (await underlag.sweep())["customerInvoicePdfs"] == copies(scanned=1, linked=1)
    assert underlag.fakes.fetch_fortnox_invoice_booking_voucher.args[0][1:] == ("token", "1001")
    assert await entries_of_documents(underlag) == [entry]

  async def test_asks_fortnox_when_the_invoice_links_a_reversed_copy(self, underlag: Underlag) -> None:
    first = await books(underlag)
    await underlag.invoice("1001", first, status="sent")
    await underlag.reverse(first, DAY)
    live = await underlag.verifikat("B", 7, DAY)
    underlag.fakes.fetch_fortnox_invoice_booking_voucher.answer = B7
    assert (await underlag.sweep())["customerInvoicePdfs"] == copies(scanned=1, linked=1)
    assert await entries_of_documents(underlag) == [live]

  @pytest.mark.parametrize(
    ("vouchers", "booking", "reason"),
    [
      (2, B7, "several_posted"),
      (0, B7, "no_verifikat"),
      (1, None, "no_voucher_ref"),
      (1, FortnoxBookingVoucher("B", 7, 99), "no_voucher_ref"),
    ],
    ids=["two live verifikat", "no migrated verifikat", "never booked", "unknown financial year"],
  )
  async def test_archives_it_on_the_invoice_only_when_no_verifikat_is_singled_out(
    self, underlag: Underlag, vouchers: int, booking: FortnoxBookingVoucher | None, reason: str
  ) -> None:
    await underlag.connect("fortnox")
    await underlag.period(YEAR, "2021-12-31")
    for _ in range(vouchers):
      await underlag.verifikat("B", 7, DAY, legacy=True)
    await underlag.invoice("1001", status="sent")
    underlag.fakes.fetch_fortnox_invoice_booking_voucher.answer = booking
    result = await underlag.sweep()
    assert result["customerInvoicePdfs"] == copies(scanned=1, invoiceOnly=1)
    assert counts(result, "linked", "unmatched") == (1, 0)
    # On the invoice, never on a guessed verifikat.
    assert len(await deliveries(underlag)) == 1
    assert await entries_of_documents(underlag) == [None]
    assert underlag.uploads[0][1] == {"upload_source": "api", "extractionOwner": "none"}
    assert underlag.log.of("info")[-1][1]["invoiceOnlyByReason"] == {reason: 1}

  async def test_stops_asking_after_the_invoice_register_is_refused(self, underlag: Underlag) -> None:
    await books(underlag)
    await underlag.invoice("1001", status="sent")
    await underlag.invoice("1002", status="sent")
    underlag.fakes.fetch_fortnox_invoice_booking_voucher.answer = FortnoxApiError("forbidden", 403)
    result = await underlag.sweep()
    assert len(underlag.fakes.fetch_fortnox_invoice_booking_voucher.calls) == 1
    assert result["unreachableSources"] == [{"source": "customer_invoice_files", "scope": "invoice", "reason": "permission", "providerMessage": None}]
    assert result["customerInvoicePdfs"] == copies(scanned=2)
    assert not underlag.uploads

  async def test_reports_a_verifikat_in_a_locked_year_as_locked(self, underlag: Underlag) -> None:
    await underlag.invoice("1001", await books(underlag))
    await underlag.lock(YEAR, closed=False)
    result = await underlag.sweep()
    assert (result["customerInvoicePdfs"], result["lockedPeriods"]) == (copies(scanned=1, locked=1), ["2021"])
    assert not underlag.fakes.fetch_fortnox_invoice_preview.calls

  async def test_goes_on_the_invoice_only_when_the_verifikat_carries_other_underlag(self, underlag: Underlag) -> None:
    entry = await books(underlag)
    await underlag.invoice("1001", entry)
    await underlag.attach(entry, pdf("other"))
    assert (await underlag.sweep())["customerInvoicePdfs"] == copies(scanned=1, invoiceOnly=1)
    assert sorted(await entries_of_documents(underlag), key=str) == sorted([None, entry], key=str)
    assert len(await deliveries(underlag)) == 1

  async def test_skips_an_invoice_that_holds_its_copy_before_any_call(self, underlag: Underlag) -> None:
    await underlag.invoice("1001", await books(underlag))
    await underlag.sweep()
    underlag.uploads.clear()
    underlag.fakes.fetch_fortnox_invoice_preview.calls.clear()
    # A new preview is a new rendering: the invoice, not the content, says it is done.
    underlag.fakes.fetch_fortnox_invoice_preview.answer = pdf_resource("rendered again")
    result = await underlag.sweep()
    assert (result["customerInvoicePdfs"], result["skipped"]) == (copies(scanned=1, skipped=1), 1)
    assert not underlag.fakes.fetch_fortnox_invoice_booking_voucher.calls
    assert not underlag.fakes.fetch_fortnox_invoice_preview.calls
    assert not underlag.uploads
    assert len(await deliveries(underlag)) == 1

  async def test_discards_its_copy_when_another_run_recorded_the_invoice_first(self, underlag: Underlag) -> None:
    invoice = await underlag.invoice("1001", await books(underlag))
    theirs = await underlag.attach(None, pdf("their rendering"))

    async def preview(*_args: Any) -> BinaryResource:
      await import_documents.record_imported_invoice_delivery(
        underlag.session,
        company_id=str(underlag.company_id),
        user_id=str(underlag.user_id),
        invoice_id=invoice,
        provider="fortnox",
        provider_message_id="invoice:1001:other-run",
        document_id=theirs,
      )
      return pdf_resource("ours")

    underlag.fakes.fetch_fortnox_invoice_preview.answer = preview
    assert (await underlag.sweep())["customerInvoicePdfs"] == copies(scanned=1, skipped=1)
    assert len(underlag.uploads) == 1
    assert [document["id"] for document in await underlag.documents()] == [theirs]

  async def test_discards_its_copy_when_the_delivery_cannot_be_recorded(self, underlag: Underlag) -> None:
    await underlag.invoice("1001", await books(underlag))
    underlag.fakes.patch(import_documents, "record_imported_invoice_delivery", RuntimeError("Failed to persist imported invoice delivery"))
    assert (await underlag.sweep())["customerInvoicePdfs"] == copies(scanned=1, failed=1)
    assert len(underlag.uploads) == 1
    assert await underlag.documents() == []

  async def test_keeps_a_held_copy_on_the_invoice_when_the_link_is_refused(self, underlag: Underlag, monkeypatch: pytest.MonkeyPatch) -> None:
    await underlag.invoice("1001", await books(underlag))
    record = import_documents.record_imported_invoice_delivery

    async def locked_meanwhile(*args: Any, **kwargs: Any) -> str | None:
      delivery = await record(*args, **kwargs)
      await underlag.lock(YEAR)
      return delivery

    monkeypatch.setattr(import_documents, "record_imported_invoice_delivery", locked_meanwhile)
    assert (await underlag.sweep())["customerInvoicePdfs"] == copies(scanned=1, invoiceOnly=1)
    assert await entries_of_documents(underlag) == [None]
    assert [args[0] for args in underlag.log.of("warn")] == ["invoice copy left on the invoice only: verifikat link refused"]

  async def test_stores_nothing_when_the_answer_is_not_a_pdf(self, underlag: Underlag) -> None:
    await underlag.invoice("1001", await books(underlag))
    underlag.fakes.fetch_fortnox_invoice_preview.answer = BinaryResource(b"<html>Inloggning</html>", "application/pdf")
    assert (await underlag.sweep())["customerInvoicePdfs"] == copies(scanned=1, failed=1)
    assert not underlag.uploads
    assert not await deliveries(underlag)

  async def test_retries_a_copy_the_execution_budget_cut_in_flight(self, underlag: Underlag) -> None:
    await two_linked_invoices(underlag)
    underlag.fakes.fetch_fortnox_invoice_preview.once = [pdf_resource("1"), ExecutionBudgetExceeded("underlag-test")]
    result = await underlag.sweep()
    assert counts(result, "partial", "failed", "scanned", "nextCursor") == (True, 0, 1, "ci:1001")
    assert result["customerInvoicePdfs"] == copies(scanned=1, linked=1)
    assert len(await deliveries(underlag)) == 1

  async def test_counts_a_copy_cut_as_the_first_of_its_slice_as_failed(self, underlag: Underlag) -> None:
    await underlag.invoice("1001", await books(underlag))
    underlag.fakes.fetch_fortnox_invoice_preview.once = [ExecutionBudgetExceeded("underlag-test")]
    result = await underlag.sweep()
    assert (result["customerInvoicePdfs"], result["partial"]) == (copies(scanned=1, failed=1), False)

  async def test_the_dry_run_counts_a_linked_invoice_and_leaves_an_unlinked_one(self, underlag: Underlag) -> None:
    await underlag.invoice("1001", await books(underlag))
    await underlag.invoice("1002", status="sent")
    assert (await underlag.sweep(dry_run=True))["customerInvoicePdfs"] == copies(scanned=2, linked=1)
    assert not underlag.fakes.fetch_fortnox_invoice_booking_voucher.calls
    assert not underlag.fakes.fetch_fortnox_invoice_preview.calls
    assert not underlag.uploads


class TestRefusedCopies:
  """A copy Fortnox will not hand out: remembered for a week, not asked again."""

  BODY = json.dumps({"ErrorInformation": {"error": 1, "message": "Kan inte skapa utskrift.", "code": 2000999}})
  BAD_REQUEST = FortnoxApiError("Fortnox API error: 400 Bad Request", 400, BODY)

  async def keep(self, kit: Underlag, *, days_ago: int) -> None:
    at = (datetime.now(UTC) - timedelta(days=days_ago)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    value = {ACCOUNT: {"1001": {"status": 400, "code": "2000999", "message": None, "at": at}}}
    await kit.session.execute(
      text("""
        INSERT INTO extension_data (user_id, company_id, extension_id, key, value)
        VALUES (:u, :c, 'arcim-migration', 'customer_invoice_copy_refusals', CAST(:v AS jsonb))
      """),
      {"u": kit.user_id, "c": kit.company_id, "v": json.dumps(value)},
    )

  async def kept(self, kit: Underlag) -> Any:
    rows = await kit.rows("SELECT value FROM extension_data WHERE company_id = :c AND key = 'customer_invoice_copy_refusals'")
    return rows[0]["value"] if rows else None

  async def test_counts_a_400_on_one_invoice_as_refused_and_goes_on(self, underlag: Underlag) -> None:
    await two_linked_invoices(underlag)
    underlag.fakes.fetch_fortnox_invoice_preview.once = [self.BAD_REQUEST]
    result = await underlag.sweep()
    assert counts(result, "failed", "linked") == (1, 1)
    assert result["customerInvoicePdfs"] == copies(scanned=2, linked=1, failed=1, refused=1)
    kept = await self.kept(underlag)
    assert kept[ACCOUNT]["1001"].pop("at").endswith("Z")
    assert kept == {ACCOUNT: {"1001": {"status": 400, "code": "2000999", "message": "Kan inte skapa utskrift."}}}

  async def test_logs_one_warning_for_the_call_naming_the_answer(self, underlag: Underlag) -> None:
    await two_linked_invoices(underlag)
    underlag.fakes.fetch_fortnox_invoice_preview.answer = self.BAD_REQUEST
    await underlag.sweep()
    assert underlag.log.of("error") == []
    [(message, meta)] = underlag.log.of("warn")
    assert "would not hand out" in message
    assert (meta["refused"], meta["retryAfterDays"]) == (2, 7)
    assert meta["causes"] == [{"status": 400, "code": "2000999", "message": "Kan inte skapa utskrift.", "count": 2}]
    # The answer, never the invoice it was about.
    assert "1001" not in str(meta)

  async def test_does_not_ask_again_for_an_invoice_an_earlier_run_was_refused(self, underlag: Underlag) -> None:
    await underlag.invoice("1001", await books(underlag))
    await self.keep(underlag, days_ago=1)
    before = await self.kept(underlag)
    result = await underlag.sweep()
    assert not underlag.fakes.fetch_fortnox_invoice_preview.calls
    assert not underlag.fakes.fetch_fortnox_invoice_booking_voucher.calls
    assert counts(result, "failed", "linked") == (1, 0)
    assert result["customerInvoicePdfs"] == copies(scanned=1, failed=1, refused=1)
    assert await self.kept(underlag) == before
    assert underlag.log.of("error") == []

  async def test_asks_once_more_when_the_kept_refusal_is_older_than_a_week(self, underlag: Underlag) -> None:
    await underlag.invoice("1001", await books(underlag))
    await self.keep(underlag, days_ago=8)
    assert (await underlag.sweep())["customerInvoicePdfs"] == copies(scanned=1, linked=1)
    assert len(underlag.fakes.fetch_fortnox_invoice_preview.calls) == 1

  async def test_keeps_nothing_for_an_answer_a_retry_may_cure(self, underlag: Underlag) -> None:
    await two_linked_invoices(underlag)
    underlag.fakes.fetch_fortnox_invoice_preview.once = [
      FortnoxApiError("Fortnox API error: 429 Too Many Requests", 429),
      FortnoxApiError("Fortnox API error: 500 Internal Server Error", 500),
    ]
    assert (await underlag.sweep())["customerInvoicePdfs"] == copies(scanned=2, failed=2)
    assert await self.kept(underlag) is None
    assert [args[0] for args in underlag.log.of("error")] == ["failed to import a customer invoice copy"] * 2

  async def test_keeps_nothing_in_a_dry_run(self, underlag: Underlag) -> None:
    await books(underlag)
    await underlag.invoice("1001")
    underlag.fakes.fetch_fortnox_invoice_booking_voucher.answer = self.BAD_REQUEST
    await underlag.sweep(dry_run=True)
    assert await self.kept(underlag) is None

  async def test_still_imports_when_the_kept_refusals_cannot_be_read(self, underlag: Underlag) -> None:
    await underlag.invoice("1001", await books(underlag))
    underlag.fakes.patch(import_documents, "read_copy_refusals", RuntimeError("customer invoice copy refusals not read: timeout"))
    assert (await underlag.sweep())["customerInvoicePdfs"] == copies(scanned=1, linked=1)

  async def test_a_refusal_an_archived_invoice_no_longer_needs_is_dropped(self, underlag: Underlag) -> None:
    await underlag.invoice("1001", await books(underlag))
    await underlag.sweep()
    await self.keep(underlag, days_ago=1)
    await underlag.invoice("1002", await underlag.verifikat("B", 8, DAY))
    underlag.fakes.fetch_fortnox_invoice_preview.answer = self.BAD_REQUEST
    await underlag.sweep()
    assert list((await self.kept(underlag))[ACCOUNT]) == ["1002"]


class TestVismaCopies:
  """Visma keys an invoice by its Id: the source record holds it, the printed number is the invoice's own."""

  async def invoices(self, kit: Underlag, *tokens: str) -> tuple[str, str, str]:
    """Verifikat B7, an invoice linked to it and one without a link."""
    entry = await books(kit, "visma", *tokens)
    linked = await kit.invoice("15240", entry, source_id="visma-guid-1")
    return entry, linked, await kit.invoice("15241", status="sent", source_id="visma-guid-2")

  async def test_archives_vismas_pdf_on_the_invoice_and_on_its_verifikat(self, underlag: Underlag) -> None:
    entry = await books(underlag, "visma")
    invoice = await underlag.invoice("15240", entry, source_id="visma-guid-1")
    assert (await underlag.sweep())["customerInvoicePdfs"] == copies(scanned=1, linked=1)
    assert underlag.fakes.fetch_visma_invoice_pdf.args[0][1:] == ("token", "visma-guid-1")
    assert underlag.uploaded_names == ["Faktura 15240.pdf"]
    [delivery] = await deliveries(underlag)
    assert (delivery["invoice"], delivery["provider"], delivery["provider_message_id"]) == (invoice, "visma", f"invoice:15240:{invoice}")
    assert await entries_of_documents(underlag) == [entry]
    # Nothing of Fortnox's is asked.
    assert not underlag.fakes.fetch_fortnox_financial_years.calls
    assert not underlag.fakes.fetch_fortnox_invoice_preview.calls

  async def test_keeps_the_copy_on_the_invoice_only_without_a_linked_verifikat(self, underlag: Underlag) -> None:
    await books(underlag, "visma")
    invoice = await underlag.invoice("15241", status="sent", source_id="visma-guid-2")
    assert (await underlag.sweep())["customerInvoicePdfs"] == copies(scanned=1, invoiceOnly=1)
    assert underlag.fakes.fetch_visma_invoice_pdf.args[0][1:] == ("token", "visma-guid-2")
    assert [delivery["invoice"] for delivery in await deliveries(underlag)] == [invoice]
    assert await entries_of_documents(underlag) == [None]
    assert underlag.uploads[0][1] == {"upload_source": "api", "extractionOwner": "none"}

  async def test_counts_both_kinds_in_the_dry_run(self, underlag: Underlag) -> None:
    await self.invoices(underlag)
    assert (await underlag.sweep(dry_run=True))["customerInvoicePdfs"] == copies(scanned=2, linked=1, invoiceOnly=1)
    assert not underlag.fakes.fetch_visma_invoice_pdf.calls

  async def test_skips_an_invoice_that_holds_its_copy(self, underlag: Underlag) -> None:
    await self.invoices(underlag)
    await underlag.sweep()
    underlag.fakes.fetch_visma_invoice_pdf.calls.clear()
    assert (await underlag.sweep())["customerInvoicePdfs"] == copies(scanned=2, skipped=2)
    assert not underlag.fakes.fetch_visma_invoice_pdf.calls

  async def test_reports_a_refused_register_once(self, underlag: Underlag) -> None:
    await self.invoices(underlag)
    underlag.fakes.fetch_visma_invoice_pdf.answer = VismaApiError("forbidden", 403)
    result = await underlag.sweep()
    assert len(underlag.fakes.fetch_visma_invoice_pdf.calls) == 1
    assert result["unreachableSources"] == [{"source": "customer_invoice_files", "scope": "invoice", "reason": "permission", "providerMessage": None}]
    assert not await deliveries(underlag)

  async def test_a_link_the_storage_would_not_serve_is_one_failed_copy(self, underlag: Underlag) -> None:
    await self.invoices(underlag)
    underlag.fakes.fetch_visma_invoice_pdf.once = [VismaFileDownloadError("VISMA_INVOICE_PDF_DOWNLOAD_FAILED: 404", 404)]
    result = await underlag.sweep()
    assert result["customerInvoicePdfs"] == copies(scanned=2, failed=1, invoiceOnly=1)
    assert result["unreachableSources"] == []

  async def test_refreshes_a_token_visma_refuses(self, underlag: Underlag) -> None:
    await underlag.invoice("15240", await books(underlag, "visma", "old-token", "new-token"), source_id="visma-guid-1")
    underlag.fakes.fetch_visma_invoice_pdf.once = [VismaApiError("unauthorized", 401)]
    assert (await underlag.sweep())["customerInvoicePdfs"] == copies(scanned=1, linked=1)
    assert underlag.resolve.calls[-1][1] == {"rejected_access_token": "old-token"}
    assert underlag.fakes.fetch_visma_invoice_pdf.args[-1][1:] == ("new-token", "visma-guid-1")

  async def test_stops_when_the_refreshed_token_is_refused_too(self, underlag: Underlag) -> None:
    await underlag.invoice("15240", await books(underlag, "visma", "old-token", "refused-token"), source_id="visma-guid-1")
    underlag.fakes.fetch_visma_invoice_pdf.answer = VismaApiError("unauthorized", 401)
    with pytest.raises(ProviderConnectionRefusedError) as raised:
      await underlag.sweep()
    assert (raised.value.provider, raised.value.code) == ("visma", "PROVIDER_AUTH_EXPIRED")
