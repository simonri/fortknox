"""Port of src/lib/ai/__tests__/anthropic-family.test.ts: the Claude backend's REQUEST SHAPE, now on OpenRouter.

Accounted asserted the exact Anthropic Messages literals sent to Bedrock. The same requests now go to OpenRouter's
chat-completions API, so each case asserts the OpenAI-format literal that carries the same content: the cached
system block, the document part, the instruction, forced tool choice, the bounded tool loop.
"""

import asyncio
import base64
import json
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest
from api.ai.config import read_ai_config
from api.ai.errors import AiOutputError
from api.ai.service import ChatCompletionsService, document_content
from api.ai.types import (
  AiChatTurn,
  AiToolDef,
  ExtractFromDocumentRequest,
  ExtractionOk,
  ExtractionSkipped,
  GenerateStructuredRequest,
  GenerateTextRequest,
  ImageDocument,
  PdfDocument,
  StructuredSchema,
  TextDocument,
)
from api.common.abort import AbortController
from api.settings import settings
from api.tests.platform.ai_fakes import FakeBackend, clean_ai_settings, text_completion, tool_call

SYSTEM = "You extract fields."
INSTRUCTION = "Extract the fields per the schema. JSON only."


@pytest.fixture(autouse=True)
def _hosted(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
  with clean_ai_settings(monkeypatch):
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "sk-or-v1-example")
    yield


@pytest.fixture
def backend() -> FakeBackend:
  return FakeBackend()


def service(backend: FakeBackend) -> ChatCompletionsService:
  return ChatCompletionsService(read_ai_config(), backend.factory)


def extract(document: Any, **kwargs: Any) -> ExtractFromDocumentRequest:
  return ExtractFromDocumentRequest(document=document, system=SYSTEM, instruction=INSTRUCTION, max_tokens=kwargs.pop("max_tokens", 8192), **kwargs)


async def _noop(args: dict[str, Any]) -> Any:
  return None


def tool(name: str, execute: Any) -> AiToolDef:
  return AiToolDef(name=name, description="d", json_schema={"type": "object"}, execute=execute)


