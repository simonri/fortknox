"""Port of src/lib/documents/__tests__/queued-inbox-item.test.ts (crm#1413: one document, one inbox item). The takeover
runs against the migrated database instead of the TS's queued reads; a failed or throwing statement is injected at
repository.fetch, where the TS queued an `{ error }` or a throwing client."""

import json
from typing import Any
from uuid import UUID

import pytest
from api.documents import repository
from api.documents.queued_inbox_item import DoorInboxItemFields, adopt_queued_inbox_item, has_queued_or_booked_twin
from api.documents.repository import Fetched
from api.tests.documents.conftest import insert_doc, row, seed
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

READING = {"supplier": {"name": "Synthetic Supplier"}, "totals": {"total": 125}}

MCP_FIELDS: DoorInboxItemFields = {
  "status": "received",
  "source": "upload",
  "channel_context": {"intake_source": "mcp"},
  "extracted_data": READING,
  "extraction_skipped": False,
  "matched_supplier_id": None,
  "kind_hint": None,
}


async def _arkiv_item(session: AsyncSession, s: Seeded, document_id: UUID, **columns: Any) -> UUID:
  """The row Arkiv's queueing files for a classified document before the door's reading lands (route-from-arkiv.ts)."""
  values: dict[str, Any] = {
    "company_id": s.company_id,
    "user_id": s.user_id,
    "document_id": document_id,
    "status": "received",
    "source": "upload",
    "channel_context": json.dumps({"intake_source": "partner_api"}),
    "kind_hint": "supplier_invoice",
    **columns,
  }
  binds = ", ".join(f"CAST(:{k} AS jsonb)" if k in ("channel_context", "extracted_data") else f":{k}" for k in values)
  return (await session.execute(text(f"INSERT INTO invoice_inbox_items ({', '.join(values)}) VALUES ({binds}) RETURNING id"), values)).scalar_one()


