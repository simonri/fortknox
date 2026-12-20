"""Port of src/lib/documents/inbox-extraction/__tests__/carry-to-queue.test.ts (8 cases): PH 101, a receipt from
Dokument queued before its reading landed. The TS queued PostgREST answers and asserted the filters; here the items
are real rows, and each guard is shown by a row it leaves alone."""

import json
from typing import Any
from uuid import UUID

import pytest
from api.documents import repository
from api.documents.inbox_extraction import carry_reading_to_queued_items
from api.tests.banking.match_fakes import insert_supplier_invoice
from api.tests.documents.conftest import insert_doc, row, rows
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry, insert_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

READING = {"supplier": {"name": "Elgiganten"}, "totals": {"total": 120}}


async def item(session: AsyncSession, seeded: Seeded, document_id: UUID, **columns: Any) -> UUID:
  values = {"status": "received", **columns}
  if isinstance(values.get("extracted_data"), dict):
    values["extracted_data"] = json.dumps(values["extracted_data"])
  names = "".join(f", {k}" for k in values)
  params = "".join(f", CAST(:{k} AS jsonb)" if k == "extracted_data" else f", :{k}" for k in values)
  sql = f"INSERT INTO invoice_inbox_items (company_id, user_id, document_id, source{names}) VALUES (:c, :u, :d, 'email'{params}) RETURNING id"
  return (await session.execute(text(sql), {"c": seeded.company_id, "u": seeded.user_id, "d": document_id, **values})).scalar_one()


async def supplier(session: AsyncSession, seeded: Seeded, name: str) -> UUID:
  sql = "INSERT INTO suppliers (company_id, user_id, name) VALUES (:c, :u, :n) RETURNING id"
  return (await session.execute(text(sql), {"c": seeded.company_id, "u": seeded.user_id, "n": name})).scalar_one()


async def item_row(session: AsyncSession, item_id: UUID) -> dict[str, Any]:
  found = await row(session, "SELECT extracted_data, extraction_skipped, matched_supplier_id FROM invoice_inbox_items WHERE id = :i", i=item_id)
  assert found is not None
  return found


async def carry(session: AsyncSession, seeded: Seeded, document_id: UUID, supplier_for: Any = None) -> list[str]:
  return await carry_reading_to_queued_items(session, seeded.company_id, str(document_id), READING, supplier_for)


class TestCarryReadingToQueuedItems:
  async def test_fills_the_queued_item_with_the_reading_and_marks_it_read(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded, doc_type="receipt")
    queued = await item(session, seeded, doc, extraction_skipped=True)
    assert await carry(session, seeded, doc) == [str(queued)]
    assert await item_row(session, queued) == {"extracted_data": READING, "extraction_skipped": False, "matched_supplier_id": None}

  async def test_looks_only_for_an_untouched_item_received_unread_not_booked_registered_or_linked(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded)
    other_doc = await insert_doc(session, seeded)
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    tx = await insert_transaction(session, seeded.company_id, seeded.user_id)
    invoice = await insert_supplier_invoice(session, seeded.company_id, seeded.user_id)
    await item(session, seeded, other_doc)
    await item(session, seeded, doc, status="processing")
    await item(session, seeded, doc, extracted_data={"supplier": {"name": "Manuell"}})
    await item(session, seeded, doc, created_supplier_invoice_id=invoice)
    await item(session, seeded, doc, created_journal_entry_id=entry)
    await item(session, seeded, doc, matched_transaction_id=tx)
    before = await rows(session, "SELECT id, extracted_data FROM invoice_inbox_items WHERE company_id = :c ORDER BY id", c=seeded.company_id)
    assert await carry(session, seeded, doc) == []
    assert await rows(session, "SELECT id, extracted_data FROM invoice_inbox_items WHERE company_id = :c ORDER BY id", c=seeded.company_id) == before

  async def test_writes_under_the_same_guards_so_an_item_a_person_or_a_retry_filled_meanwhile_keeps_what_it_has(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    doc = await insert_doc(session, seeded, doc_type="receipt")
    queued = await item(session, seeded, doc)
    real_fetch = repository.fetch
    person = {"supplier": {"name": "Ifylld av person"}}

    async def fetch_with_a_person_in_between(s: AsyncSession, sql: str, params: Any = None) -> repository.Fetched:
      if sql.lstrip().startswith("UPDATE invoice_inbox_items SET extracted_data"):
        await s.execute(text("UPDATE invoice_inbox_items SET extracted_data = CAST(:x AS jsonb) WHERE id = :i"), {"x": json.dumps(person), "i": queued})
      return await real_fetch(s, sql, params)

    monkeypatch.setattr(repository, "fetch", fetch_with_a_person_in_between)
    assert await carry(session, seeded, doc) == []
    assert (await item_row(session, queued))["extracted_data"] == person

  async def test_keeps_a_credit_note_arkiv_typed_as_one_as_the_queue_does_when_it_copies_a_reading(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded, doc_type="credit_note")
    queued = await item(session, seeded, doc)
    await carry(session, seeded, doc)
    assert (await item_row(session, queued))["extracted_data"] == {**READING, "documentKind": "credit_note"}

  async def test_looks_the_supplier_up_only_when_there_was_an_item_to_fill(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded)
    calls: list[int] = []

    async def supplier_for() -> str | None:
      calls.append(1)
      return "sup-1"

    assert await carry(session, seeded, doc, supplier_for) == []
    assert calls == []

  async def test_writes_the_matched_supplier_on_filled_items_that_have_none_never_over_a_picked_one(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded, doc_type="receipt")
    matched = await supplier(session, seeded, "Elgiganten")
    picked = await supplier(session, seeded, "Vald")
    first = await item(session, seeded, doc)
    second = await item(session, seeded, doc, matched_supplier_id=picked)

    async def supplier_for() -> str | None:
      return str(matched)

    assert sorted(await carry(session, seeded, doc, supplier_for)) == sorted([str(first), str(second)])
    assert (await item_row(session, first))["matched_supplier_id"] == matched
    assert (await item_row(session, second))["matched_supplier_id"] == picked

  async def test_writes_no_supplier_when_none_matched(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = await insert_doc(session, seeded, doc_type="receipt")
    queued = await item(session, seeded, doc)

    async def supplier_for() -> str | None:
      return None

    assert await carry(session, seeded, doc, supplier_for) == [str(queued)]
    assert (await item_row(session, queued))["matched_supplier_id"] is None

  async def test_throws_on_a_failed_read_or_write_so_the_caller_can_log_it(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    doc = await insert_doc(session, seeded, doc_type="receipt")
    await item(session, seeded, doc)
    real_fetch = repository.fetch

    async def select_fails(s: AsyncSession, sql: str, params: Any = None) -> repository.Fetched:
      if "SELECT id FROM invoice_inbox_items" in sql:
        return repository.Fetched(rows=[], error={"message": "boom"})
      return await real_fetch(s, sql, params)

    monkeypatch.setattr(repository, "fetch", select_fails)
    with pytest.raises(RuntimeError, match="queued item select failed: boom"):
      await carry(session, seeded, doc)

    async def fill_fails(s: AsyncSession, sql: str, params: Any = None) -> repository.Fetched:
      if sql.lstrip().startswith("UPDATE invoice_inbox_items SET extracted_data"):
        return repository.Fetched(rows=[], error={"message": "bang"})
      return await real_fetch(s, sql, params)

    monkeypatch.setattr(repository, "fetch", fill_fails)
    with pytest.raises(RuntimeError, match="queued item fill failed: bang"):
      await carry(session, seeded, doc)
