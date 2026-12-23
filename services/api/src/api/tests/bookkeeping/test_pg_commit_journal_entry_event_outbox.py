"""Port of tests/pg/commit-journal-entry-event-outbox.pg.test.ts (20261016001100_commit_journal_entry_writes_committed_event):
commit_journal_entry writes the journal_entry.committed row into event_log inside the transaction that posts the
verifikat. The event exists if and only if the voucher was posted: a commit writes exactly one row, carrying the actor
it was given; a refused commit writes none. The event-bus handler's later write for the same entry (same dedupe_key,
ON CONFLICT DO NOTHING) adds nothing.

The RPC is api.bookkeeping.journal_rpc.commit_journal_entry; its p_actor_* parameters are the run_with_actor() scope.
"""

from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import journal_rpc
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.journal_rpc import RpcError
from api.events.dedupe_key import event_dedupe_key
from api.events.handlers.event_log import insert_event_log_rows
from api.tests.banking.pg_world import rows
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  insert_balanced_lines,
  insert_company_member,
  insert_draft_journal_entry,
  insert_lines,
  insert_user,
  seed_company,
)
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

COMMITTED = "journal_entry.committed"


async def event_rows(session: AsyncSession, entry_id: UUID) -> list[dict[str, Any]]:
  sql = "SELECT user_id, company_id, event_type, entity_id, dedupe_key, data FROM event_log WHERE entity_id = :id AND event_type = 'journal_entry.committed'"
  return await rows(session, sql, id=entry_id)


async def assert_still_a_draft(session: AsyncSession, entry_id: UUID) -> None:
  assert await rows(session, "SELECT status, voucher_number FROM journal_entries WHERE id = :id", id=entry_id) == [{"status": "draft", "voucher_number": 0}]


async def prepared_draft(session: AsyncSession) -> tuple[Seeded, UUID]:
  s = await seed_company(session)
  entry_id = await insert_draft_journal_entry(session, s)
  await insert_balanced_lines(session, entry_id, 1250)
  return s, entry_id


async def commit(session: AsyncSession, s: Seeded, entry_id: UUID, method: str | None = None, actor: CommitActor | None = None) -> int:
  async def call() -> dict[str, int]:
    return await journal_rpc.commit_journal_entry(session, s.company_id, entry_id, method)

  return (await (run_with_actor(actor, call) if actor is not None else call()))["voucher_number"]


class TestTheCommittedEventIsWrittenInTheCommit:
  async def test_a_member_commit_writes_exactly_one_event_row_attributed_to_the_caller_and_the_actor(self, session: AsyncSession) -> None:
    s, entry_id = await prepared_draft(session)
    # A second member commits, so the row's user_id is provably the caller, not the entry's creator.
    member = await insert_user(session)
    await insert_company_member(session, s.company_id, member, "member")

    async with as_user(session, member):
      number = await commit(session, s, entry_id, "user_accept", CommitActor("user", "Anna Andersson"))
    assert number > 0

    events = await event_rows(session, entry_id)
    assert len(events) == 1
    data = events[0].pop("data")
    assert events[0] == {
      "user_id": member,
      "company_id": s.company_id,
      "event_type": COMMITTED,
      "entity_id": entry_id,
      "dedupe_key": event_dedupe_key(COMMITTED, str(entry_id)),
    }
    entry = data["entry"]
    assert (entry["id"], entry["status"], entry["voucher_number"]) == (str(entry_id), "posted", number)
    assert (entry["commit_method"], entry["committed_actor_type"], entry["committed_actor_label"]) == ("user_accept", "user", "Anna Andersson")
    assert sorted(line["account_number"] for line in entry["lines"]) == ["1930", "3001"]

  async def test_a_service_role_commit_persists_the_row_with_the_entry_creator_as_user(self, session: AsyncSession) -> None:
    s, entry_id = await prepared_draft(session)
    number = await commit(session, s, entry_id, "agent", CommitActor("mcp_oauth", "Claude (MCP)"))

    events = await event_rows(session, entry_id)
    assert len(events) == 1
    assert events[0]["user_id"] == s.user_id
    entry = events[0]["data"]["entry"]
    assert (entry["status"], entry["voucher_number"]) == ("posted", number)
    assert (entry["commit_method"], entry["committed_actor_type"], entry["committed_actor_label"]) == ("agent", "mcp_oauth", "Claude (MCP)")

  async def test_the_event_bus_handler_s_write_for_the_same_entry_adds_nothing(self, session: AsyncSession) -> None:
    s, entry_id = await prepared_draft(session)
    await commit(session, s, entry_id)
    before = await event_rows(session, entry_id)

    # What api.events.handlers.event_log writes for the emit that follows the commit.
    bus_row = {
      "user_id": s.user_id,
      "company_id": s.company_id,
      "event_type": COMMITTED,
      "entity_id": entry_id,
      "data": {"entry": {"from": "bus"}},
      "dedupe_key": event_dedupe_key(COMMITTED, str(entry_id)),
    }
    await insert_event_log_rows(session, [bus_row])

    after = await event_rows(session, entry_id)
    assert len(after) == 1
    assert after == before


class TestARefusedCommitWritesNoEvent:
  async def test_a_period_locked_after_the_draft_was_prepared(self, session: AsyncSession) -> None:
    s, entry_id = await prepared_draft(session)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": s.fiscal_period_id})
    with pytest.raises(RpcError, match="locked/closed fiscal period"):
      await commit(session, s, entry_id, "user_accept", CommitActor("user", "x"))
    assert await event_rows(session, entry_id) == []
    await assert_still_a_draft(session, entry_id)

  async def test_an_unbalanced_entry(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await insert_draft_journal_entry(session, s)
    await insert_lines(session, entry_id, (Line("1930", debit_amount=100), Line("3001", credit_amount=90)))
    # The balance check is deferred to the end of the transaction, which the RPC was in the TS: fired here inside the
    # commit's own savepoint.
    with pytest.raises(DBAPIError, match="is not balanced: debit=100 credit=90"):
      async with session.begin_nested():
        await commit(session, s, entry_id)
        await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    assert await event_rows(session, entry_id) == []
    await assert_still_a_draft(session, entry_id)

  async def test_a_second_commit_of_an_entry_already_posted(self, session: AsyncSession) -> None:
    s, entry_id = await prepared_draft(session)
    await commit(session, s, entry_id)
    with pytest.raises(RpcError, match="Draft journal entry not found"):
      await commit(session, s, entry_id)
    assert len(await event_rows(session, entry_id)) == 1

  async def test_a_caller_who_cannot_write_the_company(self, session: AsyncSession) -> None:
    s, entry_id = await prepared_draft(session)
    async with as_user(session, await insert_user(session)):
      with pytest.raises(RpcError) as raised:
        await commit(session, s, entry_id)
    assert raised.value.code == "42501"
    assert await event_rows(session, entry_id) == []
    await assert_still_a_draft(session, entry_id)
