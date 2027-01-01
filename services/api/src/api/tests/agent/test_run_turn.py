"""Port of src/lib/agent/chat/__tests__/{run-turn-*,friendly-model-error}.test.ts. The model, the system prompt and the tools are
faked as the TS mocked them; the company, its memory and the stored messages are real rows."""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

import pytest
import pytest_asyncio
from api.agent import repository
from api.agent.agent_reason import current_agent_reason
from api.agent.chat import run_turn, system_prompt
from api.agent.chat.run_turn import (
  MAX_HISTORY_MESSAGES,
  MAX_TOOL_RESULT_CHARS,
  PRE_OUTPUT_RETRY_DELAYS_MS,
  ChatTurn,
  bound_tool_result_text,
  friendly_model_error,
  is_provider_overload,
  is_transient_stream_error,
  repair_dangling_tool_use,
  run_chat_turn,
  strip_thinking,
  wrap_tool_result,
)
from api.agent.chat.system_prompt import PromptBlocks, PromptFacts
from api.agent.composer import client as claude
from api.agent.composer.client import MAX_TOKENS_DEEP, MAX_TOKENS_STANDARD
from api.agent.intents.registry import AgentIntent, IntentAtoms, get_intent
from api.agent.tools.registry import AgentToolRegistry
from api.agent.tools.types import AgentTool
from api.ai.errors import AiRequestError
from api.companies.member_permissions import shadow_writer
from api.companies.member_permissions.doors import DOOR_SPECS, DoorClass
from api.companies.member_permissions.shadow import reset_permission_shadow_for_tests
from api.companies.scoping import company_scope
from api.settings import settings
from api.tests.agent.conftest import Calls, conversation, insert_row, pending_operation
from api.tests.fixtures.pg import Seeded
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

type Event = dict[str, Any]
type Stream = Callable[[dict[str, Any], Callable[[str], None], Callable[[Event], None]], Awaitable[dict[str, Any]]]

OVERLOADED = "Assistenten är överbelastad just nu, försök igen om en minut."
# The `error` event of a stream that already answered 200: no status, and the event's JSON as the message.
OVERLOADED_EVENT = '{"type":"error","error":{"details":null,"type":"overloaded_error","message":"Overloaded"},"request_id":"req_test"}'


def says(words: str, stop_reason: str = "end_turn") -> dict[str, Any]:
  return {"content": [{"type": "text", "text": words}], "stop_reason": stop_reason}


def calls(name: str, call_id: str = "tu_1", **given: Any) -> dict[str, Any]:
  return {"content": [{"type": "tool_use", "id": call_id, "name": name, "input": given}], "stop_reason": "tool_use"}


def make_tool(name: str, result: Any = None, **over: Any) -> AgentTool:
  return AgentTool(name=name, description="", input_schema={"type": "object", "properties": {}}, execute=Calls(result), **over)


def runs(tool: AgentTool) -> list[dict[str, Any]]:
  """The arguments of each run of a tool."""
  assert isinstance(tool.execute, Calls)
  return [args[0] for args, _ in tool.execute.seen]


def intent(*tools: str, effort: Literal["high", "xhigh"] | None = None) -> AgentIntent:
  return AgentIntent(
    id="general.help",
    button_label="x",
    sheet_title="x",
    atoms=IntentAtoms(mode="progressive", horizontal=[], include_company_vertical=False, include_company_modifiers=False),
    tools=tools,
    model="claude-sonnet-5",
    capture=Calls({}),
    prompt_template=lambda _given: "",
    thinking_effort=effort,
  )


