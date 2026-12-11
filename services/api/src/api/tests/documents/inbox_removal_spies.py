"""Shared spies of the inbox removal tests (test_inbox_delete_decision.py, test_inbox_delete_several.py): the
suggestion-log calls deleteInboxItem makes, recorded as vi.mock recorded them, and a hook that answers one statement
with a chosen result, as createQueuedMockSupabase's enqueue did."""

from collections.abc import Callable
from typing import Any

import pytest
from api.agent import service as agent
from api.documents import repository
from api.documents.repository import Fetched
from sqlalchemy import text


class DecisionSpies:
  def __init__(self) -> None:
    self.snapshots: list[dict[str, Any]] = []
    self.decisions: list[tuple[Any, ...]] = []
    self.snapshot_failures: set[str] = set()
    self.present_at_record: list[bool] = []


@pytest.fixture(name="spies")
def spies_fixture(monkeypatch: pytest.MonkeyPatch) -> DecisionSpies:
  out = DecisionSpies()

  async def snapshot(session: Any, company_id: Any, item: dict[str, Any]) -> dict[str, Any]:
    out.snapshots.append(item)
    if str(item["id"]) in out.snapshot_failures:
      raise RuntimeError("snapshot failed")
    return {"companyId": company_id, "inboxItemId": item["id"], "documentId": item.get("document_id"), "extraction": None, "model": None}

  async def record(session: Any, *args: Any) -> None:
    out.decisions.append(args)
    item_id = args[0]["inboxItemId"]
    still = await session.execute(text("SELECT count(*) FROM invoice_inbox_items WHERE id = :i"), {"i": item_id})
    out.present_at_record.append(still.scalar_one() > 0)

  monkeypatch.setattr(agent, "snapshot_inbox_extraction", snapshot)
  monkeypatch.setattr(agent, "record_inbox_decision", record)
  return out


StatementHook = Callable[[str, dict[str, Any]], Fetched | None]


@pytest.fixture(name="statements")
def statements_fixture(monkeypatch: pytest.MonkeyPatch) -> list[StatementHook]:
  """Hooks over repository.fetch: the first that answers a statement replaces it; None runs it for real."""
  hooks: list[StatementHook] = []
  real = repository.fetch

  async def fetch(session: Any, sql: str, params: dict[str, Any] | None = None) -> Fetched:
    for hook in hooks:
      answer = hook(sql, params or {})
      if answer is not None:
        return answer
    return await real(session, sql, params)

  monkeypatch.setattr(repository, "fetch", fetch)
  return hooks


BOOM = {"message": "boom", "code": "500"}
