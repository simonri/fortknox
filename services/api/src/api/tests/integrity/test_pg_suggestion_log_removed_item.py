"""Port of tests/pg/suggestion-log-removed-item.pg.test.ts: Senast borttagna (migration 20261117192013). Deleting an
inbox item keeps its row on the decision the deletion writes (suggestion_log.removed_item), and putting it back
inserts that row again under its own id.

The production services run as they do behind the dashboard (delete_inbox_item, list_removed_inbox_items,
restore_inbox_item), each with a signed-in member's OperationContext under company_scope, so the CompanyScoped hook,
the kept enforce_company_writer_role trigger, the constraints and the keys decide what they decide in production:

  1. the item comes back as it was: reading, mail fields, door, arrival time (so usage counts it in the month it always
     belonged to);
  2. once: a second restore, two at the same time, and a mail that was delivered again meanwhile all leave one item;
  3. not when its document was booked since;
  4. a viewer reads the list and cannot restore; a member of another company sees nothing;
  5. the copy leaves with its document;
  6. only the decision that deleted an inbox item can carry one.

The service cases (1-5) wait for agent.api.26: the deletion keeps the item through
api.agent.service.record_inbox_decision, which records nothing until src/lib/suggestion-log/inbox.ts is ported (they pass
with a stand-in that writes the row; tests/operations/test_inbox_operations.py runs the list and the restore over rows of
its own). Each TS call was its own transaction, and the list and the restore read the latest copy by created_at, so these
cases run on a scratch database of the module's own and commit after every call; the race runs two restores on their own
sessions. match on arrival's look in the bank (proposeBankMatchForInboxItem, mocked in the TS) is replaced by a recorder.
The PostgREST shim the TS ran through has no counterpart: the services take the session. Case 6 runs against the kept
schema today.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.agent import service as agent_service
from api.agent.service import list_removed_inbox_items, restore_inbox_item
from api.common.db.postgres import create_async_engine
from api.common.logger import create_logger
from api.companies.scoping import company_scope
from api.documents.inbox_item_actions import delete_inbox_item
from api.documents.operation_context import OperationContext
from api.tests.fixtures.pg import Seeded, insert_company_member, insert_posted_journal_entry, insert_user, refused, scalar, seed_company, set_active_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

# The deletion's decision row, which keeps the item.
DECISION_STUB = pytest.mark.needs_stub("api.agent.service.record_inbox_decision")

# An e-invoice's reading lives on the item alone: its document carries none.
READING = {
  "supplier": {"name": "Nordisk Kontorsservice AB", "orgNumber": "556000-0001"},
  "invoice": {"invoiceNumber": "F-1001", "invoiceDate": "2026-08-10", "currency": "SEK"},
  "totals": {"subtotal": 1000, "vatAmount": 250, "total": 1250},
  "lineItems": [{"description": "Pärmar"}],
}
ARRIVED = datetime(2026, 8, 12, 7, 30, tzinfo=UTC)

KEPT_COLUMNS = ", ".join(
  (
    "id, company_id, user_id, document_id, status, source, extracted_data, extraction_skipped, kind_hint, channel_context",
    "email_from, email_subject, email_received_at, email_body_text, resend_email_id, resend_attachment_id, created_at",
    "matched_transaction_id, routed_to_arkiv_at",
  )
)
IN_INBOX = {"ok": False, "code": "INBOX_ITEM_RESTORE_IN_INBOX"}
NOT_FOUND = {"ok": False, "code": "INBOX_ITEM_RESTORE_NOT_FOUND"}


@dataclass(slots=True)
class World:
  """The TS's beforeAll: an owner's company with a viewer, and a member of another company, on one session that
  commits after every call as the TS's pool did."""

  session: AsyncSession
  owner: Seeded
  viewer_id: UUID
  stranger_id: UUID
  bank_matches: list[tuple[Any, ...]] = field(default_factory=list)

  @property
  def company_id(self) -> UUID:
    return self.owner.company_id

  @property
  def owner_id(self) -> UUID:
    return self.owner.user_id

  @asynccontextmanager
  async def as_member(self, user_id: UUID, session: AsyncSession | None = None) -> AsyncIterator[OperationContext]:
    """The operation context a dashboard door builds for a signed-in member, in the owner's company."""
    s = session or self.session
    async with company_scope(s, user_id, self.company_id):
      yield OperationContext(session=s, company_id=self.company_id, user_id=user_id, log=create_logger("test"))
    await s.commit()

  async def run(self, sql: str, **params: Any) -> None:
    await self.session.execute(text(sql), params)
    await self.session.commit()

  async def document(self, file_name: str = "faktura-augusti.pdf") -> UUID:
    document_id = uuid4()
    await self.run(
      """
        INSERT INTO document_attachments (id, company_id, user_id, storage_path, file_name, sha256_hash, mime_type)
        VALUES (:id, :c, :u, :path, :name, :sha, 'application/pdf')
      """,
      id=document_id,
      c=self.company_id,
      u=self.owner_id,
      path=f"{self.company_id}/{document_id}.pdf",
      name=file_name,
      sha=f"sha-{document_id}",
    )
    return document_id

  async def inbox_item(self, document_id: UUID, *, email_id: str | None = None, attachment_id: str | None = None) -> UUID:
    """An open item as the mail door files it, arrived in August."""
    item_id = uuid4()
    await self.run(
      """
        INSERT INTO invoice_inbox_items
          (id, company_id, user_id, document_id, status, source, extracted_data, extraction_skipped, kind_hint, channel_context,
           email_from, email_subject, email_received_at, email_body_text, resend_email_id, resend_attachment_id, created_at)
        VALUES (:id, :c, :u, :doc, 'received', 'email', CAST(:reading AS jsonb), false, 'supplier_invoice', CAST(:channel AS jsonb),
                'faktura@example.test', 'Faktura F-1001', :arrived, 'Hej, här kommer fakturan.', :email_id, :attachment_id, :arrived)
      """,
      id=item_id,
      c=self.company_id,
      u=self.owner_id,
      doc=document_id,
      reading=json.dumps(READING),
      channel=json.dumps({"intake_source": "intake_email"}),
      arrived=ARRIVED,
      email_id=email_id or f"mail-{item_id}",
      attachment_id=attachment_id or "att-1",
    )
    return item_id

  async def item_row(self, item_id: UUID) -> dict[str, Any] | None:
    row = (await self.session.execute(text(f"SELECT {KEPT_COLUMNS} FROM invoice_inbox_items WHERE id = :id"), {"id": item_id})).mappings().first()
    await self.session.commit()
    return dict(row) if row is not None else None

  async def items_of_document(self, document_id: UUID) -> int:
    count = await scalar(self.session, "SELECT count(*) FROM invoice_inbox_items WHERE document_id = :d", d=document_id)
    await self.session.commit()
    return count

  async def kept_copies(self, document_id: UUID) -> list[str]:
    rows = (
      await self.session.execute(
        text("SELECT removed_item->>'id' FROM suggestion_log WHERE document_id = :d AND removed_item IS NOT NULL ORDER BY created_at"),
        {"d": document_id},
      )
    ).scalars()
    copies = list(rows)
    await self.session.commit()
    return copies

  async def delete(self, item_id: UUID) -> dict[str, Any]:
    async with self.as_member(self.owner_id) as ctx:
      return await delete_inbox_item(ctx, str(item_id))

  async def restore(self, user_id: UUID, item_id: UUID, session: AsyncSession | None = None) -> dict[str, Any]:
    async with self.as_member(user_id, session) as ctx:
      return await restore_inbox_item(ctx, item_id)

  async def removed(self, user_id: UUID) -> dict[str, Any]:
    async with self.as_member(user_id) as ctx:
      return await list_removed_inbox_items(ctx)

  async def removed_ids(self, user_id: UUID) -> list[str]:
    outcome = await self.removed(user_id)
    if not outcome.get("ok") or outcome.get("dryRun"):
      raise AssertionError(f"list failed: {outcome}")
    return [str(row["inbox_item_id"]) for row in outcome["data"]["removed_items"]]

  async def deleted_item(self, *, email_id: str | None = None, attachment_id: str | None = None) -> tuple[UUID, UUID, dict[str, Any]]:
    """A deleted item: filed, then deleted by the owner on their own session."""
    document_id = await self.document()
    item_id = await self.inbox_item(document_id, email_id=email_id, attachment_id=attachment_id)
    before = await self.item_row(item_id)
    assert before is not None
    outcome = await self.delete(item_id)
    assert outcome["ok"] is True and outcome["data"] == {"id": str(item_id), "deleted": True}
    assert await self.item_row(item_id) is None
    # The decision the deletion wrote keeps the row.
    assert await self.kept_copies(document_id) == [str(item_id)]
    return item_id, document_id, before


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "suggestion_log_removed_item") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  engine = create_async_engine(dsn=scratch_url, application_name="test_pg_suggestion_log_removed_item", pool_size=4, pool_recycle=-1)
  try:
    yield engine
  finally:
    await engine.dispose()