@dataclass
class World:
  session: AsyncSession
  tenant: Seeded
  conversation_id: str
  registry: AgentToolRegistry
  # What each model call answers, or raises, or does.
  answers: list[dict[str, Any] | Exception | Stream] = field(default_factory=list)
  requests: list[dict[str, Any]] = field(default_factory=list)
  prompted: list[PromptFacts] = field(default_factory=list)
  events: list[Event] = field(default_factory=list)
  waits: list[float] = field(default_factory=list)

  async def stream(self, request: dict[str, Any], *, on_text: Callable[[str], None], on_event: Callable[[Event], None]) -> dict[str, Any]:
    self.requests.append(request)
    answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
    if isinstance(answer, Exception):
      raise answer
    if callable(answer):
      return await answer(request, on_text, on_event)
    for block in answer["content"]:
      if block["type"] == "text":
        on_text(block["text"])
    return answer

  async def build_system_prompt(self, _session: AsyncSession, facts: PromptFacts) -> PromptBlocks:
    self.prompted.append(facts)
    return PromptBlocks(blocks=[], prompt_hash="sha256:test", atoms_loaded=["horizontal/swedish-vat"])

  async def turn(self, *answers: dict[str, Any] | Exception | Stream, tools: list[AgentTool] | None = None, **over: Any) -> list[Event]:
    self.answers, self.events = list(answers), []
    if tools:
      self.registry.register_many(tools)
    defaults: dict[str, Any] = {
      "user_id": self.tenant.user_id,
      "company_id": self.tenant.company_id,
      "company_name": "Acme AB",
      "first_name": "Anna",
      "intent": intent(*[tool.name for tool in tools or []]),
      "conversation_id": self.conversation_id,
      "user_message": "hej",
      "user_message_hidden": False,
      "locale": "sv",
      "read_only": False,
      "role": None,
      "emit": lambda event: self.events.append(event) or True,
      "persist": False,
    }
    await run_chat_turn(self.session, ChatTurn(**{**defaults, **over}))
    return self.events

  def of(self, kind: str) -> list[Event]:
    return [event for event in self.events if event["kind"] == kind]

  def sent_back(self) -> list[dict[str, Any]]:
    """The tool_result blocks the model got on its second call."""
    return self.requests[1]["messages"][-1]["content"]

  async def stored(self) -> list[tuple[str, Any, bool]]:
    rows = await self.session.execute(
      text("SELECT role, content, hidden FROM agent_messages WHERE conversation_id = :c ORDER BY created_at"), {"c": self.conversation_id}
    )
    return [(row.role, row.content if isinstance(row.content, list) else json.loads(row.content), row.hidden) for row in rows]


