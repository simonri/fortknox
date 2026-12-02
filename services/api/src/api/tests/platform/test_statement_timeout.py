"""api.common.db.statement_timeout: the port of the PostgREST pre-request hook pre_request_statement_timeout()."""

import pytest
from api.common.db.statement_timeout import RPC_STATEMENT_TIMEOUTS, apply_rpc_statement_timeout
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _timeout(session: AsyncSession) -> str:
  return (await session.execute(text("SHOW statement_timeout"))).scalar_one()


async def test_the_timeouts_are_the_hooks() -> None:
  assert RPC_STATEMENT_TIMEOUTS == {
    "import_sie_chunk": "30s",
    "reconcile_sie_import": "30s",
    "build_ledger_account_days": "30s",
    "rollup_agent_telemetry": "30s",
  }


@pytest.mark.parametrize(
  ("rpc", "expected"),
  [
    ("import_sie_chunk", "30s"),
    ("reconcile_sie_import", "30s"),
    ("build_ledger_account_days", "30s"),
    ("rollup_agent_telemetry", "30s"),
  ],
)
async def test_raises_the_timeout_for_the_long_sie_rpcs_in_the_current_transaction(session: AsyncSession, rpc: str, expected: str) -> None:
  async with session.begin_nested():
    await apply_rpc_statement_timeout(session, rpc)
    assert await _timeout(session) == expected


@pytest.mark.parametrize("rpc", ["commit_journal_entry", "import_sie_journal_entries", "replace_sie_import", "undo_sie_import"])
async def test_leaves_the_timeout_alone_for_any_other_rpc(session: AsyncSession, rpc: str) -> None:
  before = await _timeout(session)
  await apply_rpc_statement_timeout(session, rpc)
  assert await _timeout(session) == before
