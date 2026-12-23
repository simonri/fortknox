"""Port of tests/pg/bulk-book-commit-attribution.pg.test.ts (20261011140000_bulk_book_transactions_commit_attribution):
the samlingsverifikat records the commit method and actor the caller passes, on journal_entries and on the audit_log
COMMIT row, from both doors: a signed-in session (the dashboard) and the service path with a user id (v1, an MCP
approval). A caller that passes none of the three commits as before.

p_actor_type and p_actor_label are the run_with_actor() scope (api.bookkeeping.actor_context).
"""

from typing import Any

import pytest
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.service import BookkeepingDatabaseError
from api.tests.banking.pg_world import rows
from api.tests.banking.test_pg_bulk_book_transactions import NEW_ENTRY, actor_tenant
from api.tests.fixtures.pg import as_user
from api.transactions.bulk_book import bulk_book_transactions_rpc
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def attribution(session: AsyncSession, entry_id: str) -> dict[str, Any]:
  """What the verifikat and its COMMIT audit row say."""
  entry = await rows(
    session, "SELECT status, commit_method, committed_actor_type, committed_actor_label FROM journal_entries WHERE id = CAST(:id AS text)::uuid", id=entry_id
  )
  audit = await rows(session, "SELECT actor_type, actor_label FROM audit_log WHERE record_id = CAST(:id AS text)::uuid AND action = 'COMMIT'", id=entry_id)
  return {"entry": entry[0], "audit": audit}


class TestBulkBookCommitMethodAndActor:
  async def test_stamps_the_dashboard_caller_as_user_with_bulk_accept(self, session: AsyncSession) -> None:
    s, txs = await actor_tenant(session)
    async with as_user(session, s.user_id):
      result = await run_with_actor(
        CommitActor("user"), lambda: bulk_book_transactions_rpc(session, txs, None, NEW_ENTRY, s.company_id, commit_method="bulk_accept")
      )
    assert result["ok"] is True
    assert await attribution(session, str(result["journal_entry_id"])) == {
      "entry": {"status": "posted", "commit_method": "bulk_accept", "committed_actor_type": "user", "committed_actor_label": None},
      "audit": [{"actor_type": "user", "actor_label": None}],
    }

  async def test_stamps_an_api_key_relayed_through_the_service_role_with_its_label(self, session: AsyncSession) -> None:
    s, txs = await actor_tenant(session)
    result = await run_with_actor(
      CommitActor("mcp_oauth", "MCP-klient (OAuth)"),
      lambda: bulk_book_transactions_rpc(session, txs, None, NEW_ENTRY, s.company_id, s.user_id, commit_method="api_key"),
    )
    assert result["ok"] is True
    assert await attribution(session, str(result["journal_entry_id"])) == {
      "entry": {
        "status": "posted",
        "commit_method": "api_key",
        "committed_actor_type": "mcp_oauth",
        "committed_actor_label": "MCP-klient (OAuth)",
      },
      "audit": [{"actor_type": "mcp_oauth", "actor_label": "MCP-klient (OAuth)"}],
    }

  async def test_commits_as_before_when_the_caller_passes_none_of_the_three(self, session: AsyncSession) -> None:
    s, txs = await actor_tenant(session)
    async with as_user(session, s.user_id):
      result = await bulk_book_transactions_rpc(session, txs, None, NEW_ENTRY, s.company_id)
    assert result["ok"] is True
    assert (await attribution(session, str(result["journal_entry_id"])))["entry"] == {
      "status": "posted",
      "commit_method": None,
      "committed_actor_type": None,
      "committed_actor_label": None,
    }

  async def test_refuses_a_commit_method_outside_the_check_list(self, session: AsyncSession) -> None:
    s, txs = await actor_tenant(session)
    async with as_user(session, s.user_id):
      with pytest.raises(BookkeepingDatabaseError) as raised:
        await run_with_actor(CommitActor("user"), lambda: bulk_book_transactions_rpc(session, txs, None, NEW_ENTRY, s.company_id, commit_method="made_up"))
    assert raised.value.pgCode == "23514"
    assert await rows(session, "SELECT 1 FROM journal_entries WHERE company_id = :c", c=s.company_id) == []
