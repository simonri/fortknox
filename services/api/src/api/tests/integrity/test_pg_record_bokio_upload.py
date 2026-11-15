"""Port of tests/pg/record-bokio-upload.pg.test.ts. record_bokio_upload runs once per Bokio receipt in the provider
underlag import (arcim-migration/lib/import-documents.ts), as the signed-in user. A failure there counts the receipt as
failed even though its file is already archived, so the function is exercised against real Postgres (crm#190).

The RPC (platform, python_service) is api.common.bokio_uploads.record_bokio_upload; its RAISEs are BokioUploadError
with the same messages. Accounted's withUserContext is as_user.
"""

import json
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
from api.common.bokio_uploads import BokioUploadError, record_bokio_upload
from api.tests.fixtures.pg import as_user, insert_posted_journal_entry, insert_user, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PROVIDER_COMPANY_ID = "bokio-company-1"


@dataclass(frozen=True, slots=True)
class BokioSeed:
  user_id: UUID
  company_id: UUID
  consent_id: UUID
  journal_entry_id: UUID


async def seed_bokio_company(session: AsyncSession) -> BokioSeed:
  seeded = await seed_company(session)
  consent_id = uuid4()
  await session.execute(
    text("INSERT INTO provider_consents (id, company_id, name, status, provider) VALUES (:id, :c, :name, 1, 'bokio')"),
    {"id": consent_id, "c": seeded.company_id, "name": f"pg-real-{consent_id}"},
  )
  await session.execute(
    text("""
      INSERT INTO provider_consent_tokens (consent_id, provider, access_token, provider_company_id)
      VALUES (:id, 'bokio', 'token', :provider_company_id)
    """),
    {"id": consent_id, "provider_company_id": PROVIDER_COMPANY_ID},
  )
  journal_entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=0)
  return BokioSeed(seeded.user_id, seeded.company_id, consent_id, journal_entry_id)


