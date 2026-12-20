"""Port of src/lib/documents/reading/__tests__/load.test.ts. The rows go into the migrated database instead of the TS's
queued replies; the statements are watched at repository.fetch, where a failed read is injected."""

import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.documents import repository
from api.documents.reading.load import load_document_reading
from api.documents.reading.resolve import ReadingItemRow
from api.documents.repository import Fetched
from api.tests.documents.conftest import insert_doc, seed
from api.tests.documents.reading_fixtures import PEPPOL_READER, SELLER_ORG, fake_seller_country, peppol_invoice_json, receipt_extraction
from api.tests.fixtures.pg import Seeded
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _seller_country(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_seller_country(monkeypatch)


class Statements:
  def __init__(self) -> None:
    self.calls: list[tuple[str, dict[str, Any]]] = []
    self.fail_prefix: str | None = None

  def on(self, table: str) -> list[tuple[str, dict[str, Any]]]:
    return [(sql, params) for sql, params in self.calls if f"FROM {table} " in sql or sql.endswith(f"FROM {table}")]


@pytest.fixture
def statements(monkeypatch: pytest.MonkeyPatch) -> Statements:
  watched = Statements()
  real = repository.fetch

  async def spy(session: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> Fetched:
    statement = " ".join(sql.split())
    watched.calls.append((statement, dict(params or {})))
    if watched.fail_prefix and statement.startswith(watched.fail_prefix):
      return Fetched(rows=[], error={"message": "boom"})
    return await real(session, sql, params)

  monkeypatch.setattr(repository, "fetch", spy)
  return watched


def item_row(document_id: UUID | None, **overrides: Any) -> ReadingItemRow:
  return {
    "id": str(uuid4()),
    "document_id": str(document_id) if document_id else None,
    "source": "upload",
    "extracted_data": receipt_extraction(),
    "extraction_skipped": False,
    "kind_hint": None,
    "channel_context": None,
    "email_from": None,
    "email_received_at": None,
    "matched_supplier_id": None,
    **overrides,  # type: ignore[typeddict-item]
  }


async def insert_item(session: AsyncSession, s: Seeded, document_id: UUID, *, created_at: str, **columns: Any) -> UUID:
  values: dict[str, Any] = {"company_id": s.company_id, "user_id": s.user_id, "document_id": document_id, "status": "received", "source": "upload", **columns}
  for key in ("extracted_data", "channel_context"):
    if key in values:
      values[key] = json.dumps(values[key])
  binds = ", ".join(f"CAST(:{k} AS jsonb)" if k in ("extracted_data", "channel_context") else f":{k}" for k in values)
  return (
    await session.execute(
      text(f"INSERT INTO invoice_inbox_items ({', '.join(values)}, created_at) VALUES ({binds}, CAST(CAST(:created_at AS text) AS timestamptz)) RETURNING id"),
      {**values, "created_at": created_at},
    )
  ).scalar_one()


async def insert_arkiv_record(session: AsyncSession, s: Seeded, document_id: UUID, schema_type: str, payload: dict[str, Any]) -> None:
  await session.execute(
    text("INSERT INTO extraction_schemas (schema_type, version, json_schema, field_kinds) VALUES (:t, 1, '{}', '{}') ON CONFLICT DO NOTHING"),
    {"t": schema_type},
  )
  agent = (
    await session.execute(text("INSERT INTO agents (kind, name, version) VALUES ('software', :n, '1') RETURNING id"), {"n": f"arkiv.extract.{uuid4()}"})
  ).scalar_one()
  activity = (
    await session.execute(
      text("""
        INSERT INTO activities (company_id, document_id, agent_id, kind, started_at, ended_at, outcome)
        VALUES (:c, :d, :a, 'extract', now(), now(), 'settled') RETURNING id
      """),
      {"c": s.company_id, "d": document_id, "a": agent},
    )
  ).scalar_one()
  await session.execute(
    text("""
      INSERT INTO document_extractions (company_id, document_id, activity_id, schema_type, schema_version, pass, payload)
      VALUES (:c, :d, :a, :t, 1, 'consensus', CAST(:p AS jsonb))
    """),
    {"c": s.company_id, "d": document_id, "a": activity, "t": schema_type, "p": json.dumps(payload)},
  )


async def insert_peppol(session: AsyncSession, s: Seeded, *, provider_document_id: str, inbox_item_id: UUID | None = None, ubl: dict[str, Any]) -> None:
  await session.execute(
    text("""
      INSERT INTO peppol_inbound_documents (company_id, provider, provider_document_id, document_type, status, inbox_item_id, ubl_json)
      VALUES (:c, 'qvalia', :pd, 'Invoice', 'routed', :i, CAST(:u AS jsonb))
    """),
    {"c": s.company_id, "pd": provider_document_id, "i": inbox_item_id, "u": json.dumps(ubl)},
  )


def scoped(statements: Statements, table: str, company_id: UUID) -> bool:
  return any("company_id = :c" in sql and params.get("c") == company_id for sql, params in statements.on(table))


class TestLoadDocumentReading:
  async def test_reads_the_document_with_every_column_and_the_arkiv_record_both_scoped_to_the_company(
    self, session: AsyncSession, statements: Statements
  ) -> None:
    s = await seed(session)
    doc = await insert_doc(session, s, mime_type="image/png", extracted_data=receipt_extraction(), extraction_model="claude-sonnet-4-6")
    await insert_arkiv_record(session, s, doc, "receipt", {"merchant_name": {"normalized": "Kafé Exempel", "page": 1, "quote": "Kafé Exempel"}})
    reading = await load_document_reading(session, s.company_id, {"item": item_row(doc)}, PEPPOL_READER)

    assert statements.on("document_attachments")[0][0].startswith("SELECT *,")
    assert scoped(statements, "document_attachments", s.company_id)
    arkiv_sql, arkiv_params = statements.on("document_extractions")[0]
    assert "company_id = :c" in arkiv_sql and "document_id = CAST(:d AS uuid)" in arkiv_sql and "is_current = true" in arkiv_sql
    assert arkiv_params == {"c": s.company_id, "d": str(doc)}
    # No Peppol item, no matched supplier: neither is read.
    assert statements.on("peppol_inbound_documents") == []
    assert statements.on("suppliers") == []
    seller = reading["fields"]["seller_name"]
    assert (seller["source"], seller["evidence"], seller.get("page")) == ("vision", "stark", 1)

  async def test_finds_a_peppol_items_ubl_by_the_providers_document_id_and_reads_it_as_exakt(self, session: AsyncSession, statements: Statements) -> None:
    s = await seed(session)
    doc = await insert_doc(session, s, mime_type="application/pdf", upload_source="e_invoice")
    supplier = uuid4()
    await session.execute(
      text(
        "INSERT INTO suppliers (id, user_id, company_id, name, org_number, supplier_type) VALUES (:id, :u, :c, 'Exempel Leverantör AB', :o, 'swedish_business')"
      ),
      {"id": supplier, "u": s.user_id, "c": s.company_id, "o": SELLER_ORG},
    )
    await insert_peppol(session, s, provider_document_id="pd-1", ubl=peppol_invoice_json())
    item = item_row(
      doc,
      source="peppol",
      extracted_data=None,
      channel_context={"channel": "peppol", "peppol_provider": "qvalia", "peppol_document_id": "pd-1", "peppol_sender_endpoint": f"0007:{SELLER_ORG}"},
      matched_supplier_id=str(supplier),
    )
    reading = await load_document_reading(session, s.company_id, {"item": item}, PEPPOL_READER)

    peppol_sql, peppol_params = statements.on("peppol_inbound_documents")[0]
    assert "company_id = :c AND provider = :p AND provider_document_id = :pd" in peppol_sql
    assert peppol_params == {"c": s.company_id, "p": "qvalia", "pd": "pd-1"}
    supplier_sql, supplier_params = statements.on("suppliers")[0]
    assert "id = CAST(:s AS uuid) AND company_id = :c" in supplier_sql
    assert supplier_params == {"c": s.company_id, "s": str(supplier)}
    assert reading["fields"]["invoice_number"] == {"value": "INV-1001", "source": "xml", "evidence": "exakt"}
    assert reading["notes"] == []

  async def test_falls_back_to_the_back_link_when_the_item_names_no_provider_document(self, session: AsyncSession, statements: Statements) -> None:
    s = await seed(session)
    doc = await insert_doc(session, s)
    item_id = await insert_item(session, s, doc, created_at="2026-10-01T08:00:00Z", source="peppol")
    await insert_peppol(session, s, provider_document_id="pd-9", inbox_item_id=item_id, ubl=peppol_invoice_json())
    reading = await load_document_reading(session, s.company_id, {"item": item_row(doc, id=str(item_id), source="peppol", extracted_data=None)}, PEPPOL_READER)

    peppol_sql, peppol_params = statements.on("peppol_inbound_documents")[0]
    assert "company_id = :c AND inbox_item_id = CAST(:i AS uuid)" in peppol_sql
    assert peppol_params == {"c": s.company_id, "i": str(item_id)}
    assert reading["fields"]["invoice_number"]["source"] == "xml"

  async def test_resolves_a_document_to_its_newest_inbox_item(self, session: AsyncSession, statements: Statements) -> None:
    s = await seed(session)
    doc = await insert_doc(session, s, mime_type="image/jpeg", upload_source="email")
    await insert_item(session, s, doc, created_at="2026-10-01T08:00:00Z", extracted_data=receipt_extraction())
    newest = await insert_item(
      session, s, doc, created_at="2026-10-02T08:00:00Z", source="email", email_from="kvitto@example.test", extracted_data=receipt_extraction()
    )
    reading = await load_document_reading(session, s.company_id, {"documentId": str(doc)}, PEPPOL_READER)

    item_sql, item_params = statements.on("invoice_inbox_items")[0]
    assert "company_id = :c AND document_id = CAST(:d AS uuid)" in item_sql
    assert "ORDER BY created_at DESC LIMIT 1" in item_sql
    assert item_params == {"c": s.company_id, "d": str(doc)}
    assert reading["inbox_item_id"] == str(newest)
    assert reading["door"]["intake_source"] == "intake_email"
    assert reading["door"]["sender"] == "kvitto@example.test"

  async def test_reads_nothing_past_the_item_when_it_carries_no_document(self, session: AsyncSession, statements: Statements) -> None:
    s = await seed(session)
    reading = await load_document_reading(session, s.company_id, {"item": item_row(None)}, PEPPOL_READER)
    assert statements.calls == []
    assert reading["document_id"] is None

  async def test_serialises_a_callers_timestamp_as_postgrest_did(self, session: AsyncSession, statements: Statements) -> None:
    # Not in the TS file: an item row read by the caller carries datetimes, which PostgREST's to_json served without
    # trailing fractional zeros.
    s = await seed(session)
    doc = await insert_doc(session, s)
    for received, expected in (
      (datetime(2026, 10, 1, 10, 14, 0, 120000, tzinfo=UTC), "2026-10-01T10:14:00.12+00:00"),
      (datetime(2026, 10, 1, 10, 14, tzinfo=UTC), "2026-10-01T10:14:00+00:00"),
    ):
      item = item_row(doc, email_received_at=received)  # type: ignore[arg-type]
      reading = await load_document_reading(session, s.company_id, {"item": item}, PEPPOL_READER)
      assert reading["door"]["received_at"] == expected

  async def test_keeps_the_kept_model_reading_current_by_its_extracted_at_text(self, session: AsyncSession, statements: Statements) -> None:
    # Not in the TS file: the kept copy carries extracted_at as PostgREST served it, and the load must read the column
    # as the same text, or every correction is measured against nothing.
    s = await seed(session)
    model = receipt_extraction()
    corrected = {**model, "supplier": {**model["supplier"], "name": "Kafé Exempel Södermalm"}}
    doc = await insert_doc(session, s, extracted_data=corrected, extraction_model="claude-sonnet-4-6", extracted_at="2026-10-02T10:00:00.123Z")
    read_at = (await session.execute(text("SELECT to_json(extracted_at) #>> '{}' FROM document_attachments WHERE id = :d"), {"d": doc})).scalar_one()
    kept = {"extracted_data": model, "extraction_model": "claude-sonnet-4-6", "extracted_at": read_at}
    await session.execute(text("UPDATE document_attachments SET model_reading = CAST(:m AS jsonb) WHERE id = :d"), {"m": json.dumps(kept), "d": doc})
    reading = await load_document_reading(session, s.company_id, {"documentId": str(doc)}, PEPPOL_READER)
    assert reading["notes"] == []
    assert reading["fields"]["seller_name"] == {"value": "Kafé Exempel Södermalm", "source": "person", "evidence": "ditt_val"}
    assert reading["fields"]["invoice_number"]["source"] == "vision"

  async def test_throws_on_a_failed_read_instead_of_answering_a_partial_reading(self, session: AsyncSession, statements: Statements) -> None:
    s = await seed(session)
    doc = await insert_doc(session, s)
    statements.fail_prefix = "SELECT *, to_json(extracted_at)"
    with pytest.raises(RuntimeError, match="^document reading: document read failed: boom$"):
      await load_document_reading(session, s.company_id, {"item": item_row(doc)}, PEPPOL_READER)
