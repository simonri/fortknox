"""Port of src/lib/bookkeeping/__tests__/commit-method-default.test.ts (14 cases: 7 defaultCommitMethod, 5 commitEntry,
2 commitBulkBooking): the commit doors record HOW a verifikat was committed even when the caller names nothing; the
method follows from WHO is committing (default_commit_method).

The TS asserted the commit_journal_entry / bulk_book_transactions payloads on a mocked client; here the doors run on
real Postgres and the cases read the posted verifikat's commit_method and committed_actor_*.
"""

from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import engine
from api.bookkeeping.actor_context import CommitActor, default_commit_method, run_with_actor
from api.tests.fixtures.pg import Seeded, insert_balanced_lines, insert_draft_journal_entry, seed_company
from api.tests.integrity.test_pg_sql_posting_business_events import Company, insert_tx, seed
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class TestDefaultCommitMethod:
  @pytest.mark.parametrize(
    ("actor_type", "method"),
    [("user", "user_accept"), ("api_key", "api_key"), ("mcp_oauth", "api_key"), ("agent_chat", "agent"), ("cron", None), ("system", None)],
  )
  def test_commits_as(self, actor_type: Any, method: str | None) -> None:
    assert default_commit_method(CommitActor(actor_type, None)) == method

  def test_no_actor_no_method(self) -> None:
    assert default_commit_method(None) is None


async def draft(session: AsyncSession) -> tuple[Seeded, UUID]:
  s = await seed_company(session)
  entry_id = await insert_draft_journal_entry(session, s)
  await insert_balanced_lines(session, entry_id)
  return s, entry_id


async def stamp(session: AsyncSession, entry_id: UUID | str) -> tuple[str | None, str | None, str | None]:
  row = (
    await session.execute(text("SELECT commit_method, committed_actor_type, committed_actor_label FROM journal_entries WHERE id = :id"), {"id": entry_id})
  ).one()
  return row[0], row[1], row[2]


@pytest.mark.asyncio
class TestCommitEntryMethodFollowsTheActor:
  async def test_a_signed_in_user_with_no_method_passed_commits_as_user_accept(self, session: AsyncSession) -> None:
    s, entry_id = await draft(session)
    await run_with_actor(CommitActor("user", None), lambda: engine.commit_entry(session, s.company_id, s.user_id, str(entry_id)))
    assert await stamp(session, entry_id) == ("user_accept", "user", None)

  async def test_a_method_the_caller_names_wins_over_the_derived_one(self, session: AsyncSession) -> None:
    s, entry_id = await draft(session)
    await run_with_actor(CommitActor("user", None), lambda: engine.commit_entry(session, s.company_id, s.user_id, str(entry_id), "bulk_accept"))
    assert (await stamp(session, entry_id))[:2] == ("bulk_accept", "user")

  async def test_an_api_key_commits_as_api_key_with_its_label(self, session: AsyncSession) -> None:
    s, entry_id = await draft(session)
    await run_with_actor(CommitActor("api_key", "Bokföringsrobot"), lambda: engine.commit_entry(session, s.company_id, s.user_id, str(entry_id)))
    assert await stamp(session, entry_id) == ("api_key", "api_key", "Bokföringsrobot")

  async def test_cron_records_its_actor_and_no_method(self, session: AsyncSession) -> None:
    s, entry_id = await draft(session)
    await run_with_actor(CommitActor("cron", None), lambda: engine.commit_entry(session, s.company_id, s.user_id, str(entry_id)))
    assert (await stamp(session, entry_id))[:2] == (None, "cron")

  async def test_outside_any_actor_scope_both_stay_null(self, session: AsyncSession) -> None:
    s, entry_id = await draft(session)
    await engine.commit_entry(session, s.company_id, s.user_id, str(entry_id))
    assert await stamp(session, entry_id) == (None, None, None)


async def bulk_input(session: AsyncSession) -> tuple[Company, dict[str, Any]]:
  """Two bank rows for a new samlingsverifikat: the TS linked an existing voucher (its payload was the point), but only
  a verifikat the RPC posts shows the method and the actor it was handed."""
  c = await seed(session)
  tx_ids = [str(await insert_tx(session, c, amount)) for amount in (-50, -75)]
  new_entry = {
    "description": "Bankavgifter",
    "lines": [{"account_number": "6570", "debit_amount": 125, "credit_amount": 0}, {"account_number": "1930", "debit_amount": 0, "credit_amount": 125}],
  }
  return c, {"tx_ids": tx_ids, "existing_journal_entry_id": None, "new_entry": new_entry}


@pytest.mark.asyncio
class TestCommitBulkBookingMethodAndActor:
  async def test_passes_the_method_the_caller_names_and_the_actor_in_scope(self, session: AsyncSession) -> None:
    c, data = await bulk_input(session)
    answer = await run_with_actor(
      CommitActor("user", None),
      lambda: engine.commit_bulk_booking(session, c.company_id, c.user_id, {**data, "commit_method": "bulk_accept"}),
    )
    assert (answer["ok"], answer["mode"]) == (True, "create_new"), answer
    assert await stamp(session, answer["journal_entry_id"]) == ("bulk_accept", "user", None)

  async def test_derives_the_method_from_the_actor_when_the_caller_names_none(self, session: AsyncSession) -> None:
    c, data = await bulk_input(session)
    answer = await run_with_actor(
      CommitActor("mcp_oauth", "MCP-klient (OAuth)"),
      lambda: engine.commit_bulk_booking(session, c.company_id, c.user_id, data),
    )
    assert (answer["ok"], answer["mode"]) == (True, "create_new"), answer
    assert await stamp(session, answer["journal_entry_id"]) == ("api_key", "mcp_oauth", "MCP-klient (OAuth)")