@pytest_asyncio.fixture
async def world(session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
  world = World(session, tenant, await conversation(session, tenant), AgentToolRegistry())

  async def wait(seconds: float) -> None:
    world.waits.append(seconds * 1000)

  monkeypatch.setattr(claude, "get_anthropic", lambda: world)
  monkeypatch.setattr(system_prompt, "build_system_prompt", world.build_system_prompt)
  monkeypatch.setattr(run_turn, "agent_tool_registry", world.registry)
  monkeypatch.setattr(run_turn, "_sleep", wait)
  async with company_scope(session, tenant.user_id, tenant.company_id):
    yield world


def failure(message: str, status: int | None = None) -> AiRequestError:
  return AiRequestError(message, status)


class TestFriendlyModelError:
  @pytest.mark.parametrize(
    ("err", "says"),
    [
      (failure("Too Many Requests", 429), "upptagen"),
      (Exception("ThrottlingException: Rate exceeded"), "upptagen"),
      (Exception("socket hang up ETIMEDOUT"), "Anslutningen"),
      (failure("Internal Server Error", 500), "tillfälligt fel"),
      (Exception(OVERLOADED_EVENT), OVERLOADED),
      (failure("Overloaded", 529), OVERLOADED),
      (failure("Bedrock is unable to process your request.", 503), OVERLOADED),
      (Exception("weird"), "Något gick fel"),
    ],
  )
  def test_names_the_failure_in_swedish(self, err: Exception, says: str) -> None:
    assert says in friendly_model_error(err)

  def test_never_leaks_the_raw_english_message(self) -> None:
    out = friendly_model_error(Exception("ValidationException: model id invalid"))
    assert "ValidationException" not in out
    assert "model id" not in out


class TestIsTransientStreamError:
  @pytest.mark.parametrize(
    "err",
    [
      Exception("Unexpected event order, got message_stop"),
      Exception("request ended without sending any chunks"),
      failure("Too many requests", 429),
      failure("Internal failure", 503),
      Exception("read ECONNRESET"),
      Exception("Request timed out"),
      Exception(OVERLOADED_EVENT),
      Exception('{"type":"error","error":{"type":"api_error","message":"Internal server error"}}'),
      failure("Overloaded", 529),
    ],
  )
  def test_a_corrupt_stream_throttling_a_5xx_and_a_cut_are_transient(self, err: Exception) -> None:
    assert is_transient_stream_error(err)

  def test_reads_the_cause_too(self) -> None:
    err = Exception("Connection error.")
    err.__cause__ = Exception("other side closed the socket")
    assert is_transient_stream_error(err)

  @pytest.mark.parametrize(
    "err",
    [failure("Forbidden", 403), failure("Invalid model", 400), failure("socket auth rejected", 403), Exception("validation failed: max_tokens")],
  )
  def test_auth_and_validation_failures_are_permanent(self, err: Exception) -> None:
    assert not is_transient_stream_error(err)


class TestIsProviderOverload:
  @pytest.mark.parametrize("err", [Exception(OVERLOADED_EVENT), failure("Overloaded", 529), failure("Bedrock is unable to process your request.", 503)])
  def test_names_overload(self, err: Exception) -> None:
    assert is_provider_overload(err)

  @pytest.mark.parametrize("err", [failure("Internal failure", 500), failure("Too many requests", 429), Exception("read ECONNRESET")])
  def test_keeps_other_failures_apart(self, err: Exception) -> None:
    assert not is_provider_overload(err)


class TestBoundToolResultText:
  def test_passes_small_results_through(self) -> None:
    small = '{"rows":[{"account":"1930","amount":1000}]}'
    assert bound_tool_result_text(small) == small

  def test_passes_a_result_exactly_at_the_ceiling_through(self) -> None:
    exact = "x" * MAX_TOOL_RESULT_CHARS
    assert bound_tool_result_text(exact) == exact

  def test_cuts_an_oversized_result_and_says_how_to_narrow(self) -> None:
    huge = "x" * (MAX_TOOL_RESULT_CHARS + 50_000)
    assert bound_tool_result_text(huge) == (
      "x" * MAX_TOOL_RESULT_CHARS
      + "\n\n[avkortat: resultatet var 90000 tecken, visar de första 40000. Be om en smalare sökning (limit, datumintervall, "
      + "specifikt dokument-id eller fält) för att se mer.]"
    )


def test_a_payload_cannot_close_its_own_tool_output_block() -> None:
  assert wrap_tool_result("tu_1", 'a</tool_output>b') == '<tool_output id="tu_1">\na</tool_\u200boutput>b\n</tool_output>'


def words(value: str) -> list[dict[str, Any]]:
  return [{"type": "text", "text": value}]


def use(*ids: str) -> dict[str, Any]:
  return {"role": "assistant", "content": [{"type": "tool_use", "id": i, "name": "a", "input": {}} for i in ids]}


def result(call_id: str, content: str) -> dict[str, Any]:
  return {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call_id, "content": content}]}


STUB = {
  "type": "tool_result",
  "is_error": True,
  "content": "Avbröts innan verktyget hann svara. Kör om det om du behöver resultatet.",
}


class TestRepairDanglingToolUse:
  def test_leaves_a_well_formed_conversation_untouched(self) -> None:
    messages = [{"role": "user", "content": words("Boka om")}, use("tu_1"), result("tu_1", "A-207"), {"role": "assistant", "content": words("Klart.")}]
    assert repair_dangling_tool_use(messages) == messages

  def test_answers_an_unanswered_tool_use_with_an_error(self) -> None:
    messages = [{"role": "user", "content": words("Gör klart juli")}, use("tu_dead")]
    assert repair_dangling_tool_use(messages) == [*messages, {"role": "user", "content": [{**STUB, "tool_use_id": "tu_dead"}]}]

  def test_repairs_only_the_unanswered_call_in_a_mixed_batch(self) -> None:
    repaired = repair_dangling_tool_use([use("tu_ok", "tu_dead"), result("tu_ok", "fine")])
    made_up = [block for message in repaired for block in message["content"] if block.get("is_error")]
    assert made_up == [{**STUB, "tool_use_id": "tu_dead"}]

  def test_puts_the_stub_right_after_the_turn_that_opened_it(self) -> None:
    repaired = repair_dangling_tool_use([use("tu_dead"), {"role": "user", "content": words("är du kvar?")}])
    assert [message["role"] for message in repaired] == ["assistant", "user", "user"]
    assert repaired[1]["content"][0]["tool_use_id"] == "tu_dead"
    assert repaired[2]["content"] == words("är du kvar?")

  def test_repairs_a_result_that_arrived_after_an_intervening_turn(self) -> None:
    repaired = repair_dangling_tool_use([use("tu_late"), {"role": "user", "content": words("hallå?")}, result("tu_late", "sent too late")])
    assert repaired[1:] == [{"role": "user", "content": [{**STUB, "tool_use_id": "tu_late"}]}, {"role": "user", "content": words("hallå?")}]

  def test_drops_a_result_whose_tool_use_never_preceded_it(self) -> None:
    hello = {"role": "user", "content": words("hej")}
    assert repair_dangling_tool_use([hello, result("tu_ghost", "orphan")]) == [hello]

  def test_tolerates_content_that_is_no_list(self) -> None:
    messages = [{"role": "user", "content": "plain string content"}, {"role": "assistant", "content": None}]
    assert repair_dangling_tool_use(messages) == messages