class TestExtractFromDocumentRequestShape:
  @pytest.mark.asyncio
  async def test_sends_a_pdf_as_the_inbox_extractor_did_cached_system_block_document_part_instruction(self, backend: FakeBackend) -> None:
    pdf = b"%PDF-1.4"
    result = await service(backend).extract_from_document(extract(PdfDocument(data=pdf, file_name="faktura.pdf")))
    assert result.ok is True
    assert len(backend.requests) == 1
    assert str(backend.requests[0].url) == "https://openrouter.ai/api/v1/chat/completions"
    assert backend.requests[0].headers["authorization"] == "Bearer sk-or-v1-example"
    assert backend.bodies[0] == {
      "model": "anthropic/claude-haiku-5.5",
      "max_tokens": 8192,
      "messages": [
        {"role": "system", "content": [{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}]},
        {
          "role": "user",
          "content": [
            {"type": "file", "file": {"filename": "faktura.pdf", "file_data": f"data:application/pdf;base64,{base64.b64encode(pdf).decode()}"}},
            {"type": "text", "text": INSTRUCTION},
          ],
        },
      ],
    }

  @pytest.mark.asyncio
  async def test_sends_an_image_as_a_base64_image_part_with_its_media_type(self, backend: FakeBackend) -> None:
    jpeg = b"JPEG"
    await service(backend).extract_from_document(extract(ImageDocument(data=jpeg, media_type="image/jpeg")))
    assert backend.bodies[0]["messages"][1]["content"] == [
      {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{base64.b64encode(jpeg).decode()}"}},
      {"type": "text", "text": INSTRUCTION},
    ]

  @pytest.mark.asyncio
  async def test_sends_converted_html_as_two_text_parts(self, backend: FakeBackend) -> None:
    text = "The document is an HTML email invoice, converted to plain text:\n\nTotal 100"
    await service(backend).extract_from_document(extract(TextDocument(text=text)))
    assert backend.bodies[0]["messages"][1]["content"] == [{"type": "text", "text": text}, {"type": "text", "text": INSTRUCTION}]

  @pytest.mark.asyncio
  async def test_returns_the_text_model_and_usage(self, backend: FakeBackend) -> None:
    result = await service(backend).extract_from_document(extract(TextDocument(text="x"), max_tokens=100))
    assert isinstance(result, ExtractionOk)
    assert (result.text, result.model) == ('{"ok":true}', "anthropic/claude-haiku-5.5")
    assert (result.usage.input_tokens, result.usage.output_tokens, result.usage.cache_creation_input_tokens, result.usage.cache_read_input_tokens) == (
      10,
      5,
      0,
      7,
    )
    assert result.truncated is False

  @pytest.mark.asyncio
  async def test_flags_a_max_tokens_stop_as_truncated(self, backend: FakeBackend) -> None:
    backend.queue(text_completion('{"lineItems":[{"description":"cut of', finish_reason="length"))
    result = await service(backend).extract_from_document(extract(TextDocument(text="x"), max_tokens=100))
    assert isinstance(result, ExtractionOk)
    assert result.truncated is True

  @pytest.mark.asyncio
  async def test_honours_the_extraction_tier_override(self, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AI_EXTRACTION_MODEL", "claude-sonnet-4-6")
    await service(backend).extract_from_document(extract(TextDocument(text="x"), max_tokens=1))
    assert backend.bodies[0]["model"] == "anthropic/claude-sonnet-4-6"

  @pytest.mark.asyncio
  async def test_reads_with_the_cheap_tier_when_the_caller_asks_for_it(self, backend: FakeBackend) -> None:
    await service(backend).extract_from_document(extract(TextDocument(text="x"), max_tokens=1, tier="cheap"))
    assert backend.bodies[0]["model"] == "anthropic/claude-haiku-5.5"

  @pytest.mark.asyncio
  async def test_skips_without_a_call_when_the_deployment_has_no_credentials(self, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "")
    result = await service(backend).extract_from_document(extract(TextDocument(text="x"), max_tokens=1))
    assert result == ExtractionSkipped(skipped="ai_unconfigured")
    assert backend.requests == []


class TestGenerateTextAndStructured:
  @pytest.mark.asyncio
  async def test_generate_text_sends_a_plain_user_message_with_an_optional_system_string(self, backend: FakeBackend) -> None:
    result = await service(backend).generate_text(GenerateTextRequest(tier="assistant", system="S", prompt="Hej", max_tokens=50))
    assert backend.bodies[0] == {
      "model": "anthropic/claude-sonnet-5",
      "max_tokens": 50,
      "messages": [{"role": "system", "content": "S"}, {"role": "user", "content": "Hej"}],
    }
    assert result.text == '{"ok":true}'

  @pytest.mark.asyncio
  async def test_generate_text_sends_earlier_turns_as_real_message_turns_before_the_prompt(self, backend: FakeBackend) -> None:
    await service(backend).generate_text(
      GenerateTextRequest(
        tier="assistant",
        system="S",
        prompt="Och förra månaden?",
        max_tokens=50,
        history=[AiChatTurn("user", "Vad är min största utgift?"), AiChatTurn("assistant", "12 345 kr på 5010.")],
      )
    )
    assert backend.bodies[0]["messages"][1:] == [
      {"role": "user", "content": "Vad är min största utgift?"},
      {"role": "assistant", "content": "12 345 kr på 5010."},
      {"role": "user", "content": "Och förra månaden?"},
    ]

  @pytest.mark.asyncio
  async def test_generate_text_with_an_empty_history_is_byte_identical_to_the_single_turn_call(self, backend: FakeBackend) -> None:
    svc = service(backend)
    await svc.generate_text(GenerateTextRequest(tier="assistant", system="S", prompt="Hej", max_tokens=50, history=[]))
    await svc.generate_text(GenerateTextRequest(tier="assistant", system="S", prompt="Hej", max_tokens=50))
    assert backend.requests[0].content == backend.requests[1].content

  @pytest.mark.asyncio
  async def test_generate_structured_forces_one_named_tool_and_returns_its_input(self, backend: FakeBackend) -> None:
    backend.queue(
      text_completion(
        None, finish_reason="tool_calls", tool_calls=[tool_call("t1", "verdict", {"paired": True})], usage={"prompt_tokens": 1, "completion_tokens": 1}
      )
    )
    schema = {"type": "object", "properties": {"paired": {"type": "boolean"}}, "required": ["paired"]}
    result = await service(backend).generate_structured(
      GenerateStructuredRequest(tier="heavy", prompt="Decide", max_tokens=200, schema=StructuredSchema(name="verdict", description="d", json_schema=schema))
    )
    assert backend.bodies[0] == {
      "model": "anthropic/claude-sonnet-5",
      "max_tokens": 200,
      "messages": [{"role": "user", "content": "Decide"}],
      "tools": [{"type": "function", "function": {"name": "verdict", "description": "d", "parameters": schema}}],
      "tool_choice": {"type": "function", "function": {"name": "verdict"}},
    }
    assert result.value == {"paired": True}

  @pytest.mark.asyncio
  async def test_generate_structured_raises_when_the_model_ignored_the_forced_tool(self, backend: FakeBackend) -> None:
    backend.queue(text_completion("nope", usage={}))
    with pytest.raises(AiOutputError, match="forced tool"):
      await service(backend).generate_structured(
        GenerateStructuredRequest(tier="assistant", prompt="x", max_tokens=10, schema=StructuredSchema(name="v", json_schema={}))
      )


class TestDocumentContent:
  def test_is_a_pure_function_of_the_document_and_instruction(self) -> None:
    assert document_content(TextDocument(text="a"), "b") == [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]


class TestGenerateTextReadOnlyToolLoop:
  @pytest.mark.asyncio
  async def test_calls_a_tool_feeds_the_json_result_back_and_returns_the_final_answer_with_summed_usage(self, backend: FakeBackend) -> None:
    calls: list[dict[str, Any]] = []

    async def execute(args: dict[str, Any]) -> Any:
      calls.append(args)
      return {"largest": "5010", "amount": 12345}

    backend.queue(
      text_completion(
        "Kollar.",
        finish_reason="tool_calls",
        tool_calls=[tool_call("tu_1", "gnubok_get_income_statement", {"period": "2026-07"})],
        usage={"prompt_tokens": 10, "completion_tokens": 5},
      ),
      text_completion("Din största utgift är 12 345 kr (konto 5010).", usage={"prompt_tokens": 20, "completion_tokens": 8}),
    )
    result = await service(backend).generate_text(
      GenerateTextRequest(
        tier="assistant", system="S", prompt="Vad är min största utgift?", max_tokens=500, tools=[tool("gnubok_get_income_statement", execute)], max_steps=4
      )
    )

    assert calls == [{"period": "2026-07"}]
    assert result.text == "Din största utgift är 12 345 kr (konto 5010)."
    assert len(backend.requests) == 2
    assert backend.bodies[0]["tools"][0]["function"]["name"] == "gnubok_get_income_statement"
    second = backend.bodies[1]["messages"]
    assert len(second) == 4  # system, user, assistant(tool call), tool result
    assert second[2]["tool_calls"][0]["id"] == "tu_1"
    assert second[3]["role"] == "tool"
    assert second[3]["tool_call_id"] == "tu_1"
    assert json.loads(second[3]["content"]) == {"largest": "5010", "amount": 12345}
    assert result.usage.input_tokens == 30
    assert result.usage.output_tokens == 13

  @pytest.mark.asyncio
  async def test_keeps_the_earlier_turns_in_front_of_the_tool_loop(self, backend: FakeBackend) -> None:
    backend.queue(text_completion("Svar.", usage={"prompt_tokens": 1, "completion_tokens": 1}))

    async def execute(args: dict[str, Any]) -> Any:
      return None

    await service(backend).generate_text(
      GenerateTextRequest(
        tier="assistant",
        prompt="Och förra månaden?",
        max_tokens=50,
        history=[AiChatTurn("user", "Vad är min största utgift?"), AiChatTurn("assistant", "12 345 kr på 5010.")],
        tools=[tool("t", execute)],
      )
    )
    messages = backend.bodies[0]["messages"]
    assert len(messages) == 3
    assert messages[0] == {"role": "user", "content": "Vad är min största utgift?"}
    assert messages[2] == {"role": "user", "content": "Och förra månaden?"}

  @pytest.mark.asyncio
  async def test_surfaces_a_tool_failure_as_an_error_result_rather_than_raising(self, backend: FakeBackend) -> None:
    async def execute(args: dict[str, Any]) -> Any:
      raise RuntimeError("report timeout")

    backend.queue(
      text_completion(
        None, finish_reason="tool_calls", tool_calls=[tool_call("tu", "gnubok_get_vat_report", {})], usage={"prompt_tokens": 1, "completion_tokens": 1}
      ),
      text_completion("Kunde inte hämta momsrapporten just nu.", usage={"prompt_tokens": 1, "completion_tokens": 1}),
    )
    result = await service(backend).generate_text(
      GenerateTextRequest(tier="assistant", prompt="Momsen?", max_tokens=100, tools=[AiToolDef("gnubok_get_vat_report", "d", {}, execute)])
    )
    tool_result = backend.bodies[1]["messages"][2]
    # Chat completions has no is_error flag: the error travels in the tool message itself.
    assert "report timeout" in json.loads(tool_result["content"])["error"]
    assert result.text == "Kunde inte hämta momsrapporten just nu."

  @pytest.mark.asyncio
  async def test_keeps_an_empty_tool_error_message_empty_as_err_message_did(self, backend: FakeBackend) -> None:
    async def execute(args: dict[str, Any]) -> Any:
      raise RuntimeError()

    backend.queue(
      text_completion(None, finish_reason="tool_calls", tool_calls=[tool_call("tu", "t", {})], usage={"prompt_tokens": 1, "completion_tokens": 1}),
      text_completion("ok", usage={"prompt_tokens": 1, "completion_tokens": 1}),
    )
    await service(backend).generate_text(GenerateTextRequest(tier="assistant", prompt="x", max_tokens=10, tools=[tool("t", execute)]))
    assert json.loads(backend.bodies[1]["messages"][2]["content"]) == {"error": ""}

  @pytest.mark.asyncio
  async def test_feeds_back_money_and_dates_as_json_stringify_saw_them(self, backend: FakeBackend) -> None:
    async def execute(args: dict[str, Any]) -> Any:
      return {"amount": Decimal("12345.50"), "period_end": date(2026, 7, 31)}

    backend.queue(
      text_completion(None, finish_reason="tool_calls", tool_calls=[tool_call("tu", "t", {})], usage={"prompt_tokens": 1, "completion_tokens": 1}),
      text_completion("Ok.", usage={"prompt_tokens": 1, "completion_tokens": 1}),
    )
    await service(backend).generate_text(GenerateTextRequest(tier="assistant", prompt="x", max_tokens=10, tools=[tool("t", execute)]))
    assert backend.bodies[1]["messages"][2]["content"] == '{"amount":12345.5,"period_end":"2026-07-31"}'

  @pytest.mark.asyncio
  async def test_answers_an_unknown_tool_with_the_swedish_refusal(self, backend: FakeBackend) -> None:
    async def execute(args: dict[str, Any]) -> Any:
      return {}

    backend.queue(
      text_completion(None, finish_reason="tool_calls", tool_calls=[tool_call("tu", "gnubok_delete_everything", {})]),
      text_completion("Ok."),
    )
    await service(backend).generate_text(GenerateTextRequest(tier="assistant", prompt="x", max_tokens=10, tools=[tool("t", execute)]))
    assert json.loads(backend.bodies[1]["messages"][2]["content"]) == {"error": "Verktyget gnubok_delete_everything är inte tillgängligt."}

  @pytest.mark.asyncio
  async def test_forces_a_final_no_more_tools_answer_when_the_step_budget_is_exhausted(self, backend: FakeBackend) -> None:
    async def execute(args: dict[str, Any]) -> Any:
      return {"ok": True}

    asking = text_completion(None, finish_reason="tool_calls", tool_calls=[tool_call("tu", "t", {})], usage={"prompt_tokens": 1, "completion_tokens": 1})
    backend.queue(asking, asking, text_completion("Sammanfattning utan fler verktygsanrop.", usage={"prompt_tokens": 1, "completion_tokens": 1}))
    result = await service(backend).generate_text(GenerateTextRequest(tier="assistant", prompt="x", max_tokens=100, tools=[tool("t", execute)], max_steps=2))
    # 2 loop turns + 1 forced final. The final call KEEPS the tools declared (the transcript replays tool calls the
    # API must resolve) and forbids further calls with tool_choice none.
    assert len(backend.requests) == 3
    assert len(backend.bodies[2]["tools"]) == 1
    assert backend.bodies[2]["tools"][0]["function"]["name"] == "t"
    assert backend.bodies[2]["tool_choice"] == "none"
    assert result.text == "Sammanfattning utan fler verktygsanrop."

  @pytest.mark.asyncio
  async def test_bounds_an_oversized_tool_result_before_feeding_it_back(self, backend: FakeBackend) -> None:
    big = "x" * 120_000

    async def execute(args: dict[str, Any]) -> Any:
      return {"text": big}

    backend.queue(
      text_completion(None, finish_reason="tool_calls", tool_calls=[tool_call("tu", "gnubok_get_document_content", {})]),
      text_completion("Sammanfattat."),
    )
    await service(backend).generate_text(
      GenerateTextRequest(tier="assistant", prompt="x", max_tokens=100, tools=[tool("gnubok_get_document_content", execute)])
    )
    content = backend.bodies[1]["messages"][2]["content"]
    assert len(content) < 40_400
    assert "[avkortat: resultatet var" in content

  # B04 (seen 2026-10-17..23): Claude Sonnet 5 thinks adaptively, and max_tokens covers thinking and answer together.
  # A turn that spent its whole budget thinking came back without text, and the loop returned '' as the answer
  # ("Assistenten gav inget svar"). On chat completions such a turn is finish_reason 'length' with no content.
  @staticmethod
  def thinking_only(finish_reason: str) -> dict[str, Any]:
    return text_completion(None, finish_reason=finish_reason, usage={"prompt_tokens": 5, "completion_tokens": 100})

  @staticmethod
  def answered(text: str, finish_reason: str = "stop") -> dict[str, Any]:
    return text_completion(text, finish_reason=finish_reason, usage={"prompt_tokens": 1, "completion_tokens": 1})

  @pytest.mark.asyncio
  async def test_forced_final_is_told_to_answer_on_its_own_user_turn_after_the_tool_results(self, backend: FakeBackend) -> None:
    async def execute(args: dict[str, Any]) -> Any:
      return {"ok": True}

    asking = text_completion(None, finish_reason="tool_calls", tool_calls=[tool_call("tu", "t", {})], usage={"prompt_tokens": 1, "completion_tokens": 1})
    backend.queue(asking, asking, self.answered("Sammanfattning utan fler verktygsanrop."))
    result = await service(backend).generate_text(GenerateTextRequest(tier="assistant", prompt="x", max_tokens=100, tools=[tool("t", execute)], max_steps=2))
    assert result.forced_final == "step_limit"
    # The forced turn is TOLD to answer. Chat completions keeps each tool result a message of its own, so the request
    # follows them as the closing user turn.
    final_messages = backend.bodies[2]["messages"]
    assert final_messages[-2]["role"] == "tool"
    assert final_messages[-1]["role"] == "user"
    assert final_messages[-1]["content"][-1]["type"] == "text"
    assert "Do not call any more tools" in final_messages[-1]["content"][-1]["text"]

  @pytest.mark.asyncio
  async def test_asks_for_the_answer_in_a_final_no_tools_turn_when_a_turn_spends_max_tokens_on_thinking(self, backend: FakeBackend) -> None:
    backend.queue(self.thinking_only("length"), self.answered("Ditt resultat i juli är 12 000 kr."))
    result = await service(backend).generate_text(GenerateTextRequest(tier="assistant", prompt="Hur gick juli?", max_tokens=100, tools=[tool("t", _noop)]))
    assert result.text == "Ditt resultat i juli är 12 000 kr."
    assert result.forced_final == "no_text"
    assert result.truncated is None
    assert len(backend.requests) == 2
    final = backend.bodies[1]
    assert final["tool_choice"] == "none"
    # The empty turn is dropped, not replayed: the question and the answer request share the one user turn.
    assert len(final["messages"]) == 1
    assert final["messages"][0]["role"] == "user"
    assert final["messages"][0]["content"][0] == {"type": "text", "text": "Hur gick juli?"}
    assert "Answer the question now" in final["messages"][0]["content"][1]["text"]
    # Usage is summed over both turns, the dropped one included.
    assert result.usage.output_tokens == 101

  @pytest.mark.asyncio
  async def test_asks_for_the_answer_when_the_model_ends_its_turn_with_no_text_after_a_tool_result(self, backend: FakeBackend) -> None:
    calls: list[dict[str, Any]] = []

    async def execute(args: dict[str, Any]) -> Any:
      calls.append(args)
      return {"ok": True}

    backend.queue(
      text_completion(None, finish_reason="tool_calls", tool_calls=[tool_call("tu_1", "t", {})], usage={"prompt_tokens": 1, "completion_tokens": 1}),
      self.thinking_only("stop"),
      self.answered("Svaret."),
    )
    result = await service(backend).generate_text(GenerateTextRequest(tier="assistant", prompt="x", max_tokens=100, tools=[tool("t", execute)]))
    assert len(calls) == 1
    assert result.text == "Svaret."
    assert result.forced_final == "no_text"
    assert len(backend.requests) == 3
    # user, assistant(tool call), tool result, user(answer request)
    assert [m["role"] for m in backend.bodies[2]["messages"]] == ["user", "assistant", "tool", "user"]

  @pytest.mark.asyncio
  async def test_never_runs_a_tool_call_cut_off_at_max_tokens_nor_returns_its_preamble(self, backend: FakeBackend) -> None:
    calls: list[dict[str, Any]] = []

    async def execute(args: dict[str, Any]) -> Any:
      calls.append(args)

    cut = {"id": "tu_cut", "type": "function", "function": {"name": "t", "arguments": '{"from": "2026-0'}}
    backend.queue(
      text_completion("Jag hämtar huvudboken.", finish_reason="length", tool_calls=[cut], usage={"prompt_tokens": 1, "completion_tokens": 100}),
      self.answered("Utan huvudboken kan jag säga detta."),
    )
    result = await service(backend).generate_text(GenerateTextRequest(tier="assistant", prompt="x", max_tokens=100, tools=[tool("t", execute)]))
    assert calls == []
    assert result.text == "Utan huvudboken kan jag säga detta."
    assert result.forced_final == "no_text"
    # The cut-off tool call is never replayed (it has no result).
    assert "tu_cut" not in json.dumps(backend.bodies[1]["messages"])

  @pytest.mark.asyncio
  async def test_returns_a_text_answer_cut_off_at_max_tokens_as_truncated_without_another_turn(self, backend: FakeBackend) -> None:
    backend.queue(text_completion("Här är de tio största posterna: 1. ...", finish_reason="length", native_finish_reason="max_tokens"))
    result = await service(backend).generate_text(GenerateTextRequest(tier="assistant", prompt="x", max_tokens=100, tools=[tool("t", _noop)]))
    assert result.text == "Här är de tio största posterna: 1. ..."
    assert result.truncated is True
    assert result.stop_reason == "max_tokens"
    assert result.forced_final is None
    assert len(backend.requests) == 1

  @pytest.mark.asyncio
  async def test_takes_a_refusal_as_the_answer_and_never_re_asks_around_it(self, backend: FakeBackend) -> None:
    backend.queue(text_completion(None, finish_reason="content_filter", native_finish_reason="refusal"))
    result = await service(backend).generate_text(GenerateTextRequest(tier="assistant", prompt="x", max_tokens=100, tools=[tool("t", _noop)]))
    assert result.text == ""
    assert result.stop_reason == "refusal"
    assert len(backend.requests) == 1

  @pytest.mark.asyncio
  async def test_returns_empty_text_flagged_truncated_when_the_final_answer_turn_also_spends_max_tokens(self, backend: FakeBackend) -> None:
    backend.queue(self.thinking_only("length"), self.thinking_only("length"))
    result = await service(backend).generate_text(GenerateTextRequest(tier="assistant", prompt="x", max_tokens=100, tools=[tool("t", _noop)]))
    # One final turn only; the service does not invent text. Callers treat '' as a typed failure.
    assert result.text == ""
    assert result.truncated is True
    assert result.forced_final == "no_text"
    assert len(backend.requests) == 2


class TestGenerateTextWithoutToolsReportsHowTheTurnEnded:
  @pytest.mark.asyncio
  async def test_flags_a_max_tokens_stop_as_truncated(self, backend: FakeBackend) -> None:
    backend.queue(text_completion("Halvt svar", finish_reason="length", native_finish_reason="max_tokens"))
    result = await service(backend).generate_text(GenerateTextRequest(tier="assistant", prompt="x", max_tokens=50))
    assert result.truncated is True
    assert result.stop_reason == "max_tokens"


class HangingBackend:
  """A backend whose request never answers: it ends only when the caller abandons it."""

  def __init__(self) -> None:
    self.bodies: list[dict[str, Any]] = []
    self.started = asyncio.Event()

  async def handler(self, request: httpx.Request) -> httpx.Response:
    self.bodies.append(json.loads(request.content))
    self.started.set()
    await asyncio.Event().wait()
    raise AssertionError("unreachable")

  def factory(self, base_url: str, headers: dict[str, str]) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=base_url, headers=headers, transport=httpx.MockTransport(self.handler))


async def aborted_mid_request(hanging: HangingBackend, call: Any, controller: AbortController) -> BaseException:
  task = asyncio.ensure_future(call)
  await hanging.started.wait()
  controller.abort()
  with pytest.raises(BaseException) as info:
    await task
  return info.value


class TestSignals:
  """Accounted handed a caller's signal to the SDK as the request option ({ signal }), never as a body field. Here it
  aborts the request in flight and never reaches the body."""

  @pytest.mark.asyncio
  async def test_extract_hands_a_callers_signal_to_the_request_and_sends_none_without_one(self, backend: FakeBackend) -> None:
    hanging = HangingBackend()
    deadline = AbortController()
    svc = ChatCompletionsService(read_ai_config(), hanging.factory)
    error = await aborted_mid_request(hanging, svc.extract_from_document(extract(TextDocument(text="x"), max_tokens=1, signal=deadline.signal)), deadline)
    assert error is deadline.signal.reason
    assert "signal" not in hanging.bodies[0]

    await service(backend).extract_from_document(extract(TextDocument(text="x"), max_tokens=1))
    assert "signal" not in backend.bodies[0]

  @pytest.mark.asyncio
  async def test_generate_structured_and_generate_text_hand_a_signal_to_the_request_never_in_the_body(self) -> None:
    hanging = HangingBackend()
    svc = ChatCompletionsService(read_ai_config(), hanging.factory)
    limit = AbortController()
    structured = svc.generate_structured(
      GenerateStructuredRequest(tier="cheap", prompt="p", max_tokens=1, schema=StructuredSchema(name="pick", json_schema={}), signal=limit.signal)
    )
    assert await aborted_mid_request(hanging, structured, limit) is limit.signal.reason
    hanging.started.clear()
    limit = AbortController()
    text = svc.generate_text(GenerateTextRequest(tier="cheap", prompt="p", max_tokens=1, signal=limit.signal))
    assert await aborted_mid_request(hanging, text, limit) is limit.signal.reason
    for body in hanging.bodies:
      assert "signal" not in body


class TestStructuredStrictAndRefusal:
  @pytest.mark.asyncio
  async def test_marks_the_tool_strict_only_when_the_caller_asks_so_every_other_request_stays_byte_identical(self, backend: FakeBackend) -> None:
    schema = {"type": "object", "additionalProperties": False, "properties": {"kind": {"type": "string", "enum": ["a", "b"]}}, "required": ["kind"]}
    answer = text_completion(None, finish_reason="tool_calls", tool_calls=[tool_call("t1", "pick", {"kind": "a"})], usage={})
    backend.queue(answer)
    svc = service(backend)
    await svc.generate_structured(
      GenerateStructuredRequest(tier="cheap", prompt="Pick", max_tokens=50, schema=StructuredSchema(name="pick", json_schema=schema, strict=True))
    )
    assert backend.bodies[0]["tools"] == [{"type": "function", "function": {"name": "pick", "parameters": schema, "strict": True}}]
    assert backend.bodies[0]["tool_choice"] == {"type": "function", "function": {"name": "pick"}}

    await svc.generate_structured(
      GenerateStructuredRequest(tier="cheap", prompt="Pick", max_tokens=50, schema=StructuredSchema(name="pick", json_schema=schema, strict=False))
    )
    assert backend.bodies[1]["tools"] == [{"type": "function", "function": {"name": "pick", "parameters": schema}}]

  @pytest.mark.asyncio
  async def test_names_a_refusal_in_its_error_so_a_declined_request_is_not_read_as_a_cut_off_one(self, backend: FakeBackend) -> None:
    backend.queue(text_completion(None, finish_reason="content_filter", native_finish_reason="refusal", usage={}))
    with pytest.raises(AiOutputError, match=r"stop_reason: refusal"):
      await service(backend).generate_structured(
        GenerateStructuredRequest(tier="cheap", prompt="x", max_tokens=10, schema=StructuredSchema(name="v", json_schema={}))
      )
