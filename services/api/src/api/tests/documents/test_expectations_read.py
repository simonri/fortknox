"""Port of src/lib/inkorg/__tests__/expectations-read.test.ts (6) against real Postgres: the reads behind the Inkorg's
expectations. The TS mocked the client and asserted the filters it sent; here each filter is a row it must leave out."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.documents import expectations_read, repository
from api.documents.expectations_read import read_document_evidence, read_expectation_history
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.tests.documents.conftest import insert_doc, seed
from api.tests.fixtures.pg import Seeded

pytestmark = pytest.mark.asyncio

TODAY = "2026-10-16"


async def tx(session: AsyncSession, s: Seeded, *, amount: int = -500, day: str = "2026-10-04", **flags: Any) -> UUID:
  tx_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO transactions (id, user_id, company_id, date, description, amount, currency, category, is_ignored, is_business)
      VALUES (:id, :u, :c, CAST(CAST(:d AS text) AS date), 'Elbolaget', :a, 'SEK', 'uncategorized', :ignored, :business)
    """),
    {
      "id": tx_id,
      "u": s.user_id,
      "c": s.company_id,
      "d": day,
      "a": amount,
      "ignored": flags.get("is_ignored", False),
      "business": flags.get("is_business"),
    },
  )
  return tx_id


async def supplier(session: AsyncSession, s: Seeded, name: str) -> UUID:
  return (
    await session.execute(
      text("INSERT INTO suppliers (company_id, user_id, name) VALUES (:c, :u, :n) RETURNING id"), {"c": s.company_id, "u": s.user_id, "n": name}
    )
  ).scalar_one()


async def invoice(session: AsyncSession, s: Seeded, supplier_id: UUID, n: int, *, day: str = "2026-10-01", **over: Any) -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO supplier_invoices (company_id, user_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
          is_credit_note, status)
        VALUES (:c, :u, :s, :n, :num, CAST(CAST(:d AS text) AS date), CAST(CAST(:d AS text) AS date), :credit, :status)
        RETURNING id
      """),
      {
        "c": s.company_id,
        "u": s.user_id,
        "s": supplier_id,
        "n": n,
        "num": f"F-{n}",
        "d": day,
        "credit": over.get("is_credit_note", False),
        "status": over.get("status", "registered"),
      },
    )
  ).scalar_one()


async def payment(session: AsyncSession, s: Seeded, invoice_id: UUID, transaction_id: UUID | None, day: str = "2026-10-04") -> None:
  await session.execute(
    text("""
      INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency, transaction_id)
      VALUES (:u, :c, :si, CAST(CAST(:d AS text) AS date), 500, 'SEK', :t)
    """),
    {"u": s.user_id, "c": s.company_id, "si": invoice_id, "d": day, "t": transaction_id},
  )


class TestReadExpectationHistory:
  async def test_reads_the_outflows_and_supplier_invoices_of_the_lookback_for_the_company_with_the_names_of_their_suppliers(
    self, session: AsyncSession, seeded: Seeded
  ) -> None:
    other = await seed(session, name="Annat AB", org_number=None)
    paid = await tx(session, seeded)
    await tx(session, seeded, amount=900)  # money in
    await tx(session, seeded, is_ignored=True)
    await tx(session, seeded, is_business=False)  # called private
    business_unknown = await tx(session, seeded, is_business=None)  # only an explicit false is private
    await tx(session, seeded, day="2024-09-15")  # before the lookback (25 months back is 2024-09-16)
    await tx(session, other)
    elbolaget = await supplier(session, seeded, "Elbolaget Norr AB")
    await supplier(session, seeded, "Någon annan AB")
    si_1 = await invoice(session, seeded, elbolaget, 1)
    await invoice(session, seeded, elbolaget, 2)
    await invoice(session, seeded, elbolaget, 3, is_credit_note=True, status="credited")
    await invoice(session, seeded, elbolaget, 4, status="reversed")
    await invoice(session, seeded, elbolaget, 5, day="2024-09-15")
    await payment(session, seeded, si_1, paid)
    await payment(session, seeded, si_1, None)

    history = await read_expectation_history(session, seeded.company_id, TODAY)

    assert {t["id"] for t in history["transactions"]} == {str(paid), str(business_unknown)}
    assert len(history["supplierInvoices"]) == 2
    assert history["payments"] == [{"supplier_invoice_id": str(si_1), "transaction_id": str(paid)}]
    # Only the suppliers the invoices name.
    assert history["suppliers"] == [{"id": str(elbolaget), "name": "Elbolaget Norr AB"}]
    first = next(t for t in history["transactions"] if t["id"] == str(paid))
    assert first["date"] == "2026-10-04"
    assert history["supplierInvoices"][0]["invoice_date"] == "2026-10-01"

  async def test_reads_no_suppliers_when_there_are_no_invoices(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    reads: list[str] = []
    real = repository.fetch

    async def spy(session: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> repository.Fetched:
      reads.append(sql)
      return await real(session, sql, params)

    monkeypatch.setattr(repository, "fetch", spy)
    history = await read_expectation_history(session, seeded.company_id, TODAY)
    assert history == {"transactions": [], "supplierInvoices": [], "suppliers": [], "payments": []}
    assert not any("FROM suppliers" in sql for sql in reads)


class TestReadDocumentEvidence:
  async def test_reads_the_documents_and_their_inbox_items_in_chunks_of_a_hundred_ids(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    other = await seed(session, name="Annat AB", org_number=None)
    ids = [str(await insert_doc(session, seeded, upload_source="email", file_name="kvitto.pdf")) for _ in range(150)]
    foreign = str(await insert_doc(session, other, file_name="annat.pdf"))
    await session.execute(
      text("INSERT INTO invoice_inbox_items (company_id, user_id, document_id, status, source) VALUES (:c, :u, :d, 'received', 'email')"),
      {"c": seeded.company_id, "u": seeded.user_id, "d": ids[3]},
    )
    chunk_sizes: list[int] = []
    real = repository.fetch

    async def spy(session: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> repository.Fetched:
      if "FROM document_attachments" in sql and params:
        chunk_sizes.append(len(params["ids"]))
      return await real(session, sql, params)

    monkeypatch.setattr(repository, "fetch", spy)
    found = await read_document_evidence(session, seeded.company_id, [*ids, foreign])

    assert len(found["documents"]) == 150
    assert found["documents"][0].keys() == {"id", "upload_source", "file_name", "created_at"}
    assert found["documents"][0]["file_name"] == "kvitto.pdf"
    assert [i["document_id"] for i in found["items"]] == [ids[3]]
    assert found["items"][0]["source"] == "email"
    assert chunk_sizes == [100, 51]
    assert expectations_read.ID_CHUNK == 100