async def insert_document(session: AsyncSession, seed: BokioSeed, journal_entry_id: UUID | None) -> UUID:
  document_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO document_attachments (id, user_id, company_id, storage_path, file_name, sha256_hash, journal_entry_id, upload_source)
      VALUES (:id, :u, :c, :path, 'Kvitto.pdf', :sha, :je, 'api')
    """),
    {
      "id": document_id,
      "u": seed.user_id,
      "c": seed.company_id,
      "path": f"documents/{seed.company_id}/{document_id}.pdf",
      "sha": str(uuid4()),
      "je": journal_entry_id,
    },
  )
  return document_id


async def record(session: AsyncSession, seed: BokioSeed, upload_id: str, document_id: UUID) -> None:
  await record_bokio_upload(session, seed.company_id, seed.consent_id, upload_id, document_id)


async def upload_mappings(session: AsyncSession, company_id: UUID) -> list[dict[str, str]]:
  rows = await session.execute(
    text("""
      SELECT source_id, target_id, account_key FROM migration_source_records
       WHERE company_id = :c AND provider = 'bokio' AND resource = 'uploads'
    """),
    {"c": company_id},
  )
  return [{"source_id": row.source_id, "target_id": str(row.target_id), "account_key": row.account_key} for row in rows]


class TestRecordBokioUpload:
  async def test_maps_a_bokio_upload_to_the_linked_document_it_was_archived_as_as_the_signed_in_user(self, session: AsyncSession) -> None:
    seed = await seed_bokio_company(session)
    document_id = await insert_document(session, seed, seed.journal_entry_id)

    async with as_user(session, seed.user_id):
      await record(session, seed, "up-1", document_id)
      assert await upload_mappings(session, seed.company_id) == [{"source_id": "up-1", "target_id": str(document_id), "account_key": PROVIDER_COMPANY_ID}]

  async def test_is_idempotent_for_the_same_upload_and_document(self, session: AsyncSession) -> None:
    # A re-run skip records it again.
    seed = await seed_bokio_company(session)
    document_id = await insert_document(session, seed, seed.journal_entry_id)

    async with as_user(session, seed.user_id):
      await record(session, seed, "up-1", document_id)
      await record(session, seed, "up-1", document_id)
      assert len(await upload_mappings(session, seed.company_id)) == 1

  async def test_refuses_a_second_document_for_an_upload_that_is_already_mapped(self, session: AsyncSession) -> None:
    seed = await seed_bokio_company(session)
    first = await insert_document(session, seed, seed.journal_entry_id)
    second = await insert_document(session, seed, seed.journal_entry_id)

    async with as_user(session, seed.user_id):
      await record(session, seed, "up-1", first)
      with pytest.raises(BokioUploadError, match="BOKIO_UPLOAD_IDENTITY_CONFLICT"):
        await record(session, seed, "up-1", second)

  async def test_refuses_a_document_that_is_not_linked_to_a_verifikat(self, session: AsyncSession) -> None:
    seed = await seed_bokio_company(session)
    unlinked = await insert_document(session, seed, None)

    async with as_user(session, seed.user_id):
      with pytest.raises(BokioUploadError, match="BOKIO_UPLOAD_INVALID"):
        await record(session, seed, "up-1", unlinked)

  async def test_refuses_a_caller_who_is_not_a_member_of_the_company(self, session: AsyncSession) -> None:
    seed = await seed_bokio_company(session)
    document_id = await insert_document(session, seed, seed.journal_entry_id)
    outsider = await insert_user(session)

    async with as_user(session, outsider):
      with pytest.raises(BokioUploadError, match="FORBIDDEN") as raised:
        await record(session, seed, "up-1", document_id)
    assert raised.value.sqlstate == "42501"

  async def test_completes_a_migrated_supplier_invoice_once_every_upload_it_references_maps_to_one_document(self, session: AsyncSession) -> None:
    seed = await seed_bokio_company(session)
    document_id = await insert_document(session, seed, seed.journal_entry_id)

    supplier_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country, default_payment_terms, default_currency)
        VALUES (:id, :u, :c, 'Leverantör AB', 'swedish_business', 'SE', 30, 'SEK')
      """),
      {"id": supplier_id, "u": seed.user_id, "c": seed.company_id},
    )
    invoice_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO supplier_invoices
          (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number,
           invoice_date, due_date, received_date, status, currency,
           subtotal, vat_amount, total, paid_amount, remaining_amount,
           vat_treatment, reverse_charge, is_credit_note)
        VALUES (:id, :u, :c, :s, 1, 'F-1', '2026-04-01', '2026-05-01', '2026-04-01', 'approved', 'SEK',
                800, 200, 1000, 0, 1000, 'standard_25', false, false)
      """),
      {"id": invoice_id, "u": seed.user_id, "c": seed.company_id, "s": supplier_id},
    )
    # The Bokio migration recorded which uploads back this invoice.
    await session.execute(
      text("""
        INSERT INTO migration_source_records (company_id, user_id, provider, account_key, resource, source_id, target_id, source_metadata)
        VALUES (:c, :u, 'bokio', :k, 'supplierInvoices', 'bokio-invoice-1', :target, CAST(:meta AS jsonb))
      """),
      {"c": seed.company_id, "u": seed.user_id, "k": PROVIDER_COMPANY_ID, "target": invoice_id, "meta": json.dumps({"upload_ids": ["up-1", "up-2"]})},
    )

    async def document_of() -> UUID | None:
      return (await session.execute(text("SELECT document_id FROM supplier_invoices WHERE id = :id"), {"id": invoice_id})).scalar_one()

    async with as_user(session, seed.user_id):
      # One of two references resolved: a partial import waits.
      await record(session, seed, "up-1", document_id)
      assert await document_of() is None

      # Both resolve to the same retained file: the invoice gets it.
      await record(session, seed, "up-2", document_id)
      assert await document_of() == document_id

      rows = await session.execute(
        text("""
          SELECT event_type FROM processing_history
           WHERE company_id = :c AND aggregate_type = 'SupplierInvoice' AND aggregate_id = :id
        """),
        {"c": seed.company_id, "id": invoice_id},
      )
      assert list(rows.scalars()) == ["SupplierInvoiceCompleted"]


class TestRecordBokioUploadTimeouts:
  """Accounted's function-level `SET statement_timeout = '8s' SET lock_timeout = '1s'` (not a case of the original file):
  the body runs under them and the caller's own values come back on exit, success or failure."""

  @staticmethod
  async def settings(session: AsyncSession) -> tuple[str, str]:
    row = (await session.execute(text("SELECT current_setting('statement_timeout') AS st, current_setting('lock_timeout') AS lt"))).one()
    return row.st, row.lt

  async def test_runs_the_body_under_the_function_timeouts(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    import api.common.bokio_uploads as module

    seen: list[tuple[str, str]] = []

    async def capture(inner: AsyncSession, *_: object) -> None:
      seen.append(await self.settings(inner))

    monkeypatch.setattr(module, "_record", capture)
    await session.execute(text("SET LOCAL lock_timeout = '7s'"))
    await record_bokio_upload(session, uuid4(), uuid4(), "up-1", uuid4())
    assert seen == [("8s", "1s")]
    assert (await self.settings(session))[1] == "7s"

  async def test_restores_the_callers_timeouts_after_a_refusal(self, session: AsyncSession) -> None:
    seed = await seed_bokio_company(session)
    unlinked = await insert_document(session, seed, None)
    await session.execute(text("SET LOCAL lock_timeout = '7s'"))
    before = await self.settings(session)

    async with as_user(session, seed.user_id):
      with pytest.raises(BokioUploadError, match="BOKIO_UPLOAD_INVALID"):
        await record(session, seed, "up-1", unlinked)
    assert await self.settings(session) == before
