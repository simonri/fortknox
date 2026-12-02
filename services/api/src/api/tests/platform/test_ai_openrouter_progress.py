"""Port of src/lib/ai/__tests__/anthropic-family-progress.test.ts: the opt-in parts of generate_text (effort,
cache_prompt, on_progress) on the Claude backend, now OpenRouter.

The other suite pins that a caller who sets none of them sends the request it always sent; this one pins what each of
them adds, and nothing else. On chat completions Anthropic's output_config.effort is `verbosity`, the cache marks ride
on content parts, and a streamed turn is the same body with `stream: true` (the Messages API streamed through a
separate SDK method instead).
"""

import json
from collections.abc import Iterator
from typing import Any

import pytest
from api.ai.config import read_ai_config
from api.ai.service import ChatCompletionsService
from api.ai.types import AiProgressEvent, AiTextProgress, AiToolDef, AiToolsProgress, GenerateTextRequest
from api.settings import settings
from api.tests.platform.ai_fakes import FakeBackend, clean_ai_settings, text_completion, tool_call

USAGE = {"prompt_tokens": 10, "completion_tokens": 5}
EPHEMERAL = {"type": "ephemeral"}


@pytest.fixture(autouse=True)
def _hosted(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
  with clean_ai_settings(monkeypatch):
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "sk-or-v1-example")
    yield


@pytest.fixture
def backend() -> FakeBackend:
  return FakeBackend()


def text_turn(text: str) -> dict[str, Any]:
  return text_completion(text, usage=USAGE)


def tool_turn(preamble: str, name: str) -> dict[str, Any]:
  return text_completion(preamble or None, finish_reason="tool_calls", tool_calls=[tool_call("toolu_1", name, {"path": "/invoices"})], usage=USAGE)


async def _read_page(args: dict[str, Any]) -> Any:
  return {"texts": "[page] Ny faktura"}


READ_PAGE = AiToolDef(
  name="read_page", description="Read a page", json_schema={"type": "object", "properties": {"path": {"type": "string"}}}, execute=_read_page
)


def service(backend: FakeBackend) -> ChatCompletionsService:
  return ChatCompletionsService(read_ai_config(), backend.factory)


def texts(events: list[AiProgressEvent]) -> str:
  return "".join(e.delta for e in events if isinstance(e, AiTextProgress))


class TestWithoutTheOptInParts:
  @pytest.mark.asyncio
  async def test_sends_the_plain_request_never_the_stream(self, backend: FakeBackend) -> None:
    backend.queue(text_turn("Svar"))
    await service(backend).generate_text(GenerateTextRequest(tier="assistant", system="S", prompt="P", max_tokens=100))
    assert backend.bodies[0] == {
      "model": "anthropic/claude-sonnet-5",
      "max_tokens": 100,
      "messages": [{"role": "system", "content": "S"}, {"role": "user", "content": "P"}],
    }


class TestEffort:
  @pytest.mark.asyncio
  async def test_adds_the_effort_to_every_turn_of_a_tool_loop(self, backend: FakeBackend) -> None:
    backend.queue(tool_turn("", "read_page"), text_turn("Svar"))
    await service(backend).generate_text(GenerateTextRequest(tier="assistant", prompt="P", max_tokens=100, tools=[READ_PAGE], effort="medium"))
    assert len(backend.requests) == 2
    for body in backend.bodies:
      assert body["verbosity"] == "medium"

  @pytest.mark.asyncio
  async def test_adds_it_to_a_call_without_tools_too(self, backend: FakeBackend) -> None:
    backend.queue(text_turn("Svar"))
    await service(backend).generate_text(GenerateTextRequest(tier="assistant", prompt="P", max_tokens=100, effort="low"))
    assert backend.bodies[0]["verbosity"] == "low"


