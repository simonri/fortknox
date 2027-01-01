"""Port of src/lib/agent/ask/__tests__/ledger-tools.test.ts, over the real registry."""

from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
from api.agent.ask.ledger_tools import LEDGER_READ_TOOLS, build_ledger_tools
from api.agent.tools.registry import agent_tool_registry
from api.agent.tools.types import AgentActorContext, AgentTool, AgentToolAnnotations
from api.tests.agent.conftest import Calls
from sqlalchemy.ext.asyncio import AsyncSession

COMPANY, USER = uuid4(), uuid4()
SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}


def tool(name: str, execute: Calls | None = None, **hints: bool) -> AgentTool:
  return AgentTool(
    name=name,
    description=f"desc {name}",
    input_schema=SCHEMA,
    annotations=AgentToolAnnotations(**hints) if hints else None,
    execute=execute or Calls({"tool": name}),
  )


@pytest.fixture(autouse=True)
def registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
  monkeypatch.setattr(agent_tool_registry, "_tools", {})
  monkeypatch.setattr(agent_tool_registry, "_loaders", [])
  yield


@pytest.mark.asyncio
class TestBuildLedgerTools:
  async def test_requests_exactly_the_read_whitelist_from_the_registry(self, session: AsyncSession) -> None:
    agent_tool_registry.register_many([tool("gnubok_get_salary_run"), *(tool(name) for name in reversed(LEDGER_READ_TOOLS))])
    assert [d.name for d in await build_ledger_tools(session, COMPANY, USER)] == list(LEDGER_READ_TOOLS)

  async def test_keeps_read_only_and_unannotated_tools_drops_writable_and_destructive_ones(self, session: AsyncSession) -> None:
    agent_tool_registry.register_many(
      [
        tool("gnubok_get_income_statement", read_only_hint=True),
        tool("gnubok_list_accounts"),
        tool("gnubok_categorize_transaction", read_only_hint=False),
        tool("gnubok_delete_voucher", destructive_hint=True),
      ]
    )
    names = ["gnubok_get_income_statement", "gnubok_list_accounts", "gnubok_categorize_transaction", "gnubok_delete_voucher"]
    assert [d.name for d in await build_ledger_tools(session, COMPANY, USER, names=names)] == names[:2]

  async def test_adapts_each_tool_with_an_execute_bound_to_the_actor(self, session: AsyncSession) -> None:
    runs = {name: Calls({"tool": name}) for name in ("gnubok_get_vat_report", "gnubok_get_trial_balance")}
    agent_tool_registry.register_many(tool(name, run, read_only_hint=True) for name, run in runs.items())
    balance, vat = await build_ledger_tools(session, COMPANY, USER, "conv-3")
    assert (vat.name, vat.description, vat.json_schema) == ("gnubok_get_vat_report", "desc gnubok_get_vat_report", SCHEMA)
    assert await vat.execute({"period": "2026-07"}) == {"tool": "gnubok_get_vat_report"}
    assert await balance.execute({}) == {"tool": "gnubok_get_trial_balance"}
    assert runs["gnubok_get_vat_report"].seen == [(({"period": "2026-07"}, COMPANY, USER, session, AgentActorContext(type="agent_chat", id="conv-3")), {})]

  async def test_omits_the_actor_id_when_there_is_no_conversation(self, session: AsyncSession) -> None:
    run = Calls({})
    agent_tool_registry.register(tool("gnubok_get_trial_balance", run, read_only_hint=True))
    (definition,) = await build_ledger_tools(session, COMPANY, USER)
    await definition.execute({})
    assert run.seen == [(({}, COMPANY, USER, session, AgentActorContext(type="agent_chat")), {})]

  async def test_returns_nothing_when_the_registry_is_empty(self, session: AsyncSession) -> None:
    assert await build_ledger_tools(session, COMPANY, USER) == []


def test_never_lists_a_write_or_memory_write_tool_on_the_whitelist() -> None:
  writers = {
    "gnubok_categorize_transaction",
    "gnubok_create_invoice",
    "gnubok_approve_supplier_invoice",
    "gnubok_remember_fact",
    "gnubok_forget_fact",
  }
  assert not writers & set(LEDGER_READ_TOOLS)