class TestStripThinking:
  def test_drops_thinking_and_keeps_text_and_tool_use(self) -> None:
    kept = [{"type": "text", "text": "svar"}, {"type": "tool_use", "id": "t1", "name": "gnubok_load_skill", "input": {}}]
    thought = [{"type": "thinking", "thinking": "raw chain of thought", "signature": "sig"}, {"type": "redacted_thinking", "data": "xxx"}]
    assert strip_thinking([*thought, *kept]) == kept

  def test_is_a_no_op_without_thinking(self) -> None:
    assert strip_thinking(words("x")) == words("x")


@pytest.mark.asyncio
class TestMaxTokensWithNoVisibleText:
  async def test_is_an_error_instead_of_a_bare_turn_complete(self, world: World) -> None:
    await world.turn({"content": [{"type": "thinking", "thinking": "long reasoning", "signature": "s"}], "stop_reason": "max_tokens"})
    assert world.events == [{"kind": "error", "message": "Assistenten fick slut på utrymme innan svaret blev klart. Försök igen."}]

  async def test_still_completes_when_it_cut_a_partial_answer(self, world: World) -> None:
    await world.turn(says("Din moms för juli är", "max_tokens"))
    assert world.of("error") == []
    assert world.of("turn_complete") == [{"kind": "turn_complete", "assistant_text": "Din moms för juli är"}]

  async def test_completes_normally_on_end_turn(self, world: World) -> None:
    await world.turn(says("Klart svar."))
    assert world.events == [{"kind": "text_delta", "delta": "Klart svar."}, {"kind": "turn_complete", "assistant_text": "Klart svar."}]


@pytest.mark.asyncio
class TestMemory:
  async def test_shows_a_remembered_fact(self, world: World) -> None:
    fact = {"id": "mem-abc", "kind": "pattern", "content": "Hyresfaktura kommer 25:e varje månad", "created_at": "2026-05-18T10:00:00Z"}
    await world.turn(calls("gnubok_remember_fact"), says("Klart."), tools=[make_tool("gnubok_remember_fact", fact)])
    assert world.of("memory_captured") == [
      {
        "kind": "memory_captured",
        "tool_use_id": "tu_1",
        "action": "remembered",
        "memory_id": "mem-abc",
        "memory_kind": "pattern",
        "content": "Hyresfaktura kommer 25:e varje månad",
      }
    ]

  async def test_shows_a_forgotten_fact(self, world: World) -> None:
    await world.turn(calls("gnubok_forget_fact", "tu_2"), says("Glömt."), tools=[make_tool("gnubok_forget_fact", {"id": "mem-old", "is_active": False})])
    assert world.of("memory_captured") == [{"kind": "memory_captured", "tool_use_id": "tu_2", "action": "forgotten", "memory_id": "mem-old"}]

  async def test_marks_the_facts_of_the_turn_as_used(self, world: World) -> None:
    async def remember(content: str, **values: Any) -> str:
      return await insert_row(world.session, "agent_memory", company_id=world.tenant.company_id, kind="fact", content=content, source="composer", **values)

    old = datetime.now(UTC) - timedelta(days=90)
    relevant = await remember("X", relevance_score=Decimal("1"), last_accessed_at=old)
    pinned = await remember("Y", relevance_score=Decimal("0.5"), is_pinned=True, last_accessed_at=old)
    await remember("Z", is_active=False, last_accessed_at=old)
    await world.turn(says("OK."), persist=True)
    assert [fact["id"] for fact in world.prompted[0].ranked_memory] == [pinned, relevant]
    used = await world.session.execute(text("SELECT id::text FROM agent_memory WHERE last_accessed_at > :old"), {"old": old})
    assert set(used.scalars()) == {relevant, pinned}

  async def test_shows_nothing_for_another_tool(self, world: World) -> None:
    name = "gnubok_list_uncategorized_transactions"
    await world.turn(calls(name), says("Done."), tools=[make_tool(name, {"id": "x"})])
    assert world.of("memory_captured") == []


