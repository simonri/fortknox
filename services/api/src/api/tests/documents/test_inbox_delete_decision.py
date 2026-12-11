"""src/lib/documents/__tests__/inbox-delete-decision.test.ts: deleting an inbox item dismisses the model's reading of
its underlag. deleteInboxItem records it in suggestion_log after the delete went through, with the item's whole row so
it can be put back, and records nothing when the delete is refused or a dry run.

The suggestion-log calls are spied on as the TS's vi.mock did (their port is agent.api.26's); the rows are real.
"""

import pytest
from api.agent import service as agent
from api.documents.inbox_item_actions import delete_inbox_item
from api.documents.repository import Fetched
from api.tests.documents.conftest import insert_doc, row
from api.tests.documents.inbox_removal_spies import BOOM, DecisionSpies, StatementHook, spies_fixture, statements_fixture  # noqa: F401 (fixtures)
from api.tests.documents.test_document_actions import ctx_of, insert_item
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_mailed_item(session: AsyncSession, seeded: Seeded, **columns: object) -> str:
  doc = await insert_doc(session, seeded)
  item = await insert_item(
    session,
    seeded,
    document_id=doc,
    email_from="faktura@example.test",
    email_body_text="Hej, här kommer fakturan.",
    **columns,
  )
  return str(item)


class TestDeleteInboxItemSuggestionLog:
  async def test_records_the_deletion_as_a_dismissal_after_the_item_is_gone_keeping_the_whole_row_it_deleted(
    self, session: AsyncSession, seeded: Seeded, spies: DecisionSpies
  ) -> None:
    item = await insert_mailed_item(session, seeded)
    whole = await row(session, "SELECT * FROM invoice_inbox_items WHERE id = :i", i=item)
    assert whole is not None

    outcome = await delete_inbox_item(ctx_of(session, seeded), item)

    assert outcome["ok"] is True
    # Every column: what is not read here cannot be put back.
    assert spies.snapshots == [whole]
    assert len(spies.decisions) == 1
    snapshot, booking, user_id, checks, removed = spies.decisions[0]
    assert (str(snapshot["inboxItemId"]), snapshot["documentId"]) == (item, whole["document_id"])
    assert booking is None
    assert user_id == seeded.user_id
    assert checks == [{"id": "already_booked", "result": "pass", "detail": None}]
    assert removed == whole
    assert spies.present_at_record == [False]

  async def test_records_nothing_when_the_delete_fails_is_refused_or_is_a_dry_run(
    self, session: AsyncSession, seeded: Seeded, spies: DecisionSpies, statements: list[StatementHook]
  ) -> None:
    ctx = ctx_of(session, seeded)
    failing = await insert_mailed_item(session, seeded)
    statements.append(lambda sql, params: Fetched(rows=[], error=BOOM) if sql.startswith("DELETE") else None)
    assert (await delete_inbox_item(ctx, failing))["ok"] is False
    statements.clear()

    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    booked = await insert_mailed_item(session, seeded, created_journal_entry_id=entry)
    assert (await delete_inbox_item(ctx, booked))["code"] == "INBOX_ITEM_DELETE_BOOKED"

    dry = await insert_mailed_item(session, seeded)
    assert (await delete_inbox_item(ctx, dry, dry_run=True))["ok"] is True

    assert spies.decisions == []
    for kept in (failing, booked, dry):
      assert await row(session, "SELECT id FROM invoice_inbox_items WHERE id = :i", i=kept) is not None


class TestOwnerStubs:
  """The agent stubs the delete calls (stubs/documents.csv), pinned to the TS they stand in for (RULINGS ruling 1)."""

  async def test_passed_is_the_checks_ts_body(self) -> None:
    assert agent.passed("already_booked") == {"id": "already_booked", "result": "pass", "detail": None}
    assert agent.passed("already_booked", "x") == {"id": "already_booked", "result": "pass", "detail": "x"}

  async def test_the_snapshot_starts_as_the_ts_does_and_the_decision_never_raises(self, session: AsyncSession, seeded: Seeded) -> None:
    item = {"id": "item-1", "document_id": "doc-1", "extracted_data": {"documentKind": "receipt"}}
    snapshot = await agent.snapshot_inbox_extraction(session, seeded.company_id, item)
    assert snapshot == {
      "companyId": seeded.company_id,
      "inboxItemId": "item-1",
      "documentId": "doc-1",
      "extraction": {"documentKind": "receipt"},
      "model": None,
    }
    assert await agent.record_inbox_decision(session, snapshot, None, seeded.user_id, [agent.passed("already_booked")], item) is None
