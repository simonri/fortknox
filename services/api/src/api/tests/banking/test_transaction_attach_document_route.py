"""Port of src/app/api/transactions/[id]/attach-document/__tests__/route.test.ts (37): POST and DELETE
/transactions/{id}/attach-document, plus the attach rules the dashboard route shares with v1 and MCP
(api.transactions.document_attach): the document added beside the row's pin, the dry run and the fit check. The v1 door's
own suite (document-pin.test.ts) is public_api.api.09's.

The TS queued Supabase answers and counted `from('document_attachments')` calls. Here the route runs against the
database: the transaction, document, verifikat and inbox item are rows the case inserts, "no propagation write" is
the document row unchanged (its updated_at), a refused statement is a temporary trigger (`refuse`), and log lines
are captured with structlog.
"""

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.common.logger import create_logger
from api.common.structured_errors import StructuredErrorEntry, get_error_entry
from api.documents.bank_match import fit
from api.invoices.service import OperationOutcome
from api.models.user import User
from api.tests.banking.conftest import fetch_row, insert_document, insert_inbox_item, insert_transaction, refuse, replica, set_role
from api.tests.ledger.conftest import anonymous, insert_entry, insert_period
from api.transactions import document_attach
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio


def attach(client: httpx.AsyncClient, tx_id: Any, body: Any) -> Any:
  return client.post(f"/transactions/{tx_id}/attach-document", json=body)


def detach(client: httpx.AsyncClient, tx_id: Any) -> Any:
  return client.delete(f"/transactions/{tx_id}/attach-document")


async def posted_entry(session: AsyncSession, company: UUID, user: User, period: UUID | None = None) -> UUID:
  period = period or await insert_period(session, company, user.id)
  entry, _ = await insert_entry(session, company, user.id, period, [("1930", 0, 100), ("5410", 100, 0)])
  return entry