class TestCachePrompt:
  @pytest.mark.asyncio
  async def test_marks_the_system_prompt_as_one_cached_block_and_the_last_block_of_each_turn_one_mark_at_a_time(self, backend: FakeBackend) -> None:
    backend.queue(tool_turn("", "read_page"), text_turn("Svar"))
    await service(backend).generate_text(GenerateTextRequest(tier="assistant", system="S", prompt="P", max_tokens=100, tools=[READ_PAGE], cache_prompt=True))

    first = backend.bodies[0]
    assert first["messages"][0] == {"role": "system", "content": [{"type": "text", "text": "S", "cache_control": EPHEMERAL}]}
    assert first["messages"][1:] == [{"role": "user", "content": [{"type": "text", "text": "P", "cache_control": EPHEMERAL}]}]

    # The second turn: the question is no longer marked, the tool result is.
    second = backend.bodies[1]["messages"]
    assert second[1] == {"role": "user", "content": "P"}
    assert second[-1]["role"] == "tool"
    assert second[-1]["content"][-1]["cache_control"] == EPHEMERAL
    turns = second[1:]  # the system block keeps its own mark
    assert json.dumps(turns).count('"cache_control"') == 1

  @pytest.mark.asyncio
  async def test_marks_the_final_answer_request_when_the_step_budget_is_spent(self, backend: FakeBackend) -> None:
    backend.queue(tool_turn("", "read_page"), text_turn("Svar efter verktygen"))
    result = await service(backend).generate_text(
      GenerateTextRequest(tier="assistant", system="S", prompt="P", max_tokens=100, tools=[READ_PAGE], max_steps=1, cache_prompt=True)
    )
    assert result.forced_final == "step_limit"
    final = backend.bodies[1]
    assert final["tool_choice"] == "none"
    last_blocks = final["messages"][-1]["content"]
    assert last_blocks[-1]["type"] == "text"
    assert last_blocks[-1]["cache_control"] == EPHEMERAL


class TestOnProgress:
  @pytest.mark.asyncio
  async def test_streams_the_answer_text_as_it_arrives_and_returns_the_same_answer(self, backend: FakeBackend) -> None:
    backend.queue(text_turn("Under Fakturor."))
    events: list[AiProgressEvent] = []
    result = await service(backend).generate_text(GenerateTextRequest(tier="assistant", prompt="P", max_tokens=100, on_progress=events.append))
    assert backend.bodies[0]["stream"] is True
    assert result.text == "Under Fakturor."
    assert all(isinstance(e, AiTextProgress) for e in events)
    assert len(events) == 2
    assert texts(events) == "Under Fakturor."

  @pytest.mark.asyncio
  async def test_says_when_a_turn_ended_in_tool_calls_so_a_remark_before_them_is_dropped_then_streams_the_answer(self, backend: FakeBackend) -> None:
    backend.queue(tool_turn("Jag kollar sidan.", "read_page"), text_turn("Knappen heter Ny faktura."))
    events: list[AiProgressEvent] = []
    result = await service(backend).generate_text(
      GenerateTextRequest(tier="assistant", prompt="P", max_tokens=100, tools=[READ_PAGE], on_progress=events.append)
    )
    assert result.text == "Knappen heter Ny faktura."

    tools_at = next(i for i, e in enumerate(events) if isinstance(e, AiToolsProgress))
    assert events[tools_at] == AiToolsProgress(names=["read_page"])
    assert texts(events[:tools_at]) == "Jag kollar sidan."
    assert texts(events[tools_at + 1 :]) == "Knappen heter Ny faktura."
    # The streamed tool call was assembled and run: its result went back on the second turn.
    assert backend.bodies[1]["messages"][-1] == {"role": "tool", "tool_call_id": "toolu_1", "content": '{"texts":"[page] Ny faktura"}'}

  @pytest.mark.asyncio
  async def test_sends_the_streamed_request_with_the_same_body_a_plain_one_has(self, backend: FakeBackend) -> None:
    backend.queue(text_turn("Svar"))
    await service(backend).generate_text(GenerateTextRequest(tier="assistant", system="S", prompt="P", max_tokens=100, on_progress=lambda event: None))
    assert backend.bodies[0] == {
      "model": "anthropic/claude-sonnet-5",
      "max_tokens": 100,
      "messages": [{"role": "system", "content": "S"}, {"role": "user", "content": "P"}],
      "stream": True,
    }
