"""Port of src/lib/digital-mailboxes/__tests__/receive.test.ts: a scripted mailbox read into the real Inkorg (the invoice inbox's own
pipeline, unentitled to AI, so nothing is extracted) on real rows."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.integrations.registry import extension_registry
from api.models.user import User
from api.notifications.digital_mailboxes import connections, deliver_mailbox_document, receive, resolve_inbox_owner
from api.notifications.digital_mailboxes.connections import Connection
from api.notifications.digital_mailboxes.http import DigitalMailboxApiError
from api.notifications.digital_mailboxes.receive import InboxUnavailableError, sync_connection
from api.supplier_invoices.inbox_extension import invoice_inbox_extension
from api.tests.fixtures.pg import insert_company_member, insert_user
from api.tests.purchasing.inbox_harness import quota
from api.tests.purchasing.test_invoice_inbox_upload_routes import Ai, ai, make_pdf
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

__all__ = ["ai", "quota"]

log = structlog.get_logger("test")
ACTOR: Any = {"type": "cron", "label": "Kivra"}
NOTHING = {"filed": 0, "already": 0, "noFile": 0, "failed": 0, "more": False}


class Mailbox:
  """A receiver whose documents carry an invoice PDF and its specification, each with bytes of its own."""

  def __init__(self) -> None:
    self.listed: list[dict[str, str | None]] = []
    self.list_error: Exception | None = None
    self.errors: dict[str, Exception] = {}
    self.asked_since: list[tuple[Any, datetime | None]] = []
    self.fetched: list[str] = []
    self.document: dict[str, Any] = {}
    self.files: list[dict[str, Any]] | None = None

  async def list_documents(self, account: dict[str, str | None], since: datetime | None) -> list[dict[str, str | None]]:
    self.asked_since.append((account, since))
    if self.list_error:
      raise self.list_error
    return self.listed

  async def get_document(self, account: dict[str, str | None], ref: str) -> dict[str, Any]:
    self.fetched.append(ref)
    if ref in self.errors:
      raise self.errors[ref]
    document = {
      "ref": ref,
      "receivedAt": "2026-10-10T00:00:00Z",
      "subject": f"Faktura {ref}",
      "senderName": "Leverantör AB",
      "senderOrgNumber": "4420059216",
      "kind": "invoice",
      "meta": {"type": "invoice"},
      **self.document,
    }
    comment = f"\n% {ref}".encode()
    files = [
      {"name": f"{ref}.pdf", "contentType": "application/pdf", "bytes": make_pdf(1) + comment},
      {"name": f"{ref}-spec.pdf", "contentType": "application/pdf", "bytes": make_pdf(2) + comment},
    ]
    return {"document": document, "files": files if self.files is None else self.files}


@pytest.fixture(autouse=True)
def inbox(ai: Ai) -> Iterator[None]:
  ai.entitled = False
  registered = extension_registry.get(invoice_inbox_extension.id) is not None
  if not registered:
    extension_registry.register(invoice_inbox_extension)
  yield
  if not registered:
    extension_registry.unregister(invoice_inbox_extension.id)


@pytest.fixture
def mailbox() -> Mailbox:
  return Mailbox()


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  return await make_company(session, user)


@pytest_asyncio.fixture
async def connection(session: AsyncSession, company: UUID, user: User) -> Connection:
  patch = {"receive_state": "active", "account_ref": "ck1", "receive_since": "2026-09-01T00:00:00Z", "receive_connected_by": user.id}
  return await connections.upsert_connection(session, company, "kivra", patch)


async def reread(session: AsyncSession, connection: Connection) -> Connection:
  row = await connections.get_connection(session, connection["company_id"], "kivra")
  assert row is not None
  return row


async def rows(session: AsyncSession, sql: str, company: UUID) -> list[dict[str, Any]]:
  return [dict(row) for row in (await session.execute(text(sql), {"c": company})).mappings()]


async def arrivals(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  return await rows(session, "SELECT * FROM arrivals WHERE company_id = :c ORDER BY source_ref", company)


async def record(session: AsyncSession, company: UUID, ref: str) -> None:
  """An arrival recorded earlier, for `ref`."""
  sql = """INSERT INTO arrivals (id, company_id, source, source_ref, received_at, fetched_by) VALUES (:id, :c, 'kivra', :r, now(), CAST(:by AS jsonb))"""
  await session.execute(text(sql), {"id": uuid4(), "c": company, "r": ref, "by": json.dumps(ACTOR)})


class TestDeliverMailboxDocument:
  async def deliver(self, session: AsyncSession, connection: Connection, mailbox: Mailbox, user: User, ref: str = "c1") -> str:
    return await deliver_mailbox_document(session, connection=connection, receiver=mailbox, ref=ref, owner_id=str(user.id), actor=ACTOR, log=log)

  @pytest.mark.asyncio
  async def test_files_the_first_part_as_the_inbox_item_and_archives_the_rest_under_the_same_arrival(
    self, session: AsyncSession, company: UUID, connection: Connection, mailbox: Mailbox, user: User
  ) -> None:
    assert await self.deliver(session, connection, mailbox, user) == "filed"
    (item,) = await rows(session, "SELECT * FROM invoice_inbox_items WHERE company_id = :c", company)
    assert (item["user_id"], item["kind_hint"], item["email_from"], item["email_subject"], item["channel_context"]) == (
      user.id,
      "supplier_invoice",
      "Leverantör AB",
      "Faktura c1",
      {"intake_source": "kivra", "external_ref": "c1"},
    )
    documents = await rows(session, "SELECT id, file_name, upload_source FROM document_attachments WHERE company_id = :c", company)
    main, spec = (next(d for d in documents if d["file_name"] == name) for name in ("c1.pdf", "c1-spec.pdf"))
    assert (item["document_id"], spec["upload_source"], len(documents)) == (main["id"], "api", 2)

    (arrival,) = await arrivals(session, company)
    assert (arrival["source"], arrival["source_ref"], arrival["fetched_by"], arrival["subject"]) == ("kivra", "c1", ACTOR, "Faktura c1")
    assert (arrival["sender"], arrival["received_at"]) == ({"name": "Leverantör AB", "org_number": "4420059216"}, datetime(2026, 10, 10, tzinfo=UTC))
    assert (arrival["source_meta"]["kind"], arrival["source_meta"]["provider_meta"]) == ("invoice", {"type": "invoice"})
    outputs = await rows(session, "SELECT output_kind, output_id, role FROM arrival_outputs WHERE company_id = :c", company)
    assert {(o["output_kind"], o["output_id"], o["role"]) for o in outputs} == {
      ("document", main["id"], "attachment"),
      ("inbox_item", item["id"], "attachment"),
      ("document", spec["id"], "attachment"),
    }

  @pytest.mark.asyncio
  async def test_answers_already_without_calling_the_provider_when_an_arrival_records_the_document(
    self, session: AsyncSession, company: UUID, connection: Connection, mailbox: Mailbox, user: User
  ) -> None:
    await record(session, company, "c1")
    assert await self.deliver(session, connection, mailbox, user) == "already"
    assert mailbox.fetched == []

  @pytest.mark.asyncio
  async def test_records_a_letter_with_no_file_part_as_an_arrival_so_it_is_not_fetched_again(
    self, session: AsyncSession, company: UUID, connection: Connection, mailbox: Mailbox, user: User
  ) -> None:
    mailbox.document = {"receivedAt": None, "subject": "Hej", "senderName": None, "senderOrgNumber": None, "kind": "other", "meta": {}}
    mailbox.files = [{"name": "tom.pdf", "contentType": "application/pdf", "bytes": b""}, {"name": "brev.html", "contentType": "text/html", "bytes": b"Hej"}]
    assert await self.deliver(session, connection, mailbox, user, "c2") == "no_file"
    (arrival,) = await arrivals(session, company)
    assert (arrival["source_ref"], arrival["source_meta"]["skipped"], arrival["sender"]) == ("c2", "no_file_part", {})
    assert await rows(session, "SELECT id FROM invoice_inbox_items WHERE company_id = :c", company) == []
    assert await self.deliver(session, connection, mailbox, user, "c2") == "already"

  @pytest.mark.asyncio
  async def test_a_further_part_that_cannot_be_archived_does_not_stop_the_delivery(
    self, session: AsyncSession, company: UUID, connection: Connection, mailbox: Mailbox, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def refused(session: AsyncSession, *_: Any) -> None:
      await session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(receive, "upload_document", refused)
    with capture_logs() as logged:
      assert await self.deliver(session, connection, mailbox, user) == "filed"
    assert "mailbox document part could not be archived" in [entry["event"] for entry in logged]
    assert len(await arrivals(session, company)) == 1

  @pytest.mark.asyncio
  async def test_refuses_when_the_deployment_has_no_inbox_extension(
    self, session: AsyncSession, company: UUID, connection: Connection, mailbox: Mailbox, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(extension_registry, "get", lambda _: None)
    with pytest.raises(InboxUnavailableError):
      await self.deliver(session, connection, mailbox, user)
    with pytest.raises(InboxUnavailableError):
      mailbox.listed = [{"ref": "c1", "receivedAt": None}]
      await sync_connection(session, connection=connection, receiver=mailbox, actor=ACTOR, log=log)
    assert await arrivals(session, company) == []


class TestSyncConnection:
  @pytest.mark.asyncio
  async def test_files_what_is_new_skips_what_is_known_caps_the_run_and_records_the_sync(
    self, session: AsyncSession, company: UUID, connection: Connection, mailbox: Mailbox
  ) -> None:
    await record(session, company, "known")
    await connections.update_connection(session, connection, connections.connection_error("Kivra answered 503"))
    mailbox.listed = [
      {"ref": "c3", "receivedAt": "2026-10-12T00:00:00Z"},
      {"ref": "known", "receivedAt": "2026-10-01T00:00:00Z"},
      {"ref": "c1", "receivedAt": "2026-10-10T00:00:00Z"},
      {"ref": "c2", "receivedAt": "2026-10-11T00:00:00Z"},
    ]
    result = await sync_connection(session, connection=connection, receiver=mailbox, actor=ACTOR, log=log, max_documents=2)
    assert result == {"filed": 2, "already": 1, "noFile": 0, "failed": 0, "more": True}
    assert mailbox.asked_since == [({"accountRef": "ck1", "mailboxRef": None}, datetime(2026, 9, 1, tzinfo=UTC))]
    # Oldest first.
    assert mailbox.fetched == ["c1", "c2"]
    synced = await reread(session, connection)
    assert (synced["last_error"], synced["last_error_at"]) == (None, None)
    assert synced["last_synced_at"] is not None

  @pytest.mark.asyncio
  async def test_counts_a_failing_document_and_keeps_going_with_the_reason_on_the_connection(
    self, session: AsyncSession, company: UUID, connection: Connection, mailbox: Mailbox
  ) -> None:
    mailbox.listed = [{"ref": "bad", "receivedAt": "2026-10-10T00:00:00Z"}, {"ref": "good", "receivedAt": "2026-10-11T00:00:00Z"}]
    mailbox.errors = {"bad": DigitalMailboxApiError("kivra", "unavailable", "provider down")}
    with capture_logs() as logged:
      result = await sync_connection(session, connection=connection, receiver=mailbox, actor=ACTOR, log=log)
    assert result == {**NOTHING, "filed": 1, "failed": 1}
    synced = await reread(session, connection)
    assert synced["last_error"] == "provider down"
    assert synced["last_synced_at"] is not None
    (refused,) = [entry for entry in logged if entry["event"] == "mailbox document could not be filed"]
    assert (refused["ref"], refused["providerKind"]) == ("bad", "unavailable")

  @pytest.mark.asyncio
  async def test_a_document_the_database_refuses_leaves_the_rest_of_the_run_working(
    self, session: AsyncSession, company: UUID, connection: Connection, mailbox: Mailbox, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    pipeline = (invoice_inbox_extension.services or {})["file_inbox_delivery"]

    async def refused_once(session: AsyncSession, delivery: Any) -> Any:
      filed = await pipeline(session, delivery)
      if delivery["channel_context"]["external_ref"] == "bad":
        await session.execute(text("SELECT 1 / 0"))
      return filed

    monkeypatch.setitem(invoice_inbox_extension.services or {}, "file_inbox_delivery", refused_once)
    mailbox.listed = [{"ref": "bad", "receivedAt": "2026-10-10T00:00:00Z"}, {"ref": "good", "receivedAt": "2026-10-11T00:00:00Z"}]
    result = await sync_connection(session, connection=connection, receiver=mailbox, actor=ACTOR, log=log)
    assert result == {**NOTHING, "filed": 1, "failed": 1}
    items = await rows(session, "SELECT channel_context FROM invoice_inbox_items WHERE company_id = :c", company)
    assert [item["channel_context"]["external_ref"] for item in items] == ["good"]

  @pytest.mark.asyncio
  async def test_records_a_failure_to_list_on_the_connection_and_raises_it(self, session: AsyncSession, connection: Connection, mailbox: Mailbox) -> None:
    mailbox.list_error = DigitalMailboxApiError("kivra", "network", "inbox listing: timed out")
    with pytest.raises(DigitalMailboxApiError):
      await sync_connection(session, connection=connection, receiver=mailbox, actor=ACTOR, log=log)
    failed = await reread(session, connection)
    assert (failed["last_error"], failed["last_synced_at"]) == ("inbox listing: timed out", None)

  @pytest.mark.asyncio
  async def test_does_nothing_for_a_connection_that_is_not_active(self, session: AsyncSession, connection: Connection, mailbox: Mailbox) -> None:
    pending = {**connection, "receive_state": "pending"}
    assert await sync_connection(session, connection=pending, receiver=mailbox, actor=ACTOR, log=log) == NOTHING
    assert mailbox.asked_since == []

  @pytest.mark.asyncio
  async def test_says_on_the_connection_that_the_company_has_nobody_to_file_for(
    self, session: AsyncSession, company: UUID, connection: Connection, mailbox: Mailbox
  ) -> None:
    await session.execute(text("DELETE FROM company_members WHERE company_id = :c"), {"c": company})
    assert await sync_connection(session, connection=connection, receiver=mailbox, actor=ACTOR, log=log) == NOTHING
    assert (await reread(session, connection))["last_error"] == "Företaget saknar ägare att lägga dokumenten hos."


@pytest.mark.asyncio
async def test_the_owner_is_the_member_who_connected_else_the_first_owner(session: AsyncSession, company: UUID, connection: Connection, user: User) -> None:
  admin = await insert_user(session)
  await insert_company_member(session, company, admin, "admin")
  connected = {**connection, "receive_connected_by": str(admin)}
  assert await resolve_inbox_owner(session, connected) == str(admin)
  assert await resolve_inbox_owner(session, {**connection, "receive_connected_by": None}) == str(user.id)
  await session.execute(text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company, "u": admin})
  assert await resolve_inbox_owner(session, connected) == str(user.id)
  await session.execute(text("DELETE FROM company_members WHERE company_id = :c"), {"c": company})
  assert await resolve_inbox_owner(session, connected) is None