@pytest.mark.asyncio
class TestOnlyOfferedToolsRun:
  @pytest.fixture
  def tools(self) -> list[AgentTool]:
    return [make_tool("gnubok_query_journal", {"ok": True}), make_tool("gnubok_categorize_transaction", {"ok": True})]

  async def test_offers_a_read_only_turn_the_read_tools_only(self, world: World, tools: list[AgentTool]) -> None:
    await world.turn(says("Hej."), tools=tools, read_only=True)
    assert [tool["name"] for tool in world.requests[0]["tools"]] == ["gnubok_query_journal"]

  async def test_refuses_a_write_tool_the_model_names_in_a_read_only_turn(self, world: World, tools: list[AgentTool]) -> None:
    await world.turn(calls("gnubok_categorize_transaction", transaction_id="tx-1"), says("Klart."), tools=tools, read_only=True)
    assert runs(tools[1]) == []
    refusal = "Verktyget gnubok_categorize_transaction är inte tillgängligt i den här konversationen."
    assert world.sent_back() == [{"type": "tool_result", "tool_use_id": "tu_1", "is_error": True, "content": refusal}]

  async def test_runs_an_offered_read_tool_in_a_read_only_turn(self, world: World, tools: list[AgentTool]) -> None:
    await world.turn(calls("gnubok_query_journal"), says("Klart."), tools=tools, read_only=True)
    assert len(runs(tools[0])) == 1
    assert world.sent_back() == [{"type": "tool_result", "tool_use_id": "tu_1", "content": '<tool_output id="tu_1">\n{"ok":true}\n</tool_output>'}]

  async def test_runs_the_write_tool_in_a_turn_that_offers_it(self, world: World, tools: list[AgentTool]) -> None:
    await world.turn(calls("gnubok_categorize_transaction"), says("Klart."), tools=tools)
    assert len(runs(tools[1])) == 1


