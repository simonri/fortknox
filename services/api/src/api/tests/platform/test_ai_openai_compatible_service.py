"""Port of src/lib/ai/__tests__/openai-compatible.test.ts: the BYO endpoint path. Accounted ran the AI SDK against a
mock model and asserted the prompt it put on the wire; here the wire request itself is recorded."""

import base64
from collections.abc import Iterator
from typing import Any

import pytest
from api.ai import rasterize_pdf as rasterize_module
from api.ai import service as service_module
from api.ai.config import read_ai_config
from api.ai.errors import NoObjectGeneratedError, NoOutputGeneratedError
from api.ai.rasterize_pdf import RasterizedPdf, RasterizeFailed
from api.ai.service import ChatCompletionsService
from api.ai.types import (
  AiCapabilities,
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
from api.settings import settings
from api.tests.platform.ai_fakes import FakeBackend, clean_ai_settings, text_completion, tool_call

SYSTEM = "You extract fields."
INSTRUCTION = "Extract the fields per the schema. JSON only."


@pytest.fixture(autouse=True)
def _byo(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
  with clean_ai_settings(monkeypatch):
    monkeypatch.setattr(settings, "AI_BASE_URL", "https://api.berget.ai/v1")
    monkeypatch.setattr(settings, "AI_API_KEY", "sk-berget-example")
    monkeypatch.setattr(settings, "AI_MODEL", "google/gemma-4-31B-it")
    yield


@pytest.fixture
def backend() -> FakeBackend:
  backend = FakeBackend()
  backend.queue(text_completion('{"supplier":"x"}', usage={"prompt_tokens": 42, "completion_tokens": 7, "prompt_tokens_details": {"cached_tokens": 2}}))
  return backend


@pytest.fixture
def rasterize(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  calls: list[Any] = []
  result: list[Any] = [RasterizedPdf(pages=[b"p1", b"p2"], page_count=2)]

  async def fake(pdf: bytes, *, max_pages: float, **_: Any) -> Any:
    calls.append((pdf, max_pages))
    return result[0]

  monkeypatch.setattr(service_module, "rasterize_pdf", fake)
  calls.append(result)  # calls[0] is the result holder a test can swap
  return calls


def service(backend: FakeBackend) -> ChatCompletionsService:
  return ChatCompletionsService(read_ai_config(), backend.factory)


def extract(document: Any, max_tokens: int = 100) -> ExtractFromDocumentRequest:
  return ExtractFromDocumentRequest(document=document, system=SYSTEM, instruction=INSTRUCTION, max_tokens=max_tokens)


class TestOpenAiCompatibleService:
  @pytest.mark.asyncio
  async def test_builds_the_client_from_ai_base_url_and_ai_api_key(self, backend: FakeBackend) -> None:
    await service(backend).generate_text(GenerateTextRequest(tier="assistant", prompt="Hej", max_tokens=5))
    request = backend.requests[0]
    assert str(request.url) == "https://api.berget.ai/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer sk-berget-example"
    assert "response_format" not in backend.bodies[0]

  def test_reports_capabilities_from_the_config(self, backend: FakeBackend) -> None:
    svc = service(backend)
    assert svc.capabilities == AiCapabilities(pdf_native=False, image_input=True, tool_use=True, forced_tool_choice=False, strict_json_schema=False)
    assert svc.model_for("extraction") == "google/gemma-4-31B-it"

  @pytest.mark.asyncio
  async def test_generate_text_sends_system_and_prompt_and_maps_usage(self, backend: FakeBackend) -> None:
    result = await service(backend).generate_text(GenerateTextRequest(tier="assistant", system="S", prompt="Hej", max_tokens=50))
    messages = backend.bodies[0]["messages"]
    assert messages[0] == {"role": "system", "content": "S"}
    assert messages[1]["role"] == "user"
    assert backend.bodies[0]["max_tokens"] == 50
    assert result.text == '{"supplier":"x"}'
    assert result.model == "google/gemma-4-31B-it"
    assert (result.usage.input_tokens, result.usage.output_tokens, result.usage.cache_creation_input_tokens, result.usage.cache_read_input_tokens) == (
      42,
      7,
      None,
      2,
    )

  @pytest.mark.asyncio
  async def test_generate_text_sends_earlier_turns_as_message_turns_before_the_prompt(self, backend: FakeBackend) -> None:
    await service(backend).generate_text(
      GenerateTextRequest(
        tier="assistant",
        system="S",
        prompt="Och förra månaden?",
        max_tokens=50,
        history=[AiChatTurn("user", "Vad är min största utgift?"), AiChatTurn("assistant", "12 345 kr på 5010.")],
      )
    )
    messages = backend.bodies[0]["messages"]
    assert [m["role"] for m in messages] == ["system", "user", "assistant", "user"]
    assert messages[1]["content"] == "Vad är min största utgift?"
    assert messages[2]["content"] == "12 345 kr på 5010."
    assert messages[3]["content"] == "Och förra månaden?"

  @pytest.mark.asyncio
  async def test_generate_text_forwards_read_only_tools_to_the_model_when_provided(self, backend: FakeBackend) -> None:
    async def execute(args: dict[str, Any]) -> Any:
      return {"ok": True}

    await service(backend).generate_text(
      GenerateTextRequest(
        tier="assistant",
        prompt="Vad är min största utgift?",
        max_tokens=50,
        tools=[AiToolDef("gnubok_get_income_statement", "d", {"type": "object"}, execute)],
        max_steps=4,
      )
    )
    tools = backend.bodies[0]["tools"]
    assert any(t["function"]["name"] == "gnubok_get_income_statement" for t in tools)

  @pytest.mark.asyncio
  async def test_generate_text_attaches_no_tools_when_none_are_provided(self, backend: FakeBackend) -> None:
    await service(backend).generate_text(GenerateTextRequest(tier="assistant", prompt="Hej", max_tokens=50))
    assert "tools" not in backend.bodies[0]

  @pytest.mark.asyncio
  async def test_extract_sends_an_image_as_an_image_part_followed_by_the_instruction(self, backend: FakeBackend) -> None:
    result = await service(backend).extract_from_document(extract(ImageDocument(data=b"JPEG", media_type="image/jpeg"), 8192))
    assert result.ok is True
    messages = backend.bodies[0]["messages"]
    assert messages[0] == {"role": "system", "content": SYSTEM}
    user = messages[1]["content"]
    assert user[0] == {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{base64.b64encode(b'JPEG').decode()}"}}
    assert user[1] == {"type": "text", "text": INSTRUCTION}

  @pytest.mark.asyncio
  async def test_extract_sends_plain_text_as_two_text_parts(self, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AI_VISION", "false")
    result = await service(backend).extract_from_document(extract(TextDocument(text="Total 100")))
    assert result.ok is True
    assert backend.bodies[0]["messages"][1]["content"] == [{"type": "text", "text": "Total 100"}, {"type": "text", "text": INSTRUCTION}]

  @pytest.mark.asyncio
  async def test_rasterizes_pdfs_by_default_and_sends_one_image_part_per_page(self, backend: FakeBackend, rasterize: list[Any]) -> None:
    result = await service(backend).extract_from_document(extract(PdfDocument(data=b"%PDF", file_name="f.pdf")))
    assert rasterize[1] == (b"%PDF", 4)
    assert isinstance(result, ExtractionOk)
    assert result.pages_rasterized == 2
    user = backend.bodies[0]["messages"][1]["content"]
    assert [p["type"] for p in user] == ["image_url", "image_url", "text"]
    assert user[0]["image_url"]["url"].startswith("data:image/png;base64,")

  @pytest.mark.asyncio
  async def test_sends_the_pdf_as_a_native_file_part_when_ai_pdf_mode_is_native(
    self, backend: FakeBackend, rasterize: list[Any], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "AI_PDF_MODE", "native")
    await service(backend).extract_from_document(extract(PdfDocument(data=b"%PDF", file_name="f.pdf")))
    assert len(rasterize) == 1  # only the result holder: not called
    user = backend.bodies[0]["messages"][1]["content"]
    assert user[0]["type"] == "file"
    assert user[0]["file"]["filename"] == "f.pdf"
    assert user[0]["file"]["file_data"].startswith("data:application/pdf;base64,")

  @pytest.mark.asyncio
  async def test_skips_images_and_pdfs_when_ai_vision_is_false(self, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AI_VISION", "false")
    svc = service(backend)
    image = await svc.extract_from_document(extract(ImageDocument(data=b"x", media_type="image/png"), 1))
    pdf = await svc.extract_from_document(extract(PdfDocument(data=b"%PDF"), 1))
    assert image == ExtractionSkipped(skipped="ai_no_vision")
    assert pdf == ExtractionSkipped(skipped="ai_no_vision")
    assert backend.requests == []

  @pytest.mark.asyncio
  async def test_skips_with_pdf_rasterizer_missing_when_poppler_is_not_installed(self, backend: FakeBackend, rasterize: list[Any]) -> None:
    rasterize[0][0] = RasterizeFailed(reason="rasterizer_missing")
    result = await service(backend).extract_from_document(extract(PdfDocument(data=b"%PDF"), 1))
    assert result == ExtractionSkipped(skipped="pdf_rasterizer_missing")
    assert backend.requests == []

  @pytest.mark.asyncio
  async def test_skips_with_ai_unconfigured_when_the_model_is_missing(self, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AI_MODEL", "")
    result = await service(backend).extract_from_document(extract(TextDocument(text="x"), 1))
    assert result == ExtractionSkipped(skipped="ai_unconfigured")

  @pytest.mark.asyncio
  async def test_generate_structured_without_strict_json_embeds_the_schema_and_parses_the_first_json_object(self, backend: FakeBackend) -> None:
    backend.queue(text_completion('Here you go:\n```json\n{"paired": true}\n```'))
    result = await service(backend).generate_structured(
      GenerateStructuredRequest(
        tier="heavy", prompt="Decide", max_tokens=100, schema=StructuredSchema(name="verdict", description="pairing verdict", json_schema={"type": "object"})
      )
    )
    assert result.value == {"paired": True}
    system = backend.bodies[0]["messages"][0]["content"]
    assert "JSON Schema" in system
    assert "pairing verdict" in system

  @pytest.mark.asyncio
  async def test_turns_on_structured_outputs_when_ai_strict_json_is_true(self, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AI_STRICT_JSON", "true")
    backend.queue(text_completion('{"paired": true}'))
    svc = service(backend)
    assert svc.capabilities.strict_json_schema is True
    result = await svc.generate_structured(
      GenerateStructuredRequest(tier="heavy", prompt="Decide", max_tokens=100, schema=StructuredSchema(name="verdict", json_schema={"type": "object"}))
    )
    # Output.object({ schema }) has no name: @ai-sdk/openai-compatible 2.0.69 sends `responseFormat.name ?? "response"`.
    assert backend.bodies[0]["response_format"] == {"type": "json_schema", "json_schema": {"name": "response", "schema": {"type": "object"}, "strict": True}}
    assert result.value == {"paired": True}


def test_rasterize_module_is_the_one_the_service_uses() -> None:
  assert service_module.rasterize_pdf is rasterize_module.rasterize_pdf


# ── The AI SDK tool loop (generateText + stopWhen: stepCountIs(maxSteps)) ──────────────────────────────────────────
# Not cases of openai-compatible.test.ts (it mocked the SDK): these pin the SDK behaviour the replaced file relied on,
# read from ai 6.0.259 / @ai-sdk/openai-compatible 2.0.69 (the versions Accounted pinned).


def tools_request(execute: Any, max_steps: int = 2, name: str = "report") -> GenerateTextRequest:
  return GenerateTextRequest(
    tier="assistant", prompt="Hur går det?", max_tokens=50, tools=[AiToolDef(name, "d", {"type": "object"}, execute)], max_steps=max_steps
  )


class TestSdkToolLoop:
  @pytest.mark.asyncio
  async def test_makes_at_most_max_steps_calls_without_a_forced_final_turn(self, backend: FakeBackend) -> None:
    ran: list[Any] = []

    async def execute(args: dict[str, Any]) -> Any:
      ran.append(args)
      return {"n": len(ran)}

    backend.queue(
      text_completion(
        "tänker", finish_reason="tool_calls", tool_calls=[tool_call("c1", "report", {"y": 1})], usage={"prompt_tokens": 10, "completion_tokens": 1}
      ),
      text_completion(None, finish_reason="tool_calls", tool_calls=[tool_call("c2", "report", {"y": 2})], usage={"prompt_tokens": 20, "completion_tokens": 2}),
    )
    result = await service(backend).generate_text(tools_request(execute))
    assert len(backend.requests) == 2
    assert all("tool_choice" not in body for body in backend.bodies)
    # The last step's tools still ran (the SDK executes before it checks the stop condition).
    assert ran == [{"y": 1}, {"y": 2}]
    # The final step's text and usage, not a sum across steps.
    assert result.text == ""
    assert (result.usage.input_tokens, result.usage.output_tokens) == (20, 2)

  @pytest.mark.asyncio
  async def test_continues_on_tool_calls_whatever_the_finish_reason(self, backend: FakeBackend) -> None:
    async def execute(args: dict[str, Any]) -> Any:
      return None

    backend.queue(
      text_completion("", finish_reason="stop", tool_calls=[tool_call("c1", "report", {})]),
      text_completion("  Klart.  "),
    )
    result = await service(backend).generate_text(tools_request(execute, max_steps=4))
    assert len(backend.requests) == 2
    assert result.text == "Klart."
    second = backend.bodies[1]["messages"]
    assert second[-2] == {
      "role": "assistant",
      "content": None,
      "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "report", "arguments": "{}"}}],
    }
    assert second[-1] == {"role": "tool", "tool_call_id": "c1", "content": "null"}

  @pytest.mark.asyncio
  async def test_feeds_back_a_thrown_error_as_its_plain_message(self, backend: FakeBackend) -> None:
    async def execute(args: dict[str, Any]) -> Any:
      raise RuntimeError("Rapporten kunde inte hämtas")

    backend.queue(text_completion(None, finish_reason="tool_calls", tool_calls=[tool_call("c1", "report", {})]), text_completion("ok"))
    await service(backend).generate_text(tools_request(execute))
    assert backend.bodies[1]["messages"][-1] == {"role": "tool", "tool_call_id": "c1", "content": "Rapporten kunde inte hämtas"}

  @pytest.mark.asyncio
  async def test_an_unknown_tool_or_bad_arguments_is_an_invalid_call_fed_back_in_call_order(self, backend: FakeBackend) -> None:
    ran: list[Any] = []

    async def execute(args: dict[str, Any]) -> Any:
      ran.append(args)
      return {"ok": True}

    bad = {"id": "c2", "type": "function", "function": {"name": "report", "arguments": "{nope"}}
    backend.queue(
      text_completion("Jag kollar.", finish_reason="tool_calls", tool_calls=[tool_call("c0", "report", {"a": 1}), tool_call("c1", "missing", {"q": 1}), bad]),
      text_completion("ok"),
    )
    await service(backend).generate_text(tools_request(execute))
    assert ran == [{"a": 1}]
    messages = backend.bodies[1]["messages"]
    assert messages[-4]["content"] == "Jag kollar."
    assert [c["function"]["arguments"] for c in messages[-4]["tool_calls"]] == ['{"a":1}', '{"q":1}', "{}"]
    # toResponseMessages sorts tool results into the assistant turn's tool-call order (sortToolResultContentByToolCallOrder).
    assert [m["tool_call_id"] for m in messages[-3:]] == ["c0", "c1", "c2"]
    assert messages[-3]["content"] == '{"ok":true}'
    assert messages[-2]["content"] == "Model tried to call unavailable tool 'missing'. Available tools: report."
    assert messages[-1]["content"].startswith("Invalid input for tool report: JSON parsing failed: Text: {nope.\nError message: ")

  @pytest.mark.asyncio
  async def test_feeds_a_large_result_back_whole(self, backend: FakeBackend) -> None:
    async def execute(args: dict[str, Any]) -> Any:
      return {"rows": "x" * 50_000}

    backend.queue(text_completion(None, finish_reason="tool_calls", tool_calls=[tool_call("c1", "report", {})]), text_completion("ok"))
    await service(backend).generate_text(tools_request(execute))
    assert len(backend.bodies[1]["messages"][-1]["content"]) == len('{"rows":""}') + 50_000

  @pytest.mark.asyncio
  async def test_a_pdf_without_a_file_name_goes_as_document_pdf(self, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    # @ai-sdk/openai-compatible: `filename: part.filename ?? "document.pdf"`.
    monkeypatch.setattr(settings, "AI_PDF_MODE", "native")
    await service(backend).extract_from_document(extract(PdfDocument(data=b"%PDF")))
    assert backend.bodies[0]["messages"][1]["content"][0]["file"]["filename"] == "document.pdf"

  @pytest.mark.asyncio
  async def test_feeds_back_a_string_result_as_text_not_json(self, backend: FakeBackend) -> None:
    async def execute(args: dict[str, Any]) -> Any:
      return "Resultat: 12 345 kr"

    backend.queue(text_completion(None, finish_reason="tool_calls", tool_calls=[tool_call("c1", "report", {})]), text_completion("ok"))
    await service(backend).generate_text(tools_request(execute))
    assert backend.bodies[1]["messages"][-1]["content"] == "Resultat: 12 345 kr"

  @pytest.mark.asyncio
  async def test_arguments_nested_past_the_recursion_limit_are_an_invalid_call_not_a_crash(self, backend: FakeBackend) -> None:
    async def execute(args: dict[str, Any]) -> Any:
      raise AssertionError("not executed")

    deep = "[" * 100_000 + "]" * 100_000
    backend.queue(
      text_completion(None, finish_reason="tool_calls", tool_calls=[{"id": "c1", "type": "function", "function": {"name": "report", "arguments": deep}}]),
      text_completion("ok"),
    )
    result = await service(backend).generate_text(tools_request(execute))
    assert result.text == "ok"
    assert backend.bodies[1]["messages"][-1]["content"].startswith("Invalid input for tool report: JSON parsing failed: Text: [[[")

  @pytest.mark.asyncio
  async def test_reports_usage_as_the_sdk_converted_it(self, backend: FakeBackend) -> None:
    # convertOpenAICompatibleChatUsage: missing counts are 0 under a usage object, cache writes are never reported.
    backend.queue(text_completion("hej", usage={"prompt_tokens": 5, "prompt_tokens_details": {"cache_write_tokens": 3}}))
    usage = (await service(backend).generate_text(GenerateTextRequest(tier="assistant", prompt="Hej", max_tokens=5))).usage
    assert (usage.input_tokens, usage.output_tokens, usage.cache_creation_input_tokens, usage.cache_read_input_tokens) == (5, 0, None, 0)
    no_usage = text_completion("hej")
    del no_usage["usage"]
    backend.queue(no_usage)
    usage = (await service(backend).generate_text(GenerateTextRequest(tier="assistant", prompt="Hej", max_tokens=5))).usage
    assert (usage.input_tokens, usage.output_tokens, usage.cache_creation_input_tokens, usage.cache_read_input_tokens) == (None, None, None, None)

  @pytest.mark.asyncio
  async def test_strict_json_extraction_names_the_schema_response(self, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    # Output.object({ schema }) has no name: @ai-sdk/openai-compatible 2.0.69 sends `responseFormat.name ?? "response"`.
    monkeypatch.setattr(settings, "AI_STRICT_JSON", "true")
    monkeypatch.setattr(settings, "AI_VISION", "false")
    backend.queue(text_completion('{"total": 100}'))
    request = ExtractFromDocumentRequest(
      document=TextDocument(text="Total 100"), system=SYSTEM, instruction=INSTRUCTION, max_tokens=100, json_schema={"type": "object"}
    )
    result = await service(backend).extract_from_document(request)
    assert result.ok is True
    assert backend.bodies[0]["response_format"] == {"type": "json_schema", "json_schema": {"name": "response", "schema": {"type": "object"}, "strict": True}}

  # ai 6.0.259 generateText parses Output.object only when the last step finished with 'stop'; reading
  # result.output otherwise throws NoOutputGeneratedError, and a 'stop' text that is not JSON throws
  # NoObjectGeneratedError. In extractFromDocument JSON.stringify(result.output) runs before the truncated spread,
  # so a strict 'length' answer throws rather than coming back truncated.
  @pytest.mark.asyncio
  @pytest.mark.parametrize("finish_reason", ["length", "content_filter", "tool_calls", "other", None])
  async def test_strict_json_without_a_stop_finish_throws_no_output_generated(self, monkeypatch: pytest.MonkeyPatch, finish_reason: str | None) -> None:
    monkeypatch.setattr(settings, "AI_STRICT_JSON", "true")
    monkeypatch.setattr(settings, "AI_VISION", "false")
    structured = GenerateStructuredRequest(
      tier="heavy", prompt="Decide", max_tokens=100, schema=StructuredSchema(name="verdict", json_schema={"type": "object"})
    )
    extraction = ExtractFromDocumentRequest(
      document=TextDocument(text="Total 100"), system=SYSTEM, instruction=INSTRUCTION, max_tokens=100, json_schema={"type": "object"}
    )
    for call in (lambda svc: svc.generate_structured(structured), lambda svc: svc.extract_from_document(extraction)):
      fresh = FakeBackend()
      fresh.queue(text_completion('{"total": 100}', finish_reason=finish_reason))  # type: ignore[arg-type]
      with pytest.raises(NoOutputGeneratedError, match=r"^No output generated\.$"):
        await call(service(fresh))

  @pytest.mark.asyncio
  @pytest.mark.parametrize("text", ['{"total": 1', "Sure! Here it is.", '{"__proto__": {"x": 1}}', ""])
  async def test_strict_json_stop_with_unparseable_text_throws_no_object_generated(self, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    monkeypatch.setattr(settings, "AI_STRICT_JSON", "true")
    monkeypatch.setattr(settings, "AI_VISION", "false")
    structured = GenerateStructuredRequest(
      tier="heavy", prompt="Decide", max_tokens=100, schema=StructuredSchema(name="verdict", json_schema={"type": "object"})
    )
    extraction = ExtractFromDocumentRequest(
      document=TextDocument(text="Total 100"), system=SYSTEM, instruction=INSTRUCTION, max_tokens=100, json_schema={"type": "object"}
    )
    for call in (lambda svc: svc.generate_structured(structured), lambda svc: svc.extract_from_document(extraction)):
      fresh = FakeBackend()
      fresh.queue(text_completion(text))
      with pytest.raises(NoObjectGeneratedError, match=r"^No object generated: could not parse the response\.$"):
        await call(service(fresh))

  @pytest.mark.asyncio
  async def test_strict_json_parses_the_untrimmed_step_text(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AI_STRICT_JSON", "true")
    fresh = FakeBackend()
    fresh.queue(text_completion(' \n{"paired": false}\n'))
    result = await service(fresh).generate_structured(
      GenerateStructuredRequest(tier="heavy", prompt="Decide", max_tokens=100, schema=StructuredSchema(name="verdict", json_schema={"type": "object"}))
    )
    assert result.value == {"paired": False}
