"""Port of src/lib/pending-operations/__tests__/agent-reason.test.ts."""

import asyncio
from types import MappingProxyType, SimpleNamespace
from typing import Any, Literal

import pytest
from api.agent.agent_reason import (
  AGENT_REASON_PROPERTY,
  MAX_AGENT_REASON_CHARS,
  agent_reason_column,
  current_agent_reason,
  is_missing_column_error,
  normalize_agent_reason,
  split_agent_reason,
  with_agent_reason,
  write_with_agent_reason,
)
from api.tests.agent.conftest import Calls


def tool(agent_reason: Literal["added", "own"] | None) -> Any:
  return SimpleNamespace(agent_reason=agent_reason)


class TestNormalizeAgentReason:
  def test_trims_and_reads_a_blank_reason_as_none(self) -> None:
    assert normalize_agent_reason("  Matches invoice 1042 by OCR.  ") == "Matches invoice 1042 by OCR."
    assert normalize_agent_reason("") is None
    assert normalize_agent_reason(" \n\t ") is None

  @pytest.mark.parametrize("raw", [None, 42, ["why"], {"why": "x"}])
  def test_drops_anything_but_a_string(self, raw: Any) -> None:
    assert normalize_agent_reason(raw) is None

  def test_keeps_a_reason_of_exactly_the_limit(self) -> None:
    exact = "a" * MAX_AGENT_REASON_CHARS
    assert normalize_agent_reason(exact) == exact

  def test_cuts_a_longer_reason_at_a_word_boundary_and_marks_the_cut(self) -> None:
    words = " ".join(f"word{i}" for i in range(120))
    cut = normalize_agent_reason(words)
    assert cut is not None
    assert len(cut) <= MAX_AGENT_REASON_CHARS
    assert cut.endswith("…")
    kept = cut[:-1]
    assert words.startswith(kept)
    assert words[len(kept)] == " "
    assert not kept.endswith(" ")

  def test_cuts_inside_a_single_word_longer_than_the_limit(self) -> None:
    assert normalize_agent_reason("x" * 800) == "x" * (MAX_AGENT_REASON_CHARS - 1) + "…"

  def test_counts_code_points_as_the_database_does(self) -> None:
    assert normalize_agent_reason("\U0001f4ce" * 600) == "\U0001f4ce" * (MAX_AGENT_REASON_CHARS - 1) + "…"


class TestSplitAgentReason:
  def test_removes_an_added_reason_and_returns_it_normalized(self) -> None:
    args, reason = split_agent_reason(tool("added"), {"transaction_id": "t-1", "reason": "  Same supplier as the last 12 months.  "})
    assert args == {"transaction_id": "t-1"}
    assert reason == "Same supplier as the last 12 months."

  def test_keeps_a_tools_own_reason_in_place_and_reads_it_too(self) -> None:
    given = {"invoice_id": "i-1", "reason": "Fel belopp"}
    args, reason = split_agent_reason(tool("own"), given)
    assert args is given
    assert reason == "Fel belopp"

  def test_leaves_the_arguments_of_a_tool_that_takes_no_reason(self) -> None:
    given = {"reason": "not mine"}
    assert split_agent_reason(tool(None), given) == (given, None)

  def test_answers_no_reason_when_none_was_sent(self) -> None:
    given = {"transaction_id": "t-1"}
    assert split_agent_reason(tool("added"), given) == (given, None)

  def test_removes_an_empty_added_reason_too(self) -> None:
    assert split_agent_reason(tool("added"), {"a": 1, "reason": "   "}) == ({"a": 1}, None)


@pytest.mark.asyncio
async def test_the_reason_is_visible_inside_the_block_only_and_per_call_chain() -> None:
  async def seen_with(reason: str | None, pause: float) -> str | None:
    with with_agent_reason(reason):
      await asyncio.sleep(pause)
      return current_agent_reason()

  assert current_agent_reason() is None
  assert await asyncio.gather(seen_with("first", 0.005), seen_with("second", 0), seen_with(None, 0)) == ["first", "second", None]
  assert current_agent_reason() is None


class TestWritingTheColumn:
  def test_names_the_column_only_with_a_reason(self) -> None:
    assert agent_reason_column("why") == {"agent_reason": "why"}
    assert agent_reason_column(None) == {}
    assert agent_reason_column("") == {}

  @pytest.mark.asyncio
  async def test_writes_once_without_the_column_when_there_is_no_reason(self) -> None:
    write = Calls({"error": None})
    await write_with_agent_reason(None, write)
    assert [args for args, _ in write.seen] == [(None,)]

  @pytest.mark.asyncio
  async def test_writes_again_without_the_reason_while_the_column_is_missing(self) -> None:
    write = Calls(lambda reason: {"error": {"code": "PGRST204"} if reason else None})
    assert await write_with_agent_reason("why", write) == {"error": None}
    assert [args for args, _ in write.seen] == [("why",), (None,)]

  @pytest.mark.asyncio
  async def test_does_not_retry_any_other_failure(self) -> None:
    write = Calls({"error": {"code": "23514"}})
    assert await write_with_agent_reason("why", write) == {"error": {"code": "23514"}}
    assert len(write.seen) == 1

  def test_reads_two_codes_as_a_missing_column(self) -> None:
    assert is_missing_column_error({"code": "PGRST204"})
    assert is_missing_column_error({"code": "42703"})
    assert not is_missing_column_error({"code": "23514"})
    assert not is_missing_column_error(None)


def test_the_property_is_a_plain_string_with_a_short_instruction_and_no_max_length() -> None:
  assert set(AGENT_REASON_PROPERTY) == {"type", "description"}
  assert AGENT_REASON_PROPERTY["type"] == "string"
  assert len(AGENT_REASON_PROPERTY["description"]) < 100
  assert isinstance(AGENT_REASON_PROPERTY, MappingProxyType)
