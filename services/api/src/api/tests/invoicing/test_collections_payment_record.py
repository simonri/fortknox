"""Port of src/lib/collections/__tests__/payment-record.test.ts."""

import re
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import document_service
from api.invoices.collections_payment_record import (
  PaymentRecordModel,
  archive_payment_record,
  build_payment_record_model,
  format_stockholm_time,
  payment_record_filename,
  payment_record_rows,
  render_payment_record_pdf,
)
from api.invoices.collections_rows import read_row
from api.models.user import User
from api.money import from_double
from api.tests.bookkeeping.documents_fakes import FakeBucket, bucket_fixture, documents_owner_fixture  # noqa: F401 (fixtures)
from sqlalchemy.ext.asyncio import AsyncSession


def model(**overrides: Any) -> PaymentRecordModel:
  return build_payment_record_model(
    **{
      "provider_name": "Acme Inkasso",
      "company": {"company_name": "Testbolaget AB", "org_number": "556012-5790"},
      "invoice_number": "1042",
      "customer_name": "Kund AB",
      "case_number": "CASE-77",
      "payment": {
        "provider_payment_ref": "pay/1",
        "paid_at": "2026-09-27",
        "total": from_double(1100.004),
        "capital_paid": from_double(1000.004),
        "to_creditor_other": from_double(0),
        "to_agency": from_double(100),
      },
      "currency": "SEK",
      "clearing_account": "1689",
      "booked_at": datetime(2026, 10, 6, 12, tzinfo=UTC),
      "booked_by": "Anna Andersson",
      "automatic": False,
      **overrides,
    }
  )


class TestPaymentRecord:
  def test_shows_invoice_case_amounts_payment_day_the_provider_reference_and_who_booked_it_when(self) -> None:
    record = model()
    assert (record.capital_paid, record.total, record.booked_at) == (1000, 1100, "2026-10-06 14:00")
    # A no-break space sits between thousands.
    assert {label: re.sub(r"\s", " ", value) for label, value in payment_record_rows(record)} == {
      "Faktura": "1042",
      "Kund": "Kund AB",
      "Ärende hos Acme Inkasso": "CASE-77",
      "Kunden betalade till Acme Inkasso": "2026-09-27",
      "Betalningsreferens hos Acme Inkasso": "pay/1",
      "Kunden betalade totalt": "1 100,00 SEK",
      "Varav kapital, minskar kundfordran": "1 000,00 SEK",
      "Varav avgifter och ränta som Acme Inkasso behåller": "100,00 SEK",
      "Bokförs mot konto": "1689 (inkasserat, ännu inte utbetalt)",
      "Bokförd": "2026-10-06 14:00",
      "Bokförd av": "Anna Andersson",
    }

  def test_prints_the_org_number_formatted_however_the_company_stored_it(self) -> None:
    assert model(company={"company_name": "Testbolaget AB", "org_number": "5599123451"}).org_number == "559912-3451"
    assert model().org_number == "556012-5790"
    assert model(company={"company_name": "Testbolaget AB", "org_number": "  "}).org_number is None
    assert model(company=None).org_number is None

  def test_says_when_the_booking_was_automatic_and_uses_the_neutral_word_without_a_provider_name(self) -> None:
    rows = dict(payment_record_rows(model(provider_name=None, automatic=True, case_number=None)))
    assert rows["Bokförd av"] == "Automatisk bokföring för Anna Andersson"
    assert rows["Ärende hos inkassobolaget"] == "Uppgift saknas"

  def test_names_the_voucher_a_rebook_replaces_and_nothing_for_a_first_booking(self) -> None:
    assert model().replaces is None
    assert "Ersätter verifikation" not in dict(payment_record_rows(model()))
    assert dict(payment_record_rows(model(replaces="C12, stornerad genom C13")))["Ersätter verifikation"] == "C12, stornerad genom C13"

  def test_formats_swedish_time_in_winter_too(self) -> None:
    assert format_stockholm_time(datetime(2026, 12, 1, 8, 5, tzinfo=UTC)) == "2026-12-01 09:05"

  def test_names_the_file_without_characters_a_path_cannot_carry(self) -> None:
    assert payment_record_filename(model()) == "Inbetalning_inkasso_1042_2026-09-27_pay1.pdf"

  @pytest.mark.asyncio
  async def test_renders_a_pdf(self) -> None:
    assert (await render_payment_record_pdf(model())).startswith(b"%PDF-")

  @pytest.mark.asyncio
  @pytest.mark.usefixtures("documents_owner")
  async def test_archives_the_record_as_a_system_document_without_extraction_not_yet_on_a_voucher(
    self, session: AsyncSession, user: User, company: UUID, bucket: FakeBucket, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    metadata: list[Any] = []
    upload = document_service.upload_document

    async def recorded(*args: Any, **kwargs: Any) -> Any:
      metadata.append(args[4])
      return await upload(*args, **kwargs)

    monkeypatch.setattr(document_service, "upload_document", recorded)
    document_id = await archive_payment_record(session, company_id=str(company), user_id=str(user.id), model=model())
    assert metadata == [{"upload_source": "system", "extractionOwner": "none"}]
    row = await read_row(session, "SELECT * FROM document_attachments WHERE id = CAST(:i AS uuid)", i=document_id)
    assert row is not None
    assert (row["company_id"], row["user_id"], row["upload_source"], row["journal_entry_id"]) == (str(company), str(user.id), "system", None)
    assert (row["file_name"], row["mime_type"]) == ("Inbetalning_inkasso_1042_2026-09-27_pay1.pdf", "application/pdf")
    assert bucket.objects[row["storage_path"]].data.startswith(b"%PDF-")
