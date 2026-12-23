"""Port of tests/pg/inline-rattelse-actor.pg.test.ts (migration 20261016005000): an inline rättelse records WHO relayed
it, beside the acting user's uuid.

- journal_entry_rattelse_log.actor_type / actor_label carry the actor of correct_entry_metadata and
  correct_entry_lines_inline;
- the audit rows of the same rättelse name the same actor;
- a caller that names no actor still works and records NULL, its audit rows falling back to 'user';
- a type outside the committed_actor_type list is refused, nothing written.

The SQL's p_actor_type / p_actor_label parameters are the run_with_actor() scope of api.bookkeeping.journal_rpc.
Dropped: "signatures and grants" (2 cases: the RPCs are Python functions, so there is no overload and no grant).
"""

from collections.abc import Awaitable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.journal_rpc import RpcError, correct_entry_lines_inline, correct_entry_metadata
from api.tests.banking.pg_world import rows
from api.tests.fixtures.pg import as_user, insert_posted_journal_entry, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# The struck 3001 credit, replaced by the same amount on 3002.
REPLACEMENT = [{"account_number": "3002", "debit_amount": 0, "credit_amount": 1000}]


@dataclass(frozen=True, slots=True)
class Posted:
  company_id: UUID
  user_id: UUID
  entry_id: UUID
  revenue_line_id: UUID


@pytest_asyncio.fixture
async def posted(session: AsyncSession) -> Posted:
  s = await seed_company(session)
  entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)
  # The replacement line's account must be in the chart.
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
      VALUES (:u, :c, '3002', 'Försäljning 12 %', 3, 'revenue', 'credit') ON CONFLICT DO NOTHING
    """),
    {"u": s.user_id, "c": s.company_id},
  )
  line = await scalar(session, "SELECT id FROM journal_entry_lines WHERE journal_entry_id = :e AND account_number = '3001'", e=entry_id)
  return Posted(s.company_id, s.user_id, entry_id, line)


async def log_rows(session: AsyncSession, p: Posted) -> list[tuple[Any, ...]]:
  sql = "SELECT rattelse_type, actor, actor_type, actor_label FROM journal_entry_rattelse_log WHERE journal_entry_id = :e ORDER BY created_at"
  return [tuple(row.values()) for row in await rows(session, sql, e=p.entry_id)]


async def entry_audit(session: AsyncSession, p: Posted) -> list[tuple[Any, ...]]:
  """The audit row of the rättelse's UPDATE (write_audit_log files the fixture's draft -> posted as COMMIT)."""
  sql = "SELECT actor_type, actor_label FROM audit_log WHERE record_id = :e AND table_name = 'journal_entries' AND action = 'UPDATE'"
  return [tuple(row.values()) for row in await rows(session, sql, e=p.entry_id)]


def metadata(session: AsyncSession, p: Posted, description: str, user_id: UUID | None) -> Awaitable[dict[str, Any]]:
  return correct_entry_metadata(session, p.company_id, p.entry_id, description=description, user_id=user_id)


def strike(session: AsyncSession, p: Posted) -> Awaitable[dict[str, Any]]:
  return correct_entry_lines_inline(session, p.company_id, p.entry_id, [p.revenue_line_id], REPLACEMENT, p.user_id)


class TestCorrectEntryMetadataActorOnTheRattelseLog:
  async def test_writes_actor_type_and_label_and_the_audit_update_row_names_the_same_actor(self, session: AsyncSession, posted: Posted) -> None:
    await run_with_actor(CommitActor("api_key", "Bokföringsagent"), lambda: metadata(session, posted, "Rättad text", posted.user_id))
    assert await log_rows(session, posted) == [("metadata", posted.user_id, "api_key", "Bokföringsagent")]
    assert await entry_audit(session, posted) == [("api_key", "Bokföringsagent")]

  async def test_records_the_actor_for_a_signed_in_caller_too(self, session: AsyncSession, posted: Posted) -> None:
    async with as_user(session, posted.user_id, posted.company_id):
      await run_with_actor(CommitActor("user"), lambda: metadata(session, posted, "Rättad i appen", None))
    assert await log_rows(session, posted) == [("metadata", posted.user_id, "user", None)]

  async def test_keeps_working_without_an_actor_null_on_the_log_and_the_audit_falls_back_to_user(self, session: AsyncSession, posted: Posted) -> None:
    await metadata(session, posted, "Gammal anropsform", posted.user_id)
    assert await log_rows(session, posted) == [("metadata", posted.user_id, None, None)]
    assert await entry_audit(session, posted) == [("user", None)]

  async def test_refuses_an_actor_type_outside_the_list_and_writes_nothing(self, session: AsyncSession, posted: Posted) -> None:
    robot = CommitActor("robot")  # type: ignore[arg-type]
    with pytest.raises(RpcError, match="actor_type_check"):
      await run_with_actor(robot, lambda: metadata(session, posted, "X", posted.user_id))
    assert await log_rows(session, posted) == []
    assert await scalar(session, "SELECT description FROM journal_entries WHERE id = :e", e=posted.entry_id) != "X"


class TestCorrectEntryLinesInlineActorOnTheRattelseLog:
  async def test_writes_the_actor_and_the_audit_rows_of_the_struck_and_added_lines_name_it(self, session: AsyncSession, posted: Posted) -> None:
    result = await run_with_actor(CommitActor("mcp_oauth", "Claude"), lambda: strike(session, posted))
    assert result["log_id"]
    assert await log_rows(session, posted) == [("lines", posted.user_id, "mcp_oauth", "Claude")]
    # The struck line's DELETE row and the replacement line's INSERT row.
    audit = await rows(
      session,
      """
      SELECT action, actor_type, actor_label FROM audit_log
       WHERE table_name = 'journal_entry_lines'
         AND ((action = 'DELETE' AND record_id = :line)
           OR (action = 'INSERT' AND new_state->>'journal_entry_id' = :e AND new_state->>'account_number' = '3002'))
       ORDER BY action
      """,
      line=posted.revenue_line_id,
      e=str(posted.entry_id),
    )
    assert [tuple(row.values()) for row in audit] == [("DELETE", "mcp_oauth", "Claude"), ("INSERT", "mcp_oauth", "Claude")]

  async def test_keeps_working_for_a_caller_that_names_no_actor(self, session: AsyncSession, posted: Posted) -> None:
    await strike(session, posted)
    assert await log_rows(session, posted) == [("lines", posted.user_id, None, None)]

  async def test_never_leaks_the_actor_past_the_call(self, session: AsyncSession, posted: Posted) -> None:
    """The SQL set the actor for its own transaction; the port for its own block, inside the request's transaction."""
    await run_with_actor(CommitActor("cron", "cron.test"), lambda: strike(session, posted))
    [left] = await rows(
      session, "SELECT coalesce(current_setting('app.actor_type', true), '') AS t, coalesce(current_setting('app.actor_label', true), '') AS l"
    )
    assert left == {"t": "", "l": ""}