def _fail_at(monkeypatch: pytest.MonkeyPatch, prefix: str, *, raise_: bool = False) -> list[str]:
  calls: list[str] = []
  real = repository.fetch

  async def spy(session: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> Fetched:
    statement = " ".join(sql.split())
    calls.append(statement)
    if statement.startswith(prefix):
      if raise_:
        raise RuntimeError("network down")
      return Fetched(rows=[], error={"message": "boom"})
    return await real(session, sql, params)

  monkeypatch.setattr(repository, "fetch", spy)
  return calls


class TestAdoptQueuedInboxItem:
  async def test_answers_none_when_no_item_is_on_the_document_the_door_files_its_own(self, session: AsyncSession) -> None:
    s = await seed(session)
    doc = await insert_doc(session, s)
    other_company = await seed(session)
    await _arkiv_item(session, other_company, await insert_doc(session, other_company))
    assert await adopt_queued_inbox_item(session, s.company_id, str(doc), MCP_FIELDS) is None
    assert await row(session, "SELECT count(*) AS n FROM invoice_inbox_items WHERE company_id = :c", c=s.company_id) == {"n": 0}

  async def test_takes_over_the_item_arkiv_queued_with_the_door_reading_and_stamp_guarded_on_the_open_item_predicate(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seed(session)
    doc = await insert_doc(session, s)
    queued = await _arkiv_item(session, s, doc, email_from="arkiv@example.se")
    calls = _fail_at(monkeypatch, "never")
    result = await adopt_queued_inbox_item(session, s.company_id, str(doc), MCP_FIELDS)
    assert result == {
      "id": str(queued),
      "status": "received",
      "extracted_data": READING,
      "matched_supplier_id": None,
      "matched_transaction_id": None,
      "adopted": True,
    }
    stored = await row(
      session,
      """
        SELECT company_id, document_id, source, channel_context, extracted_data, extraction_skipped, kind_hint, email_from,
               matched_transaction_id
        FROM invoice_inbox_items WHERE id = :id
      """,
      id=queued,
    )
    assert stored == {
      "company_id": s.company_id,
      "document_id": doc,
      "source": "upload",
      "channel_context": {"intake_source": "mcp"},
      "extracted_data": READING,
      "extraction_skipped": False,
      # A model's type from Arkiv never outranks the door's reader: the item reads as if the door had filed it.
      "kind_hint": None,
      "email_from": None,
      "matched_transaction_id": None,
    }
    [update] = [c for c in calls if c.startswith("UPDATE")]
    assert "company_id =" not in update.split("WHERE")[0] and "document_id" not in update.split("WHERE")[0]
    assert update.endswith(
      "AND created_supplier_invoice_id IS NULL AND created_journal_entry_id IS NULL AND matched_transaction_id IS NULL"
      + " RETURNING id, status, extracted_data, matched_supplier_id, matched_transaction_id"
    )

  async def test_takes_over_with_the_mail_doors_fields(self, session: AsyncSession) -> None:
    """Not in the TS file: the e-mail door's columns land on the item too (typed columns: a timestamp, a jsonb)."""
    s = await seed(session)
    doc = await insert_doc(session, s)
    queued = await _arkiv_item(session, s, doc)
    fields: DoorInboxItemFields = {
      **MCP_FIELDS,
      "source": "email",
      "email_from": "faktura@example.se",
      "email_subject": "Faktura 12",
      "email_received_at": "2026-10-15T09:30:00Z",
      "raw_email_payload": {"headers": {"x": "1"}},
    }
    result = await adopt_queued_inbox_item(session, s.company_id, str(doc), fields)
    assert result is not None and result["adopted"] is True
    stored = await row(
      session, "SELECT source, email_from, email_subject, email_received_at, raw_email_payload FROM invoice_inbox_items WHERE id = :id", id=queued
    )
    assert stored is not None
    assert (stored["source"], stored["email_from"], stored["email_subject"], stored["raw_email_payload"]) == (
      "email",
      "faktura@example.se",
      "Faktura 12",
      {"headers": {"x": "1"}},
    )
    assert stored["email_received_at"].isoformat() == "2026-10-15T09:30:00+00:00"

  async def test_keeps_an_item_that_was_booked_meanwhile_as_it_stands_and_writes_nothing(self, session: AsyncSession) -> None:
    s = await seed(session)
    doc = await insert_doc(session, s)
    entry = await insert_posted_journal_entry(session, s, voucher_number=1, fiscal_period_id=s.fiscal_period_id)
    booked = {"supplier": {"name": "Booked"}}
    queued = await _arkiv_item(session, s, doc, created_journal_entry_id=entry, extracted_data=json.dumps(booked))
    result = await adopt_queued_inbox_item(session, s.company_id, str(doc), MCP_FIELDS)
    assert result is not None
    assert (result["id"], result["adopted"], result["extracted_data"]) == (str(queued), False, booked)
    assert await row(session, "SELECT channel_context FROM invoice_inbox_items WHERE id = :id", id=queued) == {
      "channel_context": {"intake_source": "partner_api"}
    }

  async def test_keeps_the_door_own_item_from_an_earlier_attempt_so_a_retry_never_overwrites_a_corrected_reading(self, session: AsyncSession) -> None:
    s = await seed(session)
    doc = await insert_doc(session, s)
    corrected = {"supplier": {"name": "Corrected by a person"}}
    queued = await _arkiv_item(session, s, doc, extracted_data=json.dumps(corrected), channel_context=json.dumps({"intake_source": "mcp"}))
    result = await adopt_queued_inbox_item(session, s.company_id, str(doc), MCP_FIELDS, own_stamp="mcp")
    assert result is not None
    assert (result["id"], result["adopted"], result["extracted_data"]) == (str(queued), False, corrected)
    assert await row(session, "SELECT extracted_data FROM invoice_inbox_items WHERE id = :id", id=queued) == {"extracted_data": corrected}

  async def test_answers_the_item_unchanged_when_a_booking_lands_between_the_read_and_the_guarded_write(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seed(session)
    doc = await insert_doc(session, s)
    queued = await _arkiv_item(session, s, doc)
    entry = await insert_posted_journal_entry(session, s, voucher_number=1, fiscal_period_id=s.fiscal_period_id)
    real = repository.fetch

    async def booking_lands(session_: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> Fetched:
      if sql.lstrip().startswith("UPDATE"):
        await session.execute(text("UPDATE invoice_inbox_items SET created_journal_entry_id = :je WHERE id = :id"), {"je": entry, "id": queued})
      return await real(session_, sql, params)

    monkeypatch.setattr(repository, "fetch", booking_lands)
    result = await adopt_queued_inbox_item(session, s.company_id, str(doc), MCP_FIELDS)
    assert result is not None
    assert (result["id"], result["adopted"]) == (str(queued), False)
    assert await row(session, "SELECT extracted_data FROM invoice_inbox_items WHERE id = :id", id=queued) == {"extracted_data": None}

  @pytest.mark.parametrize(("label", "prefix"), [("the lookup fails", "SELECT"), ("the takeover write fails", "UPDATE")])
  async def test_lets_the_door_file_its_own_item_when_a_statement_fails(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, label: str, prefix: str
  ) -> None:
    """A twin is cosmetic, a lost upload is not."""
    s = await seed(session)
    doc = await insert_doc(session, s)
    await _arkiv_item(session, s, doc)
    _fail_at(monkeypatch, prefix)
    assert await adopt_queued_inbox_item(session, s.company_id, str(doc), MCP_FIELDS) is None

  async def test_lets_the_door_file_its_own_item_when_the_client_throws(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed(session)
    doc = await insert_doc(session, s)
    _fail_at(monkeypatch, "SELECT", raise_=True)
    assert await adopt_queued_inbox_item(session, s.company_id, str(doc), MCP_FIELDS) is None


class TestHasQueuedOrBookedTwin:
  """Not covered by the TS file (its callers' tests mock it); the three answers it gives."""

  async def test_a_document_without_a_hash_or_a_twin_has_none(self, session: AsyncSession) -> None:
    s = await seed(session)
    doc = await insert_doc(session, s, sha256_hash="a" * 64)
    assert await has_queued_or_booked_twin(session, s.company_id, {"id": str(doc), "sha256_hash": None}) is False
    assert await has_queued_or_booked_twin(session, s.company_id, {"id": str(doc), "sha256_hash": "a" * 64}) is False

  async def test_a_twin_booked_on_a_verifikat_counts(self, session: AsyncSession) -> None:
    s = await seed(session)
    entry = await insert_posted_journal_entry(session, s, voucher_number=1, fiscal_period_id=s.fiscal_period_id)
    await insert_doc(session, s, sha256_hash="b" * 64, journal_entry_id=entry)
    doc = await insert_doc(session, s, sha256_hash="b" * 64)
    assert await has_queued_or_booked_twin(session, s.company_id, {"id": str(doc), "sha256_hash": "b" * 64}) is True

  async def test_a_twin_with_an_inbox_item_counts_and_one_without_does_not(self, session: AsyncSession) -> None:
    s = await seed(session)
    twin = await insert_doc(session, s, sha256_hash="c" * 64)
    doc = await insert_doc(session, s, sha256_hash="c" * 64)
    assert await has_queued_or_booked_twin(session, s.company_id, {"id": str(doc), "sha256_hash": "c" * 64}) is False
    await _arkiv_item(session, s, twin)
    assert await has_queued_or_booked_twin(session, s.company_id, {"id": str(doc), "sha256_hash": "c" * 64}) is True