@pytest.mark.asyncio
class TestPermissionShadow:
  @pytest.fixture(autouse=True)
  def rows(self, monkeypatch: pytest.MonkeyPatch) -> Calls:
    reset_permission_shadow_for_tests()
    writer = Calls()
    monkeypatch.setattr(shadow_writer, "insert_shadow_row", writer)
    return writer

  async def _same_turn_twice(
    self, world: World, rows: Calls, monkeypatch: pytest.MonkeyPatch, tool: AgentTool, door: DoorClass, role: str
  ) -> list[dict[str, Any]]:
    """The turn with the shadow off and then on: the same events. Answers the rows it logged."""
    world.registry.register_door_resolver(lambda _tool: door)
    seen = []
    for switch in ("off", ""):
      monkeypatch.setattr(settings, "PERMISSIONS_SHADOW", switch)
      seen.append(await world.turn(calls(tool.name), says("Klart."), tools=[tool], role=role))
      for _ in range(5):
        await asyncio.sleep(0)
      if switch == "off":
        assert rows.seen == []
    assert seen[0] == seen[1]
    return [args[0] for args, _ in rows.seen]

  async def test_logs_nothing_when_a_members_write_is_staged(self, world: World, rows: Calls, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = make_tool("gnubok_create_voucher", {"staged": True, "operation_id": None, "risk_level": "medium"})
    assert await self._same_turn_twice(world, rows, monkeypatch, tool, door("BOOK", stageable=True), "member") == []

  async def test_logs_one_row_when_a_viewers_turn_runs_a_write(self, world: World, rows: Calls, monkeypatch: pytest.MonkeyPatch) -> None:
    (row,) = await self._same_turn_twice(world, rows, monkeypatch, make_tool("gnubok_sync_bank", {"synced": 0}), door("BOOK_HOUSE", stageable=False), "viewer")
    expected = {
      "door": "assistant:gnubok_sync_bank",
      "method": None,
      "principal_kind": "assistant",
      "user_id": str(world.tenant.user_id),
      "company_id": str(world.tenant.company_id),
      "today_outcome": "allow",
      "decide_outcome": "deny",
      "decide_reason": "SPONSOR_LACKS_PERMISSION",
      "expected": False,
    }
    assert {key: row[key] for key in expected} == expected

  async def test_logs_a_direct_write_the_assistant_could_only_have_staged(self, world: World, rows: Calls, monkeypatch: pytest.MonkeyPatch) -> None:
    (row,) = await self._same_turn_twice(
      world, rows, monkeypatch, make_tool("gnubok_create_transactions", {"created": 1}), door("BOOK", stageable=False), "owner"
    )
    assert (row["today_outcome"], row["decide_outcome"], row["decide_reason"]) == ("allow", "deny", "STAGE_REQUIRED")


def door(spec: str, *, stageable: bool) -> DoorClass:
  return DoorClass(**{**{name: getattr(DOOR_SPECS[spec], name) for name in DOOR_SPECS[spec].__dataclass_fields__}, "stageable": stageable})


@pytest.mark.asyncio
class TestTransientStreamRetry:
  async def test_retries_a_transient_failure_and_completes_the_turn(self, world: World) -> None:
    await world.turn(Exception("Unexpected event order, got message_stop"), says("Hej igen."))
    assert world.of("stream_restart") == [{"kind": "stream_restart", "assistant_text": ""}]
    assert world.of("error") == []
    assert world.of("turn_complete") == [{"kind": "turn_complete", "assistant_text": "Hej igen."}]
    assert len(world.requests) == 2

  async def test_rides_out_an_overload_before_the_first_token_with_growing_waits(self, world: World) -> None:
    await world.turn(Exception(OVERLOADED_EVENT), failure("Bedrock is unable to process your request.", 503), says("Hej igen."))
    assert len(world.requests) == 3
    assert world.waits == [1_000, 2_000]
    assert world.of("error") == []
    assert len(world.of("turn_complete")) == 1

  async def test_says_the_assistant_is_overloaded_once_the_retries_are_spent(self, world: World) -> None:
    with pytest.raises(Exception, match="overloaded_error"):
      await world.turn(Exception(OVERLOADED_EVENT))
    assert len(world.requests) == len(PRE_OUTPUT_RETRY_DELAYS_MS) + 1
    assert world.waits == list(PRE_OUTPUT_RETRY_DELAYS_MS)
    assert world.of("error") == [{"kind": "error", "message": OVERLOADED}]

  async def test_restarts_an_attempt_that_already_streamed_text_only_once(self, world: World) -> None:
    async def fail_after_text(_request: Any, on_text: Callable[[str], None], _on_event: Any) -> dict[str, Any]:
      on_text("Hej")
      raise failure("Service unavailable", 503)

    with pytest.raises(AiRequestError, match="Service unavailable"):
      await world.turn(fail_after_text)
    assert len(world.requests) == 2
    assert world.waits == [750]
    assert world.of("stream_restart") == [{"kind": "stream_restart", "assistant_text": ""}]
    assert world.of("error") == [{"kind": "error", "message": OVERLOADED}]

  async def test_starts_no_retry_once_the_turn_has_spent_the_window(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter([1_000_000, 1_060_000])
    monkeypatch.setattr(run_turn, "_now_ms", lambda: next(clock))
    with pytest.raises(Exception, match="overloaded_error"):
      await world.turn(Exception(OVERLOADED_EVENT))
    assert len(world.requests) == 2
    assert world.of("error") == [{"kind": "error", "message": OVERLOADED}]

  async def test_does_not_retry_a_403(self, world: World) -> None:
    with pytest.raises(AiRequestError, match="Forbidden"):
      await world.turn(failure("Forbidden", 403))
    assert world.of("stream_restart") == []
    assert len(world.of("error")) == 1
    assert len(world.requests) == 1


@pytest.mark.asyncio
class TestExtendedThinking:
  async def test_asks_for_summarized_thinking_when_the_intent_opts_in(self, world: World) -> None:
    await world.turn(says("ok"), intent=intent(effort="high"))
    (request,) = world.requests
    assert request["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert request["output_config"] == {"effort": "high"}
    assert request["max_tokens"] == MAX_TOKENS_STANDARD

  async def test_raises_the_output_ceiling_for_the_deep_tier(self, world: World) -> None:
    await world.turn(says("ok"), intent=intent(effort="xhigh"))
    assert world.requests[0]["output_config"] == {"effort": "xhigh"}
    assert world.requests[0]["max_tokens"] == MAX_TOKENS_DEEP

  async def test_omits_thinking_and_effort_when_the_intent_does_not(self, world: World) -> None:
    await world.turn(says("ok"))
    assert set(world.requests[0]) == {"model", "max_tokens", "system", "messages"}
    assert world.requests[0]["max_tokens"] == MAX_TOKENS_STANDARD

  @pytest.mark.needs_stub("api.agent.intents.registry.get_intent")
  async def test_gives_the_year_end_step_room_to_think(self, world: World) -> None:
    step = get_intent("bokslut.step")
    assert step is not None
    await world.turn(says("ok"), intent=step)
    assert "thinking" not in world.requests[0]
    assert world.requests[0]["max_tokens"] == MAX_TOKENS_STANDARD


@pytest.mark.asyncio
class TestStoredTurn:
  """Beyond the TS: what a turn leaves in the database, and what the next one reads back."""

  async def test_stores_the_turn_without_thinking_and_rolls_the_thread_forward(self, world: World) -> None:
    thought = {"type": "thinking", "thinking": "t", "signature": "s"}
    asked = {"type": "tool_use", "id": "tu_1", "name": "gnubok_query_journal", "input": {"limit": 1}}
    await world.turn(
      {"content": [thought, asked], "stop_reason": "tool_use"},
      says("Saldot\n är  100 kr."),
      tools=[make_tool("gnubok_query_journal", {"balance": Decimal("100.00")})],
      persist=True,
      user_message_hidden=True,
    )
    answered = {"type": "tool_result", "tool_use_id": "tu_1", "content": '<tool_output id="tu_1">\n{"balance":100}\n</tool_output>'}
    assert await world.stored() == [
      ("user", words("hej"), True),
      ("assistant", [asked], False),
      ("tool", [answered], False),
      ("assistant", words("Saldot\n är  100 kr."), False),
    ]
    # The thinking goes back to the model within the turn.
    assert world.requests[1]["messages"][1] == {"role": "assistant", "content": [thought, asked]}
    assert world.of("tool_result") == [{"kind": "tool_result", "tool_use_id": "tu_1", "result": {"balance": 100.0}}]
    thread = (await world.session.execute(text("SELECT * FROM agent_conversations WHERE id = :c"), {"c": world.conversation_id})).one()
    assert thread.last_message_preview == "Saldot är 100 kr."

    await world.turn(says("Ja."), user_message="Säkert?", persist=True)
    replayed = world.requests[-1]["messages"]
    assert [message["role"] for message in replayed] == ["user", "assistant", "user", "assistant", "user"]
    assert replayed[2]["content"] == [answered]
    assert replayed[-1] == {"role": "user", "content": "Säkert?"}

  async def test_a_failed_model_call_keeps_the_question(self, world: World) -> None:
    with pytest.raises(AiRequestError):
      await world.turn(failure("Forbidden", 403), persist=True)
    assert await world.stored() == [("user", words("hej"), False)]

  async def test_replays_the_newest_messages_of_a_long_thread(self, world: World) -> None:
    for i in range(MAX_HISTORY_MESSAGES + 1):
      await repository.insert_message(world.session, world.conversation_id, "user", words(str(i)), hidden=False)
    await world.turn(says("ok"))
    replayed = world.requests[0]["messages"]
    assert len(replayed) == MAX_HISTORY_MESSAGES + 1
    assert replayed[0]["content"] == words("1")

  async def test_gives_the_prompt_the_companys_facts(self, world: World) -> None:
    await insert_row(world.session, "agent_profiles", company_id=world.tenant.company_id, profile_summary="Konsult")
    await world.session.execute(
      text("UPDATE company_settings SET vat_registered = true, vat_number = 'SE556000000001' WHERE company_id = :c"), {"c": world.tenant.company_id}
    )
    await world.turn(says("ok"))
    await world.turn(says("ok"), preloaded_profile_summary="Given", profile_summary_loaded=True)
    read, given = world.prompted
    assert (read.profile_summary, given.profile_summary) == ("Konsult", "Given")
    assert len(read.fiscal_years) == 1
    assert read.company_name == "Acme AB"

  async def test_stamps_what_a_tool_staged_and_shows_it_for_approval(self, world: World) -> None:
    operation_id = await pending_operation(world.session, world.tenant, None)
    staged = {"staged": True, "operation_id": operation_id, "risk_level": "low", "message": "m"}
    reasons: list[str | None] = []

    async def stage(*_args: Any) -> dict[str, Any]:
      reasons.append(current_agent_reason())
      return staged

    tool = replace(make_tool("gnubok_create_voucher", agent_reason="added"), execute=Calls(stage))
    await world.turn(calls(tool.name, amount=5, reason=" Samma som förra månaden. "), says("Klart."), tools=[tool])
    assert runs(tool) == [{"amount": 5}]
    assert reasons == ["Samma som förra månaden."]
    given = {"amount": 5, "reason": " Samma som förra månaden. "}
    assert world.of("staged_operation") == [{"kind": "staged_operation", "tool_use_id": "tu_1", "tool_name": tool.name, "params": given, "staged": staged}]
    stamped = (await world.session.execute(text("SELECT agent_metadata FROM pending_operations WHERE id = :i"), {"i": operation_id})).scalar_one()
    assert stamped == {
      "conversation_id": world.conversation_id,
      "intent_id": "general.help",
      "model": "claude-sonnet-5",
      "prompt_hash": "sha256:test",
      "atoms_loaded": ["horizontal/swedish-vat"],
    }

  async def test_a_tool_that_raises_leaves_nothing_behind_and_the_turn_goes_on(self, world: World) -> None:
    async def fail(_args: Any, _company: Any, _user: Any, session: AsyncSession, _actor: Any) -> None:
      await session.execute(text("UPDATE agent_conversations SET title = 'changed' WHERE id = :c"), {"c": world.conversation_id})
      await session.execute(text("SELECT 1 / 0"))

    tool = replace(make_tool("gnubok_query_journal"), execute=Calls(fail))
    await world.turn(calls(tool.name), says("Det gick inte."), tools=[tool], persist=True)
    (block,) = world.sent_back()
    assert block["is_error"] is True
    assert "division by zero" in block["content"]
    assert world.of("tool_result") == [{"kind": "tool_result", "tool_use_id": "tu_1", "result": {"error": block["content"]}}]
    title = (await world.session.execute(text("SELECT title FROM agent_conversations WHERE id = :c"), {"c": world.conversation_id})).scalar_one()
    assert title == "T"
    assert len(await world.stored()) == 4

  async def test_stops_a_model_that_loops(self, world: World) -> None:
    await world.turn(calls("gnubok_query_journal"), tools=[make_tool("gnubok_query_journal", {})])
    assert len(world.requests) == 12
    assert world.of("error") == [{"kind": "error", "message": "Avbröt efter 12 verktygsanrop: sannolikt en loop. Försök igen."}]

  async def test_streams_thinking_and_announces_a_call_once(self, world: World) -> None:
    async def thinks(_request: Any, _on_text: Any, on_event: Callable[[Event], None]) -> dict[str, Any]:
      on_event({"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Hm"}})
      on_event({"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "tu_1", "name": "gnubok_query_journal", "input": {}}})
      return calls("gnubok_query_journal", limit=3)

    await world.turn(thinks, says("Klart."), tools=[make_tool("gnubok_query_journal", {})])
    assert world.of("reasoning_delta") == [{"kind": "reasoning_delta", "delta": "Hm"}]
    assert world.of("tool_use") == [{"kind": "tool_use", "tool_use_id": "tu_1", "name": "gnubok_query_journal", "input": {}}]
