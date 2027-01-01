"""Port of src/lib/agent/chat/__tests__/read-only-tools.test.ts."""

import pytest
from api.agent.chat.read_only_tools import is_read_only_tool
from api.agent.intents.registry import get_intent


@pytest.mark.parametrize("name", ["gnubok_query_journal", "gnubok_get_income_statement", "gnubok_load_skill"])
def test_keeps_read_tools_and_discovery(name: str) -> None:
  assert is_read_only_tool(name)


@pytest.mark.parametrize("name", ["gnubok_categorize_transaction", "gnubok_remember_fact", "gnubok_withdraw_pending_operation"])
def test_drops_tools_that_stage_or_write(name: str) -> None:
  assert not is_read_only_tool(name)


@pytest.mark.parametrize("name", ["gnubok_stage_tool", "gnubok_call_tool", "gnubok_not_a_tool"])
def test_drops_the_bridges_and_fails_closed_on_an_unknown_tool(name: str) -> None:
  assert not is_read_only_tool(name)


@pytest.mark.needs_stub("api.agent.intents.registry.get_intent")
def test_leaves_the_categorization_intent_with_reads_only() -> None:
  intent = get_intent("transaction.categorization")
  assert intent is not None
  kept = [name for name in intent.tools if is_read_only_tool(name)]
  assert "gnubok_query_journal" in kept
  assert "gnubok_categorize_transaction" not in kept