async def tx_row(session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
  async with replica(session):
    return await insert_transaction(session, company, user.id, **columns)


def registered(code: str) -> StructuredErrorEntry:
  entry = get_error_entry(code)
  assert entry is not None
  return entry


async def lock_period(session: AsyncSession, period: UUID) -> None:
  await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p"), {"p": period})


@asynccontextmanager
async def log_writes(session: AsyncSession, *tables: str) -> AsyncIterator[Callable[[], Awaitable[list[str]]]]:
  """The tables written inside the block, one entry per written row, in order."""
  await session.execute(text("CREATE TEMP TABLE writes (n serial, tbl text)"))
  await session.execute(
    text("""
      CREATE OR REPLACE FUNCTION pg_temp.log_write() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN INSERT INTO writes (tbl) VALUES (TG_TABLE_NAME); RETURN NEW; END $$
    """)
  )
  for table in tables:
    await session.execute(text(f"CREATE TRIGGER log_write AFTER UPDATE ON {table} FOR EACH ROW EXECUTE FUNCTION pg_temp.log_write()"))

  async def read() -> list[str]:
    return list((await session.execute(text("SELECT tbl FROM writes ORDER BY n"))).scalars())

  try:
    yield read
  finally:
    for table in tables:
      await session.execute(text(f"DROP TRIGGER log_write ON {table}"))
    await session.execute(text("DROP TABLE writes"))


async def pinned(session: AsyncSession, tx: UUID) -> UUID | None:
  return (await fetch_row(session, "transactions", tx))["document_id"]


async def matched(session: AsyncSession, item: UUID) -> UUID | None:
  return (await fetch_row(session, "invoice_inbox_items", item))["matched_transaction_id"]


class TestAttach:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "POST", "/transactions/tx-1/attach-document", json={"document_id": "doc-1"})
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}

  async def test_returns_403_when_the_caller_is_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await set_role(session, company, user.id, "viewer")
    res = await attach(client, "tx-1", {"document_id": "11111111-1111-4111-8111-111111111111"})
    assert res.status_code == 403

  async def test_returns_400_when_document_id_missing(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await attach(client, "tx-1", {})).status_code == 400

  async def test_returns_404_when_transaction_not_in_company(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await attach(client, uuid4(), {"document_id": "11111111-1111-4111-8111-111111111111"})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_TX_NOT_FOUND"

  async def test_returns_404_when_document_not_in_company(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    tx = await tx_row(session, company, user)
    res = await attach(client, tx, {"document_id": "11111111-1111-4111-8111-111111111111"})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "DOC_NOT_FOUND"

  async def test_attaches_when_both_rows_exist(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    tx = await tx_row(session, company, user)
    doc = await insert_document(session, company, user.id)
    before = await fetch_row(session, "document_attachments", doc)
    res = await attach(client, tx, {"document_id": str(doc)})
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["transaction_id"], data["document_id"], data["journal_entry_id"]) == (str(tx), str(doc), None)
    assert (await fetch_row(session, "transactions", tx))["document_id"] == doc
    # Unbooked tx: the document is only read, never written.
    assert await fetch_row(session, "document_attachments", doc) == before

  async def test_propagates_the_link_onto_the_verifikation_when_the_transaction_is_booked(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    je = await posted_entry(session, company, user)
    tx = await tx_row(session, company, user, journal_entry_id=je)
    doc = await insert_document(session, company, user.id)
    res = await attach(client, tx, {"document_id": str(doc)})
    assert res.status_code == 200
    assert res.json()["data"]["journal_entry_id"] == str(je)
    assert (await fetch_row(session, "document_attachments", doc))["journal_entry_id"] == je

  async def test_skips_propagation_when_the_doc_already_points_at_the_same_verifikation(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    je = await posted_entry(session, company, user)
    tx = await tx_row(session, company, user, journal_entry_id=je)
    doc = await insert_document(session, company, user.id, journal_entry_id=je)
    before = await fetch_row(session, "document_attachments", doc)
    res = await attach(client, tx, {"document_id": str(doc)})
    assert res.status_code == 200
    assert await fetch_row(session, "document_attachments", doc) == before

  async def test_returns_409_when_the_document_already_belongs_to_a_different_verifikation(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    period = await insert_period(session, company, user.id)
    je = await posted_entry(session, company, user, period)
    other = await posted_entry(session, company, user, period)
    tx = await tx_row(session, company, user, journal_entry_id=je)
    doc = await insert_document(session, company, user.id, journal_entry_id=other)
    res = await attach(client, tx, {"document_id": str(doc)})
    assert res.status_code == 409
    assert "annan verifikation" in res.json()["error"]["message"]

  async def test_completes_the_matched_inbox_item_when_the_tx_is_anchored_via_a_bulk_book_samlingsverifikat(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    je = await posted_entry(session, company, user)
    tx = await tx_row(session, company, user)
    doc = await insert_document(session, company, user.id)
    await session.execute(
      text("INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount) VALUES (:u, :c, :t, :je, -100)"),
      {"u": user.id, "c": company, "t": tx, "je": je},
    )
    item = await insert_inbox_item(session, company, user.id, document_id=doc)
    res = await attach(client, tx, {"document_id": str(doc)})
    assert res.status_code == 200
    # The response reports the samlingsverifikat the attach completed against.
    assert res.json()["data"]["journal_entry_id"] == str(je)
    assert (await fetch_row(session, "document_attachments", doc))["journal_entry_id"] == je
    stamped = await fetch_row(session, "invoice_inbox_items", item)
    assert (stamped["matched_transaction_id"], stamped["created_journal_entry_id"]) == (tx, je)

  async def test_returns_409_when_the_verifikation_period_is_locked_during_propagation(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    period = await insert_period(session, company, user.id)
    je = await posted_entry(session, company, user, period)
    tx = await tx_row(session, company, user, journal_entry_id=je)
    doc = await insert_document(session, company, user.id)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p"), {"p": period})
    res = await attach(client, tx, {"document_id": str(doc)})
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "DOC_ATTACH_PERIOD_LOCKED"
    # The pin is saved; the rest is the one answer for a locked year, with the way forward.
    assert "Bilagan kopplades till transaktionen men inte till verifikationen." in error["message"]
    assert registered("DOC_UPLOAD_PERIOD_LOCKED").message_sv in error["message"]

  async def test_returns_500_with_the_idempotent_retry_message_when_propagation_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    je = await posted_entry(session, company, user)
    tx = await tx_row(session, company, user, journal_entry_id=je)
    doc = await insert_document(session, company, user.id)
    async with refuse(session, "document_attachments", "UPDATE"):
      res = await attach(client, tx, {"document_id": str(doc)})
    assert res.status_code == 500
    assert "idempotent" in res.json()["error"]["message"]

  async def test_returns_404_when_the_update_matches_no_row_concurrent_delete(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    tx = await tx_row(session, company, user)
    doc = await insert_document(session, company, user.id)
    real = document_attach._one

    # The transaction is deleted after the document read, before the pin UPDATE.
    async def then_deleted(ctx: Any, sql: str, params: dict[str, Any]) -> Any:
      found = await real(ctx, sql, params)
      if "FROM document_attachments" in sql:
        await session.execute(text("DELETE FROM transactions WHERE id = :id"), {"id": tx})
      return found

    monkeypatch.setattr(document_attach, "_one", then_deleted)
    res = await attach(client, tx, {"document_id": str(doc)})
    assert res.status_code == 404

  async def test_updates_invoice_inbox_items_matched_transaction_id_after_successful_attach(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    tx = await tx_row(session, company, user)
    doc = await insert_document(session, company, user.id)
    item = await insert_inbox_item(session, company, user.id, document_id=doc)
    await attach(client, tx, {"document_id": str(doc)})
    assert (await fetch_row(session, "invoice_inbox_items", item))["matched_transaction_id"] == tx

  async def test_tolerates_a_failing_inbox_link_update(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    tx = await tx_row(session, company, user)
    doc = await insert_document(session, company, user.id)
    await insert_inbox_item(session, company, user.id, document_id=doc)
    with capture_logs() as logs:
      async with refuse(session, "invoice_inbox_items", "UPDATE", "rls denied"):
        res = await attach(client, tx, {"document_id": str(doc)})
    # A side-effect failure must not roll back the (compliant) document attach.
    assert res.status_code == 200
    assert res.json()["data"]["transaction_id"] == str(tx)
    assert any("inbox back-link failed" in entry["event"] for entry in logs)


class TestADocumentAnotherRowHolds:
  """crm#1950: a document attached to another transaction kept its old row. The old row's pin and the inbox item matched
  to it both carry the document onto that row's verifikat when it is booked, so a document a person had moved away became
  underlag of the purchase it never belonged to."""

  async def test_moves_it_here_the_other_unbooked_row_lets_go_of_its_pin_and_its_inbox_item_first(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    doc = await insert_document(session, company, user.id)
    old = await tx_row(session, company, user, document_id=doc)
    tx = await tx_row(session, company, user)
    item = await insert_inbox_item(session, company, user.id, document_id=doc, matched_transaction_id=old)
    async with log_writes(session, "transactions", "invoice_inbox_items") as writes:
      res = await attach(client, tx, {"document_id": str(doc)})
      order = await writes()
    assert res.status_code == 200
    assert res.json()["data"]["moved_from_transaction_ids"] == [str(old)]
    # The old row's pin, its inbox item, then the pin here and the item matched here.
    assert order == ["transactions", "invoice_inbox_items", "transactions", "invoice_inbox_items"]
    assert await pinned(session, old) is None
    assert await pinned(session, tx) == doc
    assert await matched(session, item) == tx

  async def test_never_releases_an_item_a_supplier_invoice_has_taken(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    doc = await insert_document(session, company, user.id)
    old = await tx_row(session, company, user, document_id=doc)
    tx = await tx_row(session, company, user)
    async with replica(session):
      item = await insert_inbox_item(session, company, user.id, document_id=doc, matched_transaction_id=old, created_supplier_invoice_id=uuid4())
    res = await attach(client, tx, {"document_id": str(doc)})
    assert res.json()["data"]["moved_from_transaction_ids"] == [str(old)]
    assert await matched(session, item) == old

  async def test_releases_a_row_only_the_inbox_item_points_at_no_pin_to_clear_there(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    doc = await insert_document(session, company, user.id)
    old = await tx_row(session, company, user)
    tx = await tx_row(session, company, user)
    item = await insert_inbox_item(session, company, user.id, document_id=doc, matched_transaction_id=old)
    async with log_writes(session, "transactions") as writes:
      res = await attach(client, tx, {"document_id": str(doc)})
      assert await writes() == ["transactions"]
    assert res.status_code == 200
    assert res.json()["data"]["moved_from_transaction_ids"] == [str(old)]
    assert await matched(session, item) == tx

  async def test_re_attaching_the_document_to_the_row_that_already_pins_it_still_takes_it_off_the_other_row(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # The repair for rows left double-linked before the fix: attach again.
    doc = await insert_document(session, company, user.id)
    old = await tx_row(session, company, user, document_id=doc)
    tx = await tx_row(session, company, user, document_id=doc)
    item = await insert_inbox_item(session, company, user.id, document_id=doc, matched_transaction_id=old)
    res = await attach(client, tx, {"document_id": str(doc)})
    assert res.status_code == 200
    assert res.json()["data"]["moved_from_transaction_ids"] == [str(old)]
    assert (await pinned(session, old), await pinned(session, tx), await matched(session, item)) == (None, doc, tx)

  async def test_answers_an_empty_moved_from_transaction_ids_when_nobody_else_holds_the_document(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    doc = await insert_document(session, company, user.id)
    tx = await tx_row(session, company, user)
    async with log_writes(session, "transactions") as writes:
      res = await attach(client, tx, {"document_id": str(doc)})
      assert await writes() == ["transactions"]
    assert res.status_code == 200
    assert res.json()["data"]["moved_from_transaction_ids"] == []

  async def test_refuses_409_when_the_row_that_holds_it_is_booked(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    # The document's link to that verifikat never landed.
    je = await posted_entry(session, company, user)
    doc = await insert_document(session, company, user.id)
    old = await tx_row(session, company, user, document_id=doc, journal_entry_id=je)
    tx = await tx_row(session, company, user)
    res = await attach(client, tx, {"document_id": str(doc)})
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "DOC_ATTACH_OTHER_VERIFIKAT"
    assert error["details"] == {
      "document_id": str(doc),
      "journal_entry_id": str(je),
      "held_by_transaction_id": str(old),
      "transaction_journal_entry_id": None,
    }
    assert (await pinned(session, old), await pinned(session, tx)) == (doc, None)
    assert (await fetch_row(session, "document_attachments", doc))["journal_entry_id"] is None

  async def test_refuses_the_whole_move_when_one_of_several_rows_that_hold_it_is_booked(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    je = await posted_entry(session, company, user)
    doc = await insert_document(session, company, user.id)
    unbooked = await tx_row(session, company, user, document_id=doc)
    booked = await tx_row(session, company, user, journal_entry_id=je)
    tx = await tx_row(session, company, user)
    await insert_inbox_item(session, company, user.id, document_id=doc, matched_transaction_id=booked)
    res = await attach(client, tx, {"document_id": str(doc)})
    assert res.status_code == 409
    details = res.json()["error"]["details"]
    assert (details["held_by_transaction_id"], details["journal_entry_id"]) == (str(booked), str(je))
    assert (await pinned(session, unbooked), await pinned(session, tx)) == (doc, None)

  async def test_does_not_ask_who_else_holds_a_document_that_is_already_this_rows_verifikats_underlag(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    je = await posted_entry(session, company, user)
    doc = await insert_document(session, company, user.id, journal_entry_id=je)
    other = await tx_row(session, company, user, document_id=doc)
    tx = await tx_row(session, company, user, journal_entry_id=je)
    res = await attach(client, tx, {"document_id": str(doc)})
    assert res.status_code == 200
    assert res.json()["data"]["moved_from_transaction_ids"] == []
    # The transactions trigger keeps every pin on a verifikat's underlag: nothing is released.
    assert (await pinned(session, other), await pinned(session, tx)) == (doc, doc)

  async def test_moves_it_onto_a_booked_row_the_other_row_lets_go_before_the_document_is_linked(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    je = await posted_entry(session, company, user)
    doc = await insert_document(session, company, user.id)
    old = await tx_row(session, company, user, document_id=doc)
    tx = await tx_row(session, company, user, journal_entry_id=je)
    async with log_writes(session, "transactions", "document_attachments") as writes:
      res = await attach(client, tx, {"document_id": str(doc)})
      # Once the document is a verifikat's underlag the trigger keeps every pin on it: the unpin comes first.
      assert await writes() == ["transactions", "transactions", "document_attachments"]
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["journal_entry_id"], data["moved_from_transaction_ids"]) == (str(je), [str(old)])
    assert (await pinned(session, old), await pinned(session, tx)) == (None, doc)
    linked = await fetch_row(session, "document_attachments", doc)
    assert (linked["journal_entry_id"], linked["link_basis"], linked["link_evidence"]) == (je, "user_confirmed", {"rule_id": "bank_row_document_pin"})

  async def test_refuses_before_the_document_leaves_its_row_when_the_verifikat_it_would_join_is_in_a_locked_period(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    period = await insert_period(session, company, user.id)
    je = await posted_entry(session, company, user, period)
    doc = await insert_document(session, company, user.id)
    old = await tx_row(session, company, user, document_id=doc)
    tx = await tx_row(session, company, user, journal_entry_id=je)
    await lock_period(session, period)
    res = await attach(client, tx, {"document_id": str(doc)})
    # The published code, with the one answer for a locked year in both languages, and attach-document's own next step:
    # the document is already stored, so not the upload doors' advice to send it again (#248).
    answer = registered("DOC_UPLOAD_PERIOD_LOCKED")
    error = res.json()["error"]
    assert res.status_code == 400
    assert (error["code"], error["message"], error["message_en"]) == ("PERIOD_LOCKED", answer.message_sv, answer.message_en)
    assert error["remediation"] == registered("DOC_ATTACH_PERIOD_LOCKED").remediation
    assert error["remediation"] != answer.remediation
    assert (await pinned(session, old), await pinned(session, tx)) == (doc, None)
    assert (await fetch_row(session, "document_attachments", doc))["journal_entry_id"] is None

  @pytest.mark.parametrize("table", ["FROM transactions WHERE company_id = :c AND document_id", "FROM bank_row_anchors"])
  async def test_fails_closed_when_it_cannot_read_who_holds_the_document_or_whether_that_row_is_booked(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, table: str
  ) -> None:
    doc = await insert_document(session, company, user.id)
    old = await tx_row(session, company, user, document_id=doc)
    tx = await tx_row(session, company, user)
    item = await insert_inbox_item(session, company, user.id, document_id=doc, matched_transaction_id=old)
    real = document_attach._many

    async def unreadable(ctx: Any, sql: str, params: dict[str, Any]) -> Any:
      return await real(ctx, "SELECT * FROM unreadable_view" if table in sql else sql, params)

    monkeypatch.setattr(document_attach, "_many", unreadable)
    res = await attach(client, tx, {"document_id": str(doc)})
    assert res.status_code == 500
    assert (await pinned(session, old), await pinned(session, tx), await matched(session, item)) == (doc, None, old)

  async def test_409_and_nothing_pinned_when_a_booking_made_the_document_a_verifikats_underlag_at_the_same_moment(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    je = await posted_entry(session, company, user)
    doc = await insert_document(session, company, user.id)
    old = await tx_row(session, company, user, document_id=doc)
    tx = await tx_row(session, company, user)
    item = await insert_inbox_item(session, company, user.id, document_id=doc, matched_transaction_id=old)
    real = document_attach._many

    # The old row is booked after its anchors were read, before the unpin.
    async def then_booked(ctx: Any, sql: str, params: dict[str, Any]) -> Any:
      rows = await real(ctx, sql, params)
      if "FROM bank_row_anchors" in sql:
        await session.execute(text("UPDATE document_attachments SET journal_entry_id = :je WHERE id = :d"), {"je": je, "d": doc})
      return rows

    monkeypatch.setattr(document_attach, "_many", then_booked)
    res = await attach(client, tx, {"document_id": str(doc)})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "DOC_DETACH_CONCURRENT"
    assert "samtidigt" in res.json()["error"]["message"]
    assert (await pinned(session, old), await pinned(session, tx), await matched(session, item)) == (doc, None, old)

  async def test_500_and_nothing_pinned_here_when_the_inbox_item_cannot_be_released_from_the_other_row(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # A back-link left on the old row is the defect itself: the attach must not report success over it. A retry finds the
    # row through the item.
    doc = await insert_document(session, company, user.id)
    old = await tx_row(session, company, user, document_id=doc)
    tx = await tx_row(session, company, user)
    item = await insert_inbox_item(session, company, user.id, document_id=doc, matched_transaction_id=old)
    with capture_logs() as logs:
      async with refuse(session, "invoice_inbox_items", "UPDATE", "rls denied: row values here", "42501"):
        res = await attach(client, tx, {"document_id": str(doc)})
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "DOC_DETACH_INBOX_UNLINK_FAILED"
    assert (await pinned(session, old), await pinned(session, tx), await matched(session, item)) == (None, None, old)
    logged = " ".join(str(entry) for entry in logs if "releasing the inbox item" in entry["event"])
    assert "42501" in logged
    assert "row values here" not in logged


class TestAttachBesideThePin:
  """A row booked with one receipt takes a second document as one more underlag of its verifikat; the pin stays."""

  async def booked_row(self, session: AsyncSession, company: UUID, user: User, *, through_voucher_link: bool = False) -> tuple[UUID, UUID, UUID, UUID]:
    period = await insert_period(session, company, user.id)
    je = await posted_entry(session, company, user, period)
    pin = await insert_document(session, company, user.id, journal_entry_id=je)
    tx = await tx_row(session, company, user, document_id=pin, journal_entry_id=None if through_voucher_link else je)
    if through_voucher_link:
      await session.execute(
        text("INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount) VALUES (:u, :c, :t, :je, -100)"),
        {"u": user.id, "c": company, "t": tx, "je": je},
      )
    return period, je, pin, tx

  @pytest.mark.parametrize("through_voucher_link", [False, True])
  async def test_adds_the_document_to_the_rows_verifikat_leaving_the_pin(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, through_voucher_link: bool
  ) -> None:
    _, je, pin, tx = await self.booked_row(session, company, user, through_voucher_link=through_voucher_link)
    doc = await insert_document(session, company, user.id, file_name="faktura.pdf")
    item = await insert_inbox_item(session, company, user.id, document_id=doc)
    res = await attach(client, tx, {"document_id": str(doc)})
    assert res.status_code == 200
    assert res.json()["data"] == {
      "transaction_id": str(tx),
      "document_id": str(doc),
      "previous_document_id": None,
      "journal_entry_id": str(je),
      "moved_from_transaction_ids": [],
    }
    assert await pinned(session, tx) == pin
    linked = await fetch_row(session, "document_attachments", doc)
    assert (linked["journal_entry_id"], linked["link_basis"], linked["link_evidence"]) == (je, "user_confirmed", {"rule_id": "bank_row_extra_underlag"})
    stamped = await fetch_row(session, "invoice_inbox_items", item)
    assert (stamped["matched_transaction_id"], stamped["created_journal_entry_id"]) == (tx, je)

  async def test_moves_a_document_onto_the_verifikat_the_other_row_lets_go_before_the_link(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    _, je, pin, tx = await self.booked_row(session, company, user)
    doc = await insert_document(session, company, user.id)
    old = await tx_row(session, company, user, document_id=doc)
    res = await attach(client, tx, {"document_id": str(doc)})
    assert res.status_code == 200
    assert res.json()["data"]["moved_from_transaction_ids"] == [str(old)]
    assert (await pinned(session, old), await pinned(session, tx)) == (None, pin)
    assert (await fetch_row(session, "document_attachments", doc))["journal_entry_id"] == je

  @pytest.mark.parametrize("booked", [True, False])
  async def test_409_when_the_pin_is_underlag_of_another_verifikat_than_the_rows_booking(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, booked: bool
  ) -> None:
    period = await insert_period(session, company, user.id)
    je = await posted_entry(session, company, user, period)
    pin = await insert_document(session, company, user.id, journal_entry_id=await posted_entry(session, company, user, period))
    tx = await tx_row(session, company, user, document_id=pin, journal_entry_id=je if booked else None)
    res = await attach(client, tx, {"document_id": str(await insert_document(session, company, user.id))})
    assert res.status_code == 409
    error = res.json()["error"]
    assert (error["code"], error["details"]) == ("DOC_ATTACH_REPLACES_POSTED", {"previous_document_id": str(pin)})

  async def test_period_locked_when_the_verifikats_period_is_locked_nothing_is_written(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    period, je, pin, tx = await self.booked_row(session, company, user)
    doc = await insert_document(session, company, user.id)
    item = await insert_inbox_item(session, company, user.id, document_id=doc)
    await lock_period(session, period)
    res = await attach(client, tx, {"document_id": str(doc)})
    assert res.status_code == 400
    error = res.json()["error"]
    assert (error["code"], error["message"]) == ("PERIOD_LOCKED", registered("DOC_UPLOAD_PERIOD_LOCKED").message_sv)
    assert error["details"] == {"journal_entry_id": str(je)}
    assert (await pinned(session, tx), await matched(session, item)) == (pin, None)

  async def test_the_other_verifikat_refusal_names_the_copy_link_when_the_row_is_booked(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    period = await insert_period(session, company, user.id)
    je, other = await posted_entry(session, company, user, period), await posted_entry(session, company, user, period)
    tx = await tx_row(session, company, user, journal_entry_id=je)
    doc = await insert_document(session, company, user.id, journal_entry_id=other)
    details = (await attach(client, tx, {"document_id": str(doc)})).json()["error"]["details"]
    assert (details["journal_entry_id"], details["transaction_journal_entry_id"]) == (str(other), str(je))
    assert details["next"]["tool"] == "gnubok_link_document_to_voucher"
    assert details["next"]["args"] == {"document_id": str(doc), "journal_entry_id": str(je), "copy": True}


class TestDryRunAndFit:
  """The staged attach (v1 dry_run, MCP): reads and checks, writes nothing."""

  async def run(self, session: AsyncSession, company: UUID, user: User, tx: UUID, doc: UUID, **options: Any) -> OperationOutcome:
    ctx = document_attach.OperationContext(session=session, company_id=company, user_id=user.id, log=create_logger("test"))
    async with log_writes(session, "transactions", "document_attachments", "invoice_inbox_items") as writes:
      outcome = await document_attach.attach_document_to_transaction(ctx, str(tx), str(doc), **options)
      assert await writes() == []
    return outcome

  async def test_previews_both_sides_the_row_it_leaves_and_the_waiting_proposal(self, session: AsyncSession, company: UUID, user: User) -> None:
    pin = await insert_document(session, company, user.id, file_name="gammal.pdf")
    doc = await insert_document(session, company, user.id, file_name="k.pdf")
    old = await tx_row(session, company, user, document_id=doc)
    tx = await tx_row(session, company, user, document_id=pin, merchant_name="Clas Ohlson", amount=-499)
    await insert_inbox_item(session, company, user.id, document_id=pin, matched_transaction_id=tx)
    item = await insert_inbox_item(session, company, user.id, document_id=doc, matched_transaction_id=old)
    reading = {"supplier": {"name": "Clas Ohlson AB"}, "invoice": {"currency": "SEK", "invoiceDate": "2026-02-28"}, "totals": {"total": 499}}
    await session.execute(text("UPDATE invoice_inbox_items SET extracted_data = CAST(:r AS jsonb) WHERE id = :id"), {"r": json.dumps(reading), "id": item})
    outcome = await self.run(session, company, user, tx, doc, dry_run=True)
    assert outcome.ok and outcome.dry_run
    preview = dict(outcome.preview)
    warning = preview.pop("shared_document_warning")
    assert f"banktransaktion {str(old)[:8]}" in warning
    assert preview == {
      "transaction_id": str(tx),
      "transaction_description": "Clas Ohlson",
      "transaction_amount": -499,
      "transaction_currency": "SEK",
      "transaction_date": "2026-03-01",
      "document_id": str(doc),
      "document_file_name": "k.pdf",
      "document_mime_type": "application/pdf",
      "document_vendor_name": "Clas Ohlson AB",
      "document_amount": 499,
      "document_currency": "SEK",
      "document_invoice_date": "2026-02-28",
      "previous_document_id": str(pin),
      "previous_document_file_name": "gammal.pdf",
      "replaces_document": True,
      "previous_document_stays": True,
      "adds_to_verifikat": False,
      "transaction_booked": False,
      "journal_entry_id": None,
      "moves_from_transaction_ids": [str(old)],
    }

  async def test_says_the_document_is_added_beside_the_pin_and_refuses_in_a_locked_year(self, session: AsyncSession, company: UUID, user: User) -> None:
    period, je, pin, tx = await TestAttachBesideThePin().booked_row(session, company, user)
    doc = await insert_document(session, company, user.id)
    outcome = await self.run(session, company, user, tx, doc, dry_run=True)
    preview = outcome.preview
    assert (preview["replaces_document"], preview["previous_document_stays"], preview["adds_to_verifikat"]) == (False, False, True)
    assert (preview["previous_document_id"], preview["previous_document_file_name"], preview["shared_document_warning"]) == (str(pin), "kvitto.pdf", None)
    await lock_period(session, period)
    refused = await self.run(session, company, user, tx, doc, dry_run=True)
    assert (refused.ok, refused.code, refused.details) == (False, "PERIOD_LOCKED", {"journal_entry_id": str(je)})
    # Re-attaching the document already on the verifikat reads no period.
    assert (await self.run(session, company, user, tx, pin, dry_run=True)).ok

  async def test_check_fit_refuses_a_document_of_another_purchase_unless_a_reason_is_stated(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    tx = await tx_row(session, company, user, amount=-100, merchant_name="Spotify")
    doc = await insert_document(session, company, user.id)
    seen: list[Any] = []

    async def mismatch(_session: Any, _company: Any, document_id: str, row: Any, *, rate_for: Any = None) -> Any:
      seen.append((document_id, row["amount"], row["date"], row["merchant_name"]))
      return {
        "kind": "other_purchase",
        "document_amount": 900,
        "document_currency": "SEK",
        "document_amount_sek": None,
        "document_vendor": "Telia",
        "document_direction": "out",
        "transaction_text": "Spotify",
        "transaction_amount": -100,
        "transaction_currency": "SEK",
      }

    monkeypatch.setattr(fit, "find_document_row_mismatch", mismatch)
    refused = await self.run(session, company, user, tx, doc, check_fit=True)
    assert (refused.ok, refused.code, refused.details["document_vendor"]) == (False, "DOC_ROW_MISMATCH", "Telia")
    assert "Underlaget verkar höra till ett annat köp" in (refused.message_sv or "")
    stated = await self.run(session, company, user, tx, doc, dry_run=True, check_fit=True, mismatch_reason="delbetalning")
    assert (stated.ok, stated.preview["mismatch_reason"]) == (True, "delbetalning")
    assert seen == [(str(doc), -100, "2026-03-01", "Spotify")] * 2
    # Without the check, as on the dashboard, nothing is compared.
    assert "mismatch_reason" not in (await self.run(session, company, user, tx, doc, dry_run=True, mismatch_reason="x")).preview
    assert len(seen) == 2


class TestDetach:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "DELETE", "/transactions/tx-1/attach-document")
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}

  async def test_returns_403_when_the_caller_is_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await set_role(session, company, user.id, "viewer")
    assert (await detach(client, "tx-1")).status_code == 403

  async def test_returns_404_when_transaction_not_in_company(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await detach(client, uuid4())
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_TX_NOT_FOUND"

  async def test_returns_409_when_document_is_already_on_a_journal_entry(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    je = await posted_entry(session, company, user)
    doc = await insert_document(session, company, user.id, journal_entry_id=je)
    tx = await tx_row(session, company, user, document_id=doc)
    item = await insert_inbox_item(session, company, user.id, document_id=doc, matched_transaction_id=tx)
    res = await detach(client, tx)
    assert res.status_code == 409
    assert "verifikation" in res.json()["error"]["message"]
    # Nothing is written on the immutability path.
    assert (await fetch_row(session, "invoice_inbox_items", item))["matched_transaction_id"] == tx
    assert (await fetch_row(session, "transactions", tx))["document_id"] == doc

  async def test_clears_document_id_when_no_journal_entry_link(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    doc = await insert_document(session, company, user.id)
    tx = await tx_row(session, company, user, document_id=doc)
    res = await detach(client, tx)
    assert res.status_code == 200
    assert res.json()["data"] == {"transaction_id": str(tx), "document_id": None}
    assert (await fetch_row(session, "transactions", tx))["document_id"] is None

  async def test_clears_document_id_when_no_doc_was_attached(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    tx = await tx_row(session, company, user)
    # A stale back-link from the replace path is released even with nothing pinned.
    stale = await insert_inbox_item(session, company, user.id, matched_transaction_id=tx)
    res = await detach(client, tx)
    assert res.status_code == 200
    assert (await fetch_row(session, "invoice_inbox_items", stale))["matched_transaction_id"] is None

  async def test_releases_the_inbox_back_link_before_the_pin_scoped_by_transaction(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    je = await posted_entry(session, company, user)
    doc = await insert_document(session, company, user.id)
    tx = await tx_row(session, company, user, document_id=doc)
    # Scoped by transaction, not by the pinned doc: a stale item for another document is cleared too.
    stale = await insert_inbox_item(session, company, user.id, document_id=await insert_document(session, company, user.id), matched_transaction_id=tx)
    # Items already consumed by a verifikat are left alone.
    async with replica(session):
      consumed = await insert_inbox_item(session, company, user.id, matched_transaction_id=tx, created_journal_entry_id=je)
    # Order: when the pin update runs, the back-link is already released.
    seen: list[Any] = []
    await session.execute(text("CREATE TEMP TABLE pin_seen (released boolean) ON COMMIT DROP"))
    await session.execute(
      text(f"""
        CREATE FUNCTION pg_temp.pin_seen() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          INSERT INTO pin_seen SELECT matched_transaction_id IS NULL FROM invoice_inbox_items WHERE id = '{stale}';
          RETURN NEW;
        END $$
      """)
    )
    await session.execute(text("CREATE TRIGGER pin_seen BEFORE UPDATE OF document_id ON transactions FOR EACH ROW EXECUTE FUNCTION pg_temp.pin_seen()"))
    res = await detach(client, tx)
    seen = [r[0] for r in (await session.execute(text("SELECT released FROM pin_seen"))).all()]
    await session.execute(text("DROP TRIGGER pin_seen ON transactions"))
    assert res.status_code == 200
    assert seen == [True]
    assert (await fetch_row(session, "invoice_inbox_items", stale))["matched_transaction_id"] is None
    assert (await fetch_row(session, "invoice_inbox_items", consumed))["matched_transaction_id"] == tx
    assert (await fetch_row(session, "transactions", tx))["document_id"] is None

  async def test_refuses_with_409_when_the_pin_changed_under_us(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    doc = await insert_document(session, company, user.id)
    doc2 = await insert_document(session, company, user.id)
    tx = await tx_row(session, company, user, document_id=doc)
    real = document_attach._one

    # A concurrent POST pins doc-2 after our read, before the CAS.
    async def re_attached(ctx: Any, sql: str, params: dict[str, Any]) -> Any:
      found = await real(ctx, sql, params)
      if "FROM document_attachments" in sql:
        await session.execute(text("UPDATE transactions SET document_id = :d WHERE id = :id"), {"d": doc2, "id": tx})
      return found

    monkeypatch.setattr(document_attach, "_one", re_attached)
    res = await detach(client, tx)
    assert res.status_code == 409
    assert "samtidigt" in res.json()["error"]["message"]
    assert (await fetch_row(session, "transactions", tx))["document_id"] == doc2

  async def test_reports_a_failing_inbox_unlink_as_500_with_nothing_changed_logging_a_coded_cause_only(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    doc = await insert_document(session, company, user.id)
    tx = await tx_row(session, company, user, document_id=doc)
    await insert_inbox_item(session, company, user.id, document_id=doc, matched_transaction_id=tx)
    with capture_logs() as logs:
      async with refuse(session, "invoice_inbox_items", "UPDATE", "rls denied: row values here", "42501"):
        res = await detach(client, tx)
    assert res.status_code == 500
    assert "fortfarande kopplat" in res.json()["error"]["message"]
    assert (await fetch_row(session, "transactions", tx))["document_id"] == doc
    logged = " ".join(str(entry) for entry in logs if "inbox unlink failed" in entry["event"])
    assert "42501" in logged
    assert "row values here" not in logged
