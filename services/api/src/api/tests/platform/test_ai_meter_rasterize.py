"""Ports of src/lib/ai/__tests__/meter.test.ts and rasterize-pdf.test.ts, plus lib/ai/json.ts."""

from pathlib import Path
from typing import Any

import pytest
from api.ai import rasterize_pdf as rasterize_module
from api.ai.json import extract_json_object
from api.ai.meter import AiUsageRow, record_ai_usage, usage_row, with_ai_meter, with_metering
from api.ai.rasterize_pdf import ExecError, RasterizedPdf, RasterizeFailed, rasterize_pdf
from api.ai.types import (
  AiCapabilities,
  AiMeter,
  AiUsage,
  ExtractFromDocumentRequest,
  ExtractionOk,
  ExtractionSkipped,
  GenerateStructuredRequest,
  GenerateStructuredResult,
  GenerateTextRequest,
  GenerateTextResult,
  StructuredSchema,
  TextDocument,
)

USAGE = AiUsage(input_tokens=1200, output_tokens=300, cache_creation_input_tokens=None, cache_read_input_tokens=800)


class FakeService:
  provider = "openrouter"
  capabilities = AiCapabilities(pdf_native=True, image_input=True, tool_use=True, forced_tool_choice=True, strict_json_schema=False)

  def __init__(self) -> None:
    self.extraction: ExtractionOk | ExtractionSkipped = ExtractionOk(text="t", model="anthropic/claude-sonnet-5", usage=USAGE)

  def model_for(self, tier: str) -> str:
    return "anthropic/claude-haiku-4.5"

  async def generate_text(self, req: GenerateTextRequest) -> GenerateTextResult:
    return GenerateTextResult(text="ok", model="anthropic/claude-sonnet-5", usage=USAGE)

  async def generate_structured(self, req: GenerateStructuredRequest) -> GenerateStructuredResult:
    return GenerateStructuredResult(value={}, model="anthropic/claude-haiku-4.5", usage=USAGE)

  async def extract_from_document(self, req: ExtractFromDocumentRequest) -> ExtractionOk | ExtractionSkipped:
    return self.extraction


def text_read() -> ExtractFromDocumentRequest:
  return ExtractFromDocumentRequest(document=TextDocument(text="x"), system="s", instruction="i", max_tokens=10)


class TestTheAiMeter:
  @pytest.mark.asyncio
  async def test_records_each_call_with_the_label_on_the_request(self) -> None:
    rows: list[AiUsageRow] = []

    async def record(row: AiUsageRow) -> None:
      rows.append(row)

    ai = with_metering(FakeService(), record)
    await ai.generate_structured(
      GenerateStructuredRequest(
        tier="cheap", prompt="p", max_tokens=10, schema=StructuredSchema(name="s", json_schema={}), meter=AiMeter(feature="arkiv_classify", company_id="co-1")
      )
    )
    assert rows == [
      AiUsageRow(
        company_id="co-1",
        feature="arkiv_classify",
        tier="cheap",
        model="anthropic/claude-haiku-4.5",
        input_tokens=1200,
        output_tokens=300,
        cache_read_tokens=800,
        cache_write_tokens=0,
      )
    ]

  @pytest.mark.asyncio
  async def test_takes_the_label_from_the_surrounding_scope_and_records_unlabelled_calls_too(self) -> None:
    rows: list[AiUsageRow] = []

    async def record(row: AiUsageRow) -> None:
      rows.append(row)

    ai = with_metering(FakeService(), record)
    await with_ai_meter(AiMeter(feature="document_read", company_id="co-2"), lambda: ai.extract_from_document(text_read()))
    await ai.generate_text(GenerateTextRequest(tier="assistant", prompt="p", max_tokens=10))
    assert [(r.feature, r.company_id, r.tier) for r in rows] == [("document_read", "co-2", "extraction"), ("unlabeled", None, "assistant")]

  @pytest.mark.asyncio
  async def test_does_not_record_a_skipped_document_read_and_a_failing_meter_never_fails_the_call(self) -> None:
    service = FakeService()
    service.extraction = ExtractionSkipped(skipped="ai_unconfigured")
    recorded: list[AiUsageRow] = []

    async def record(row: AiUsageRow) -> None:
      recorded.append(row)

    await with_metering(service, record).extract_from_document(text_read())
    assert recorded == []

    class Down:
      async def __aenter__(self) -> Any:
        raise ConnectionError("down")

      async def __aexit__(self, *args: Any) -> None:
        return None

    assert await record_ai_usage(usage_row(None, "cheap", "m", USAGE), lambda: Down()) is None  # type: ignore[arg-type]

  def test_rounds_and_clamps_token_counts_as_the_typescript_did(self) -> None:
    row = usage_row(None, None, "m", AiUsage(input_tokens=2.5, output_tokens=-3, cache_creation_input_tokens=None, cache_read_input_tokens=float("nan")))  # type: ignore[arg-type]
    assert (row.input_tokens, row.output_tokens, row.cache_write_tokens, row.cache_read_tokens) == (3, 0, 0, 0)


