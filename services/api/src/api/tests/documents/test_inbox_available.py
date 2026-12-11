"""Port of src/lib/documents/__tests__/inbox-available.test.ts (6 cases). The reads run against real rows (the TS
queued PostgREST answers and asserted the filters); the failing read is a failed repository.fetch."""

import json
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import pytest
from api.documents import repository
from api.documents.inbox_available import read_available_inbox_docs
from api.tests.documents.conftest import insert_doc, seed
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry, insert_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

READING = {"supplier": {"name": "Biltema"}, "totals": {"total": 249}, "invoice": {"currency": "SEK", "invoiceDate": "2026-11-19"}}


async def item(session: AsyncSession, seeded: Seeded, document_id: UUID | None, **columns: Any) -> UUID:
  row = {"c": seeded.company_id, "u": seeded.user_id, "d": document_id, "x": json.dumps(READING), **columns}
  extra = "".join(f", {k}" for k in columns)
  extra_values = "".join(f", :{k}" for k in columns)
  sql = (
    f"INSERT INTO invoice_inbox_items (company_id, user_id, document_id, status, source, extracted_data{extra}) "
    + f"VALUES (:c, :u, :d, 'received', 'email', CAST(:x AS jsonb){extra_values}) RETURNING id"
  )
  return (await session.execute(text(sql), row)).scalar_one()


class TestReadAvailableInboxDocs:
  async def test_reads_the_one_inbox_item_asked_for_within_the_company(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded, file_name="kvitto.jpg", mime_type="image/jpeg", file_size_bytes=2048)
    asked = await item(session, seeded, doc)
    await item(session, seeded, await insert_doc(session, seeded))
    other = await seed(session, name="Annat AB")
    foreign = await item(session, other, await insert_doc(session, other))
    read = await read_available_inbox_docs(session, seeded.company_id, str(asked))
    assert read.error is None
    assert read.data is not None and len(read.data) == 1
    found = read.data[0]
    assert (found["inbox_item_id"], found["document_id"], found["file_name"], found["supplier_name"], found["amount"]) == (
      asked,
      doc,
      "kvitto.jpg",
      "Biltema",
      249,
    )
    assert (await read_available_inbox_docs(session, seeded.company_id, str(foreign))).data == []

  async def test_reads_the_newest_available_items_without_an_id(self, session: AsyncSession, seeded: Seeded) -> None:
    first = await item(session, seeded, await insert_doc(session, seeded), created_at=datetime(2026, 11, 19, 8, tzinfo=UTC))
    second = await item(session, seeded, await insert_doc(session, seeded), created_at=datetime(2026, 11, 20, 8, tzinfo=UTC))
    read = await read_available_inbox_docs(session, seeded.company_id)
    assert [d["inbox_item_id"] for d in read.data or []] == [second, first]

  async def test_reads_only_open_items_no_supplier_invoice_no_verifikat_no_bank_row_not_in_arkiv(self, session: AsyncSession, seeded: Seeded) -> None:
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    tx = await insert_transaction(session, seeded.company_id, seeded.user_id)
    await item(session, seeded, await insert_doc(session, seeded), created_journal_entry_id=entry)
    await item(session, seeded, await insert_doc(session, seeded), matched_transaction_id=tx)
    await item(session, seeded, await insert_doc(session, seeded), routed_to_arkiv_at=datetime(2026, 11, 20, 8, tzinfo=UTC))
    supplier = (
      await session.execute(
        text("INSERT INTO suppliers (company_id, user_id, name) VALUES (:c, :u, 'Lev') RETURNING id"), {"c": seeded.company_id, "u": seeded.user_id}
      )
    ).scalar_one()
    invoice = (
      await session.execute(
        text("""
          INSERT INTO supplier_invoices (company_id, user_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date)
          VALUES (:c, :u, :s, 1, 'F-1', :d, :d) RETURNING id
        """),
        {"c": seeded.company_id, "u": seeded.user_id, "s": supplier, "d": date(2026, 11, 1)},
      )
    ).scalar_one()
    await item(session, seeded, await insert_doc(session, seeded), created_supplier_invoice_id=invoice)
    assert (await read_available_inbox_docs(session, seeded.company_id)).data == []

  async def test_leaves_out_a_document_pinned_to_a_bank_row(self, session: AsyncSession, seeded: Seeded) -> None:
    pinned, free = await insert_doc(session, seeded), await insert_doc(session, seeded, file_name="annat.pdf")
    await item(session, seeded, pinned)
    await item(session, seeded, free)
    tx = await insert_transaction(session, seeded.company_id, seeded.user_id)
    await session.execute(text("UPDATE transactions SET document_id = :d WHERE id = :t"), {"d": pinned, "t": tx})
    # Another company's bank row on the same document id never pins it here.
    other = await seed(session, name="Annat AB")
    other_tx = await insert_transaction(session, other.company_id, other.user_id)
    await session.execute(text("UPDATE transactions SET document_id = :d WHERE id = :t"), {"d": free, "t": other_tx})
    read = await read_available_inbox_docs(session, seeded.company_id)
    assert [d["document_id"] for d in read.data or []] == [free]

  async def test_finds_nothing_when_the_item_is_taken_or_its_document_is_on_a_verifikat(self, session: AsyncSession, seeded: Seeded) -> None:
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    asked = await item(session, seeded, await insert_doc(session, seeded, journal_entry_id=entry))
    assert (await read_available_inbox_docs(session, seeded.company_id, str(asked))).data == []

  async def test_names_the_read_that_failed(self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing(*_: Any) -> repository.Fetched:
      return repository.Fetched(rows=[], error={"code": "XX000", "message": "boom"})

    monkeypatch.setattr(repository, "fetch", failing)
    read = await read_available_inbox_docs(session, seeded.company_id)
    assert (read.data, read.stage) == (None, "items")
