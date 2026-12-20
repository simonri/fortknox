"""Port of src/lib/documents/__tests__/unlinked-documents.test.ts (7 cases). The TS queued doubles per query; here
the candidates and the claims are real rows (each of the ten referencing tables claims a document in turn)."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from api.documents import repository
from api.documents import unlinked_documents as module
from api.documents.unlinked_documents import UNDERLAG_MIME_TYPES, UNLINKED_DOCUMENT_SCAN_CAP, fetch_unlinked_documents
from api.tests.documents.conftest import insert_doc
from api.tests.fixtures.pg import Seeded, insert_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 8, 1, tzinfo=UTC)


async def doc(session: AsyncSession, seeded: Seeded, name: str, age_minutes: int = 0, **columns: Any) -> str:
  """doc(id): an unlinked PDF, newer the smaller its age."""
  created = (NOW - timedelta(minutes=age_minutes)).isoformat()
  return str(await insert_doc(session, seeded, file_name=f"{name}.pdf", upload_source="api", created_at=created, **columns))


async def claim(session: AsyncSession, seeded: Seeded, table: str, document_id: str) -> None:
  """A row of `table` that references the document. Only the claiming column matters here, so the claims that need a
  parent this test does not build (an invoice, a supplier) go in with foreign keys and triggers off."""
  params = {"c": seeded.company_id, "u": seeded.user_id, "d": document_id, "p": seeded.fiscal_period_id}
  if table == "transactions":
    tx = await insert_transaction(session, seeded.company_id, seeded.user_id)
    await session.execute(text("UPDATE transactions SET document_id = :d WHERE id = :t"), {"d": document_id, "t": tx})
    return
  inserts = {
    "receipts": "INSERT INTO receipts (company_id, user_id, image_url, document_id) VALUES (:c, :u, 'kvitto.jpg', :d)",
    "invoice_inbox_items": "INSERT INTO invoice_inbox_items (company_id, user_id, document_id, status, source) VALUES (:c, :u, :d, 'received', 'upload')",
    "supplier_invoices": """
      INSERT INTO supplier_invoices (company_id, user_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, document_id)
      VALUES (:c, :u, gen_random_uuid(), 1, 'F-1', DATE '2026-06-01', DATE '2026-06-30', :d)
    """,
    "invoice_deliveries": """
      INSERT INTO invoice_deliveries
        (company_id, invoice_id, channel, status, to_addresses, subject, body_text, body_html, attachment_filename,
         attachment_content_type, attachment_sha256, document_attachment_id, retention_expires_at)
      VALUES (:c, gen_random_uuid(), 'email', 'pending', ARRAY['kund@example.se'], 'Faktura', 'Hej', '<p>Hej</p>', 'faktura.pdf',
              'application/pdf', repeat('a', 64), :d, DATE '2033-12-31')
    """,
    "invoice_attachments": "INSERT INTO invoice_attachments (company_id, invoice_id, document_id) VALUES (:c, gen_random_uuid(), :d)",
    "invoice_underlag": "INSERT INTO invoice_underlag (company_id, invoice_id, document_id) VALUES (:c, gen_random_uuid(), :d)",
    "peppol_inbound_documents": """
      INSERT INTO peppol_inbound_documents (company_id, provider, provider_document_id, document_type, xml_document_id)
      VALUES (:c, 'test', 'peppol-1', 'Invoice', :d)
    """,
    "arsredovisning_submissions": """
      INSERT INTO arsredovisning_submissions (company_id, fiscal_period_id, taxonomy_version, entry_point, dokument_id)
      VALUES (:c, :p, '2024-09-12', 'risbs', :d)
    """,
    "rot_rut_payout_requests": """
      INSERT INTO rot_rut_payout_requests (company_id, user_id, deduction_type, name, requested_total, file_name, file_document_id)
      VALUES (:c, :u, 'rot', 'Begäran 1', 0, 'begaran.xml', :d)
    """,
  }
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  try:
    await session.execute(text(inserts[table]), params)
  finally:
    await session.execute(text("SET LOCAL session_replication_role = origin"))


class TestUnderlagMimeTypes:
  async def test_excludes_application_json_which_on_this_surface_is_only_the_psd2_archive(self) -> None:
    assert "application/json" not in UNDERLAG_MIME_TYPES

  async def test_is_an_allow_list_so_a_future_machine_payload_format_stays_out_by_default(self) -> None:
    for mime in UNDERLAG_MIME_TYPES:
      assert mime == "application/pdf" or mime.startswith("image/")


class TestFetchUnlinkedDocuments:
  async def test_costs_exactly_one_query_when_the_company_has_no_candidates(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls: list[str] = []
    fetch = repository.fetch

    async def counting(session: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> repository.Fetched:
      calls.append(sql)
      return await fetch(session, sql, params)

    monkeypatch.setattr(repository, "fetch", counting)
    # A JSON payload is no candidate.
    await insert_doc(session, seeded, file_name="psd2-response_1_p1.json", mime_type="application/json")
    result = await fetch_unlinked_documents(session, seeded.company_id)
    assert (result.documents, result.count, result.capped) == ([], 0, False)
    assert len(calls) == 1

  async def test_returns_candidates_that_no_table_references(self, session: AsyncSession, seeded: Seeded) -> None:
    d1 = await doc(session, seeded, "d-1", 0)
    d2 = await doc(session, seeded, "d-2", 1)
    result = await fetch_unlinked_documents(session, seeded.company_id)
    assert result.count == 2
    assert [d["id"] for d in result.documents] == [d1, d2]
    assert result.capped is False
    assert result.documents[0] == {
      "id": d1,
      "file_name": "d-1.pdf",
      "mime_type": "application/pdf",
      "file_size_bytes": 1024,
      "upload_source": "api",
      "created_at": "2026-08-01T00:00:00+00:00",
    }

  async def test_drops_a_candidate_claimed_by_any_one_of_the_ten_referencing_tables(self, session: AsyncSession, seeded: Seeded) -> None:
    # One table at a time: a document claimed only by the Nth table must still be excluded.
    claimed = await doc(session, seeded, "d-claimed", 0)
    free = await doc(session, seeded, "d-free", 1)
    assert len(module.REFERENCING_COLUMNS) == 10
    for table, _column in module.REFERENCING_COLUMNS:
      savepoint = await session.begin_nested()
      await claim(session, seeded, table, claimed)
      result = await fetch_unlinked_documents(session, seeded.company_id)
      assert [d["id"] for d in result.documents] == [free], table
      await savepoint.rollback()

  async def test_reports_capped_when_the_candidate_scan_hits_the_limit(self, session: AsyncSession, seeded: Seeded) -> None:
    for i in range(3):
      await doc(session, seeded, f"d-{i}", i)
    result = await fetch_unlinked_documents(session, seeded.company_id, limit=3)
    # count is a floor, not a total, and the caller says so in its prose.
    assert result.capped is True
    assert result.count == 3

  async def test_keeps_the_scan_cap_small_enough_that_the_ten_in_lookups_stay_valid_urls(self) -> None:
    assert UNLINKED_DOCUMENT_SCAN_CAP * 38 < 16_000


class TestPortExtras:
  """Python-only: the candidate filter, and a failing lookup that claims nothing without aborting the transaction."""

  async def test_keeps_linked_superseded_and_other_companies_documents_out(self, session: AsyncSession, seeded: Seeded) -> None:
    from api.tests.documents.conftest import seed
    from api.tests.fixtures.pg import insert_posted_journal_entry

    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    await doc(session, seeded, "linked", journal_entry_id=entry)
    await doc(session, seeded, "old-version", is_current_version=False)
    await doc(session, await seed(session, name="Annat AB"), "foreign")
    free = await doc(session, seeded, "free")
    assert [d["id"] for d in (await fetch_unlinked_documents(session, seeded.company_id)).documents] == [free]

  async def test_a_failing_lookup_claims_nothing_and_the_rest_still_run(self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    claimed = await doc(session, seeded, "d-claimed", 0)
    free = await doc(session, seeded, "d-free", 1)
    await claim(session, seeded, "receipts", claimed)
    monkeypatch.setattr(module, "REFERENCING_COLUMNS", (("no_such_table", "document_id"), *module.REFERENCING_COLUMNS))
    result = await fetch_unlinked_documents(session, seeded.company_id)
    assert [d["id"] for d in result.documents] == [free]
    assert UUID(free)
