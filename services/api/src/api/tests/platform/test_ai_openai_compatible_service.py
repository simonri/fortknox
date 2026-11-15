"""Port of src/lib/ai/__tests__/openai-compatible.test.ts: the BYO endpoint path. Accounted ran the AI SDK against a
mock model and asserted the prompt it put on the wire; here the wire request itself is recorded."""

import base64
from collections.abc import Iterator
from typing import Any

import pytest
from api.ai import rasterize_pdf as rasterize_module
from api.ai import service as service_module
from api.ai.config import read_ai_config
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
from api.tests.platform.ai_fakes import FakeBackend, clean_ai_settings, text_completion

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
    assert backend.bodies[0]["response_format"] == {"type": "json_schema", "json_schema": {"name": "verdict", "schema": {"type": "object"}, "strict": True}}
    assert result.value == {"paired": True}


def test_rasterize_module_is_the_one_the_service_uses() -> None:
  assert service_module.rasterize_pdf is rasterize_module.rasterize_pdf