@pytest_asyncio.fixture
async def world(scratch_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
  async with AsyncSession(scratch_engine, expire_on_commit=False) as session:
    owner = await seed_company(session)
    viewer_id = await insert_user(session)
    await insert_company_member(session, owner.company_id, viewer_id, "viewer")
    other = await seed_company(session)
    await set_active_company(session, owner.user_id, owner.company_id)
    await set_active_company(session, viewer_id, owner.company_id)
    await set_active_company(session, other.user_id, other.company_id)
    await session.commit()
    w = World(session, owner, viewer_id, other.user_id)

    async def recorded(*args: Any, **kwargs: Any) -> None:
      w.bank_matches.append(args)

    monkeypatch.setattr(agent_service, "propose_bank_match_for_inbox_item", recorded)
    yield w


@DECISION_STUB
class TestADeletedInboxItemIsPutBackFromTheCopyItsDeletionKept:
  async def test_lists_it_with_its_file_reading_who_and_when_and_puts_it_back_as_it_was(self, world: World) -> None:
    w = world
    item_id, document_id, before = await w.deleted_item()

    listed = await w.removed(w.owner_id)
    assert listed["ok"] is True and not listed.get("dryRun")
    row = next(r for r in listed["data"]["removed_items"] if str(r["inbox_item_id"]) == str(item_id))
    assert {k: row[k] for k in ("file_name", "vendor_name", "amount", "currency", "email_from", "email_subject", "removed_by")} == {
      "file_name": "faktura-augusti.pdf",
      "vendor_name": "Nordisk Kontorsservice AB",
      "amount": 1250,
      "currency": "SEK",
      "email_from": "faktura@example.test",
      "email_subject": "Faktura F-1001",
      "removed_by": {"actor_type": "user", "user_id": str(w.owner_id)},
    }
    assert str(row["document_id"]) == str(document_id)
    assert (datetime.now(UTC) - datetime.fromisoformat(str(row["removed_at"]))).total_seconds() < 60

    assert await w.restore(w.owner_id, item_id) == {"ok": True, "data": {"id": str(item_id), "document_id": str(document_id), "restored": True}}

    # The same row: its id, its reading (the document has none to stand in), its mail and its arrival time, so usage
    # (which counts read documents by created_at) keeps it in August and adds nothing to this month.
    assert await w.item_row(item_id) == before
    assert before["created_at"] == ARRIVED
    assert [(str(args[1]), str(args[2])) for args in w.bank_matches] == [(str(w.company_id), str(item_id))]
    # Back in the inbox, so no longer among the deleted.
    assert str(item_id) not in await w.removed_ids(w.owner_id)

  async def test_happens_once_again_and_twice_at_the_same_time_leave_one_item(self, world: World, scratch_engine: AsyncEngine) -> None:
    w = world
    first_id, first_document, _ = await w.deleted_item()
    assert (await w.restore(w.owner_id, first_id))["ok"] is True
    assert await w.restore(w.owner_id, first_id) == IN_INBOX
    assert await w.items_of_document(first_document) == 1

    second_id, second_document, _ = await w.deleted_item()

    async def racer() -> dict[str, Any]:
      async with AsyncSession(scratch_engine, expire_on_commit=False) as own:
        return await w.restore(w.owner_id, second_id, own)

    outcomes = await asyncio.gather(racer(), racer())
    assert len([o for o in outcomes if o["ok"]]) == 1
    assert next(o for o in outcomes if not o["ok"]) == IN_INBOX
    assert await w.items_of_document(second_document) == 1

  async def test_deleted_a_second_time_it_is_put_back_from_the_later_copy(self, world: World) -> None:
    w = world
    item_id, document_id, _ = await w.deleted_item()
    assert (await w.restore(w.owner_id, item_id))["ok"] is True
    await w.run("UPDATE invoice_inbox_items SET email_subject = 'Rättad efter att den lades tillbaka' WHERE id = :id", id=item_id)
    assert (await w.delete(item_id))["ok"] is True
    assert await w.kept_copies(document_id) == [str(item_id), str(item_id)]

    # One row for the document in the list, and the later copy is what comes back.
    assert [i for i in await w.removed_ids(w.owner_id) if i == str(item_id)] == [str(item_id)]
    assert (await w.restore(w.owner_id, item_id))["ok"] is True
    after = await w.item_row(item_id)
    assert after is not None and after["email_subject"] == "Rättad efter att den lades tillbaka"

  async def test_is_refused_when_the_same_mail_was_delivered_again_meanwhile(self, world: World) -> None:
    w = world
    item_id, document_id, _ = await w.deleted_item(email_id="mail-redelivered", attachment_id="att-7")
    # The redelivery filed a new item, on a new document, under the same mail and attachment ids.
    redelivered = await w.inbox_item(await w.document("faktura-augusti-igen.pdf"), email_id="mail-redelivered", attachment_id="att-7")

    assert await w.restore(w.owner_id, item_id) == IN_INBOX
    assert await w.item_row(item_id) is None
    assert await w.items_of_document(document_id) == 0
    assert await w.item_row(redelivered) is not None

  async def test_is_refused_and_no_longer_listed_once_a_verifikat_holds_its_document(self, world: World) -> None:
    w = world
    item_id, document_id, _ = await w.deleted_item()
    journal_entry_id = await insert_posted_journal_entry(w.session, w.owner, voucher_number=1)
    await w.run("UPDATE document_attachments SET journal_entry_id = :je WHERE id = :id", je=journal_entry_id, id=document_id)

    assert await w.restore(w.owner_id, item_id) == {"ok": False, "code": "INBOX_ITEM_RESTORE_BOOKED", "details": {"journal_entry_id": str(journal_entry_id)}}
    assert await w.item_row(item_id) is None
    assert str(item_id) not in await w.removed_ids(w.owner_id)

  async def test_lets_a_viewer_read_the_list_and_refuses_their_restore_a_member_of_another_company_sees_nothing(self, world: World) -> None:
    w = world
    item_id, _, _ = await w.deleted_item()

    assert str(item_id) in await w.removed_ids(w.viewer_id)
    # The door refuses a viewer before this; the database refuses the row behind it.
    assert (await w.restore(w.viewer_id, item_id))["ok"] is False
    assert await w.item_row(item_id) is None

    # Even naming the company: its decisions are not theirs to read.
    assert await w.removed_ids(w.stranger_id) == []
    assert await w.restore(w.stranger_id, item_id) == NOT_FOUND
    assert await w.item_row(item_id) is None

    # Still there for someone who may write.
    assert (await w.restore(w.owner_id, item_id))["ok"] is True

  async def test_has_nothing_to_put_back_once_the_document_is_deleted_from_the_archive(self, world: World) -> None:
    w = world
    item_id, document_id, _ = await w.deleted_item()
    await w.run("DELETE FROM document_attachments WHERE id = :id", id=document_id)

    assert await w.kept_copies(document_id) == []
    assert str(item_id) not in await w.removed_ids(w.owner_id)
    assert await w.restore(w.owner_id, item_id) == NOT_FOUND


class TestSuggestionLogRemovedItem:
  async def test_is_carried_only_by_the_decision_that_deleted_an_inbox_item_as_a_row(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    document_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO document_attachments (id, company_id, user_id, storage_path, file_name, sha256_hash, mime_type)
        VALUES (:id, :c, :u, :path, 'faktura-augusti.pdf', :sha, 'application/pdf')
      """),
      {"id": document_id, "c": s.company_id, "u": s.user_id, "path": f"{s.company_id}/{document_id}.pdf", "sha": f"sha-{document_id}"},
    )

    async def insert(outcome: str, final: str | None, removed_item: str, kind: str = "inbox_item") -> int:
      result = await session.execute(
        text("""
          INSERT INTO suggestion_log (company_id, kind, document_id, suggestions, acted_on, final, outcome, actor_type, resolved_by, removed_item)
          VALUES (:c, :kind, :d, '[]'::jsonb, NULL, CAST(:final AS jsonb), :outcome, 'user', :u, CAST(:item AS jsonb))
        """),
        {"c": s.company_id, "kind": kind, "d": document_id, "final": final, "outcome": outcome, "u": s.user_id, "item": removed_item},
      )
      return result.rowcount  # type: ignore[attr-defined]

    item = json.dumps({"id": str(uuid4()), "document_id": str(document_id)})
    assert await insert("dismissed", None, item) == 1
    # A booking keeps no item, and neither does anything that is not a row.
    for outcome, final, removed_item in (("manual", "{}", item), ("dismissed", None, '"not a row"'), ("dismissed", None, "[]")):
      async with refused(session, "suggestion_log_removed_item"):
        await insert(outcome, final, removed_item)

  async def test_has_the_index_the_list_and_the_restore_read_through(self, session: AsyncSession) -> None:
    rows = (
      (await session.execute(text("SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' AND indexname = 'idx_suggestion_log_removed_items'")))
      .scalars()
      .all()
    )
    assert len(rows) == 1
    assert "(company_id, created_at DESC) WHERE (removed_item IS NOT NULL)" in rows[0]
