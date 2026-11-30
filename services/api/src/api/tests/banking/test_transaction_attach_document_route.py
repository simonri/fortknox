"""Port of src/app/api/transactions/[id]/attach-document/__tests__/route.test.ts (24): POST and DELETE
/transactions/{id}/attach-document.

The TS queued Supabase answers and counted `from('document_attachments')` calls. Here the route runs against the
database: the transaction, document, verifikat and inbox item are rows the case inserts, "no propagation write" is
the document row unchanged (its updated_at), a refused statement is a temporary trigger (`refuse`), and log lines
are captured with structlog.
"""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.banking.conftest import fetch_row, insert_document, insert_inbox_item, insert_transaction, refuse, replica, set_role
from api.tests.ledger.conftest import anonymous, insert_entry, insert_period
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
    assert "låst" in res.json()["error"]["message"]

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
    from api.transactions import document_attach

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
    from api.transactions import document_attach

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