# ── rasterize-pdf.test.ts ───────────────────────────────────────────────────────────────────────────────────────


class TestRasterizePdf:
  @pytest.mark.asyncio
  async def test_renders_the_first_pages_in_order_and_cleans_up(self, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, list[str]]] = []

    async def fake(binary: str, args: list[str], timeout: float) -> None:
      calls.append((binary, args))
      assert args[:6] == ["-r", "110", "-png", "-f", "1", "-l"]
      prefix = args[-1]
      # Two pages, written out of order to prove numeric sorting.
      Path(f"{prefix}-2.png").write_bytes(b"PAGE2")
      Path(f"{prefix}-1.png").write_bytes(b"PAGE1")

    monkeypatch.setattr(rasterize_module, "exec_file", fake)
    result = await rasterize_pdf(b"%PDF", max_pages=4)
    assert isinstance(result, RasterizedPdf)
    assert result.page_count == 2
    assert result.pages == [b"PAGE1", b"PAGE2"]
    assert result.media_type == "image/png"
    binary, args = calls[0]
    assert binary == "pdftoppm"
    assert args[6] == "4"
    assert not Path(args[-1]).parent.exists()

  @pytest.mark.asyncio
  async def test_reports_a_missing_binary_as_rasterizer_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake(binary: str, args: list[str], timeout: float) -> None:
      raise FileNotFoundError(2, "No such file or directory", binary)

    monkeypatch.setattr(rasterize_module, "exec_file", fake)
    assert await rasterize_pdf(b"%PDF", max_pages=4) == RasterizeFailed(reason="rasterizer_missing")

  @pytest.mark.asyncio
  async def test_reports_any_other_failure_as_failed_with_the_message(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake(binary: str, args: list[str], timeout: float) -> None:
      raise ExecError("Syntax Error: Couldn't read xref table")

    monkeypatch.setattr(rasterize_module, "exec_file", fake)
    result = await rasterize_pdf(b"not a pdf", max_pages=2)
    assert isinstance(result, RasterizeFailed)
    assert result.reason == "failed"
    assert result.error == "Syntax Error: Couldn't read xref table"

  @pytest.mark.asyncio
  async def test_treats_a_run_that_produced_no_pages_as_failed(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake(binary: str, args: list[str], timeout: float) -> None:
      return None

    monkeypatch.setattr(rasterize_module, "exec_file", fake)
    result = await rasterize_pdf(b"%PDF", max_pages=1)
    assert isinstance(result, RasterizeFailed)
    assert result.reason == "failed"

  @pytest.mark.asyncio
  async def test_honours_a_binary_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    async def fake(binary: str, args: list[str], timeout: float) -> None:
      seen.append(binary)
      raise ExecError("x")

    monkeypatch.setattr(rasterize_module, "exec_file", fake)
    await rasterize_pdf(b"%PDF", max_pages=1, binary="/opt/poppler/bin/pdftoppm")
    assert seen == ["/opt/poppler/bin/pdftoppm"]

  @pytest.mark.asyncio
  async def test_a_real_missing_binary_is_rasterizer_missing(self) -> None:
    result = await rasterize_pdf(b"%PDF", max_pages=1, binary="/nonexistent/pdftoppm-fortknox")
    assert result == RasterizeFailed(reason="rasterizer_missing")


# ── lib/ai/json.ts ──────────────────────────────────────────────────────────────────────────────────────────────


class TestExtractJsonObject:
  def test_unwraps_a_fenced_answer(self) -> None:
    assert extract_json_object('Here you go:\n```json\n{"paired": true}\n```') == '{"paired": true}'

  def test_skips_prose_braces_and_braces_inside_strings(self) -> None:
    raw = 'I think {this} is it: {"a": "x}y", "b": {"c": 1}} done'
    assert extract_json_object(raw) == '{"a": "x}y", "b": {"c": 1}}'

  def test_returns_the_input_when_nothing_parses(self) -> None:
    assert extract_json_object("Jag kan inte svara.") == "Jag kan inte svara."

  def test_refuses_nan_as_json_parse_does(self) -> None:
    assert extract_json_object('{"a": NaN}') == '{"a": NaN}'
