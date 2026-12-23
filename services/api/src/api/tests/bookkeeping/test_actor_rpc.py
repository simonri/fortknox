"""Port of src/lib/bookkeeping/__tests__/actor-rpc.test.ts (10 cases; 6 here).

rpcWithActor sent the run_with_actor() scope to a posting or rättelse RPC as p_actor_type / p_actor_label. The RPCs are
api.bookkeeping.journal_rpc functions here, which read the scope themselves, so the cases assert what they record.

Not ported (4): isMissingRpcSignature and the three retries ("retries once without the actor parameters", "also retries
on 42883", "retries at most once") answer a database that predates the parameters, and a Python function has no deploy
skew. An explicit actor is an inner run_with_actor.
"""

import pytest
from api.bookkeeping import journal_rpc
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.tests.bookkeeping.test_pg_inline_rattelse import Posted, insert_posted_entry
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def posted(session: AsyncSession) -> tuple[Seeded, Posted]:
  s = await seed_company(session)
  return s, await insert_posted_entry(session, s, description="Fel text")


async def correct(session: AsyncSession, s: Seeded, entry: Posted, description: str = "Rätt text") -> None:
  await journal_rpc.correct_entry_metadata(session, s.company_id, entry.entry_id, description, None, s.user_id)


async def recorded(session: AsyncSession, entry: Posted) -> list[tuple[str | None, str | None]]:
  rows = await session.execute(text("SELECT actor_type, actor_label FROM journal_entry_rattelse_log WHERE journal_entry_id = :e"), {"e": entry.entry_id})
  return [(row[0], row[1]) for row in rows]


async def test_records_the_actor_of_the_current_scope(session: AsyncSession) -> None:
  s, entry = await posted(session)
  await run_with_actor(CommitActor("mcp_oauth", "Claude"), lambda: correct(session, s, entry))
  assert await recorded(session, entry) == [("mcp_oauth", "Claude")]


async def test_records_a_missing_label_as_null(session: AsyncSession) -> None:
  s, entry = await posted(session)
  await run_with_actor(CommitActor("user"), lambda: correct(session, s, entry))
  assert await recorded(session, entry) == [("user", None)]


async def test_takes_an_explicit_actor_over_the_scope(session: AsyncSession) -> None:
  s, entry = await posted(session)
  await run_with_actor(CommitActor("user"), lambda: run_with_actor(CommitActor("cron", "cron.x"), lambda: correct(session, s, entry)))
  assert await recorded(session, entry) == [("cron", "cron.x")]


async def test_records_no_actor_outside_a_scope(session: AsyncSession) -> None:
  s, entry = await posted(session)
  await correct(session, s, entry)
  assert await recorded(session, entry) == [(None, None)]


async def test_a_refusal_is_the_answer_and_records_nothing(session: AsyncSession) -> None:
  s, entry = await posted(session)
  with pytest.raises(journal_rpc.RpcError, match="högst 500 tecken"):
    await run_with_actor(CommitActor("user"), lambda: correct(session, s, entry, "x" * 501))
  assert await recorded(session, entry) == []
