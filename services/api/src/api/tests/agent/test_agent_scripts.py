"""scripts/smoke-ai-provider.ts, scripts/smoke-ai.ts, scripts/backtest-categorize.ts and scripts/fit-categorize-calibration.ts as `api.cli agent`
commands. Accounted had no tests for them."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from api import ai
from api.agent.composer import client as claude
from api.ai.errors import AiRequestError
from api.ai.types import AiUsage, GenerateStructuredRequest, GenerateStructuredResult, GenerateTextRequest, GenerateTextResult
from api.cli.agent import app, categorize_eval, smoke_ai
from api.cli.agent.categorize_eval import BacktestResult, backtest, calibration_report, report
from api.cli.agent.smoke_ai_provider import smoke
from api.settings import settings
from api.supplier_invoices import extract_invoice_fields as extraction
from api.tests.agent import categorize_fakes
from api.tests.agent.conftest import insert_row, second_company
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from typer.testing import CliRunner

pytestmark = pytest.mark.asyncio


class Service:
  """One model for the assistant and heavy tiers, another for extraction."""

  def __init__(self) -> None:
    self.asked: list[str] = []
    self.value: Any = {"greeting": "Hej", "language": "sv"}
    self.broken: str | None = None

  def model_for(self, tier: str) -> str:
    return "reader" if tier == "extraction" else "thinker"

  async def generate_text(self, req: GenerateTextRequest) -> GenerateTextResult:
    self.asked.append(req.tier)
    if req.tier == self.broken:
      raise RuntimeError("model not found")
    return GenerateTextResult(text="Hej", model="thinker", usage=AiUsage(input_tokens=12))

  async def generate_structured(self, req: GenerateStructuredRequest) -> GenerateStructuredResult:
    return GenerateStructuredResult(value=self.value, model="thinker", usage=AiUsage())


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> Service:
  for name, value in {
    "AI_PROVIDER": "openai-compatible", "AI_BASE_URL": "https://ai.example/v1", "AI_API_KEY": "hemlig", "AI_MODEL": "thinker", "AI_EXTRACTION_MODEL": "reader",
    "AI_PDF_MODE": "", "AI_PDF_RASTERIZER_BIN": "no-such-pdftoppm",
  }.items():  # fmt: skip
    monkeypatch.setattr(settings, name, value)
  fake = Service()
  monkeypatch.setattr(ai, "get_ai_service", lambda: fake)
  return fake


class TestSmokeAiProvider:
  async def test_prints_the_status_and_calls_each_distinct_model_once(self, service: Service, capsys: pytest.CaptureFixture[str]) -> None:
    assert await smoke(None) == 0
    out = capsys.readouterr().out
    assert service.asked == ["assistant", "extraction"]
    for line in (
      "Provider:     openai-compatible",
      "Endpoint:     ai.example",
      "Models:       assistant=thinker  heavy=thinker  extraction=reader",
      "PDF mode:     rasterize  pdftoppm: MISSING (no-such-pdftoppm not on PATH",
      "Assistant:    not available on this backend",
      '"Hej"  tokens in/out=12/?',
      '{"greeting":"Hej","language":"sv"}',
      "3. Document extraction: skipped",
      "All green.",
    ):
      assert line in out
    assert "hemlig" not in out

  async def test_exits_1_with_the_reason_when_nothing_is_configured(
    self, service: Service, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
  ) -> None:
    monkeypatch.setattr(settings, "AI_MODEL", "")
    assert await smoke(None) == 1
    captured = capsys.readouterr()
    assert "NO (no_model)" in captured.out
    assert "FORTKNOX_AI_MODEL" in captured.err
    assert service.asked == []

  async def test_goes_on_after_a_failing_step_and_counts_it(self, service: Service, capsys: pytest.CaptureFixture[str]) -> None:
    service.broken, service.value = "assistant", {"greeting": 1}
    assert await smoke(None) == 1
    captured = capsys.readouterr()
    assert "ok extraction (reader)" in captured.out
    assert "x assistant (thinker): model not found" in captured.err
    assert 'x structured: unexpected shape: {"greeting":1}' in captured.err
    assert "2 step(s) failed." in captured.err

  async def test_reads_a_file_the_way_an_uploaded_receipt_is_read(
    self, service: Service, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
  ) -> None:
    given: list[dict[str, Any]] = []
    data = extraction.empty_result()
    data["supplier"]["name"] = "Biltema"
    data["totals"]["total"] = 499
    answer: dict[str, Any] = {"data": data, "rawText": "{}", "model": "reader"}

    async def extract(**request: Any) -> dict[str, Any]:
      given.append(request)
      return answer

    monkeypatch.setattr(extraction, "extract_invoice_fields", extract)
    receipt = tmp_path / "kvitto.PDF"
    receipt.write_bytes(b"%PDF")
    assert await smoke(receipt) == 0
    assert given == [{"buffer": b"%PDF", "mime_type": "application/pdf", "file_name": "kvitto.PDF"}]
    assert '(reader): supplier="Biltema", date=-, total=499 SEK, kind=-' in capsys.readouterr().out

    answer = {"data": data, "rawText": None, "skipped": "pdf_rasterizer_missing"}
    assert await smoke(receipt) == 1
    assert "no model call was made. Install poppler-utils" in capsys.readouterr().err
    answer = {"data": data, "rawText": None, "model": "reader"}
    assert await smoke(receipt) == 1
    assert "nothing parseable came back" in capsys.readouterr().err
    assert await smoke(tmp_path / "kvitto.docx") == 1
    assert 'unsupported extension ".docx"' in capsys.readouterr().err


class Claude:
  """Answers the chat loop's requests; what a request lacks, the answer lacks."""

  def __init__(self) -> None:
    self.requests: list[dict[str, Any]] = []
    self.refused: str | None = None
    self.thinking: list[dict[str, Any]] = [{"type": "thinking", "thinking": "Omvänd moms"}]
    self.tool_use: list[dict[str, Any]] = [{"type": "tool_use", "id": "t", "name": "get_account_balance", "input": {}}]
    self.cached = 1500

  async def stream(self, request: dict[str, Any], *, on_text: Any, on_event: Any) -> dict[str, Any]:
    self.requests.append(request)
    if request["model"] == self.refused:
      raise AiRequestError("404 no such model", 404)
    on_event({"type": "message_start", "message": {"usage": {"input_tokens": 9, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}})
    on_text("Hej")
    on_event({"type": "message_delta", "delta": {}, "usage": {"cache_creation_input_tokens": self.cached, "cache_read_input_tokens": None}})
    asked = (self.tool_use if "tools" in request else []) + (self.thinking if "thinking" in request else [])
    return {"content": [*asked, {"type": "text", "text": " Hej "}], "stop_reason": "end_turn"}


class TestSmokeAi:
  @pytest.fixture
  def backend(self, monkeypatch: pytest.MonkeyPatch) -> Claude:
    monkeypatch.setattr(settings, "AI_PROVIDER", "openrouter")
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "sk-or-v1-hemlig")
    monkeypatch.setattr(claude, "SONNET_MODEL", "anthropic/sonnet")
    monkeypatch.setattr(claude, "OPUS_MODEL", "anthropic/opus")
    fake = Claude()
    monkeypatch.setattr(claude, "get_anthropic", lambda: fake)
    return fake

  async def test_sends_the_three_shapes_the_chat_loop_uses(self, backend: Claude, capsys: pytest.CaptureFixture[str]) -> None:
    assert await smoke_ai.smoke(None) == 0
    out, err = capsys.readouterr()
    for line in (
      "Leverantör:   openrouter",
      "Nyckel:       sk-or-v1…",
      "Modeller:     anthropic/sonnet / anthropic/opus",
      "textdeltan=1, tool_use=1",
      "thinking-block=1, thinking-tecken=11, cache write/read=1500/0",
      "skipping, no file given",
      "Allt grönt.",
    ):
      assert line in out
    assert (err, "hemlig" in out) == ("", False)
    sonnet, opus, tool, thinking = backend.requests
    assert (sonnet["model"], opus["model"], sonnet["max_tokens"]) == ("anthropic/sonnet", "anthropic/opus", 10)
    assert (tool["max_tokens"], "thinking" in tool) == (claude.MAX_TOKENS_DEEP, False)
    assert thinking["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert thinking["output_config"] == {"effort": "xhigh"}
    assert thinking["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}

  async def test_asks_one_model_once(self, backend: Claude, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claude, "OPUS_MODEL", "anthropic/sonnet")
    await smoke_ai.smoke(None)
    assert len(backend.requests) == 3

  async def test_warns_about_parameters_that_had_no_effect(self, backend: Claude, capsys: pytest.CaptureFixture[str]) -> None:
    backend.tool_use, backend.thinking, backend.cached = [], [], 0
    assert await smoke_ai.smoke(None) == 0
    err = capsys.readouterr().err
    assert [part in err for part in ("inget tool_use-block", "inget thinking-block", "ingenting cachat")] == [True] * 3
    backend.thinking = [{"type": "thinking", "thinking": ""}]
    await smoke_ai.smoke(None)
    assert "thinking-block utan text" in capsys.readouterr().err

  async def test_goes_on_after_a_refused_request(self, backend: Claude, capsys: pytest.CaptureFixture[str]) -> None:
    backend.refused = "anthropic/opus"
    assert await smoke_ai.smoke(None) == 1
    out, err = capsys.readouterr()
    assert "x anthropic/opus: 404 no such model" in err
    assert "ok thinking+cache" in out
    assert "1 steg föll." in out

  async def test_stops_without_credentials(self, backend: Claude, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", None)
    assert await smoke_ai.smoke(None) == 1
    out, err = capsys.readouterr()
    assert "Nyckel:       SAKNAS" in out
    assert "FORTKNOX_OPENROUTER_API_KEY" in err
    assert backend.requests == []

  @pytest.mark.usefixtures("backend")
  async def test_reads_a_document(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    data = extraction.empty_result()
    data["supplier"]["name"] = "Biltema"
    data["invoice"]["invoiceNumber"] = "17"
    answer: dict[str, Any] = {"data": data, "rawText": "{}", "model": "reader"}

    async def read(**_given: Any) -> Any:
      return answer

    monkeypatch.setattr(extraction, "extract_invoice_fields", read)
    receipt = tmp_path / "kvitto.PDF"
    receipt.write_bytes(b"%PDF")
    assert await smoke_ai.smoke(receipt) == 0
    assert 'leverantör="Biltema", nummer=17, datum=-, typ=-' in capsys.readouterr().out
    answer = {"data": data, "rawText": None}
    assert await smoke_ai.smoke(receipt) == 1
    assert "tomt resultat" in capsys.readouterr().err
    assert await smoke_ai.smoke(tmp_path / "kvitto.html") == 1
    assert "okänd filändelse" in capsys.readouterr().err


async def booked(session: AsyncSession, tenant: Seeded, number: int, account: str, **values: Any) -> str:
  """An expense of 125 kr with 25 kr moms, posted on `account`; an `amount` above zero is a payment in with the same cost."""
  lines = (Line("1930", 0, 125), Line("2641", 25, 0), Line(account, 100, 0))
  if values.get("amount", 0) > 0:
    lines = (Line("1930", 125, 0), Line(account, 100, 0), Line("3001", 0, 225))
  entry = await insert_posted_journal_entry(session, tenant, voucher_number=number, lines=lines)
  columns = {"amount": Decimal(-125), "merchant_name": "Biltema", "is_business": True, "journal_entry_id": entry, **values}
  return await insert_row(
    session, "transactions", company_id=tenant.company_id, user_id=tenant.user_id, date=date(2026, 6, 1), description="Kortköp", **columns
  )


async def sandbox(session: AsyncSession, company_id: Any, *, is_sandbox: bool) -> None:
  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, user_id, is_sandbox, vat_registered)
      SELECT id, created_by, :sandbox, true FROM companies WHERE id = :c
      ON CONFLICT (company_id) DO UPDATE SET is_sandbox = :sandbox, vat_registered = true
    """),
    {"c": company_id, "sandbox": is_sandbox},
  )


@pytest.fixture
def one_session(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> categorize_eval.Sessions:
  """The test's session for every row, one row at a time."""
  monkeypatch.setattr(categorize_eval, "CONCURRENCY", 1)

  @asynccontextmanager
  async def sessions() -> AsyncIterator[AsyncSession]:
    yield session

  return sessions


class TestBacktest:
  async def test_never_touches_a_customers_books_unless_the_company_is_named(
    self, session: AsyncSession, tenant: Seeded, one_session: categorize_eval.Sessions, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
  ) -> None:
    model = categorize_fakes.install(monkeypatch)
    await booked(session, tenant, 1, "5410")
    await sandbox(session, tenant.company_id, is_sandbox=False)
    assert await backtest(one_session, 50, []) == []
    assert "Nothing to backtest" in capsys.readouterr().out
    assert len(model.select.seen) == 0

    assert len(await backtest(one_session, 50, [str(tenant.company_id)])) == 1
    assert "1 explicitly named company(ies)" in capsys.readouterr().out
    # Another company's rows stay out of a run that names one.
    assert await backtest(one_session, 50, [str(await second_company(session, tenant))]) == []

  async def test_compares_the_pick_with_the_booked_expense_account(
    self, session: AsyncSession, tenant: Seeded, one_session: categorize_eval.Sessions, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    model = categorize_fakes.install(monkeypatch)
    await sandbox(session, tenant.company_id, is_sandbox=True)
    await booked(session, tenant, 1, "5410")
    await booked(session, tenant, 2, "5460")
    # Neither an income, a private row, an unbooked one nor one without a counterparty is replayed.
    await booked(session, tenant, 3, "5410", amount=Decimal(125))
    await booked(session, tenant, 4, "5410", is_business=False)
    await booked(session, tenant, 5, "5410", merchant_name=None)
    await booked(session, tenant, 6, "5410", journal_entry_id=None)
    results = await backtest(one_session, 50, [])
    assert sorted((r.truth, r.proposed, r.correct, r.top_candidate, r.had_underlag) for r in results) == [
      ("5410", "5410", True, "5410", True),
      ("5460", "5410", False, "5410", True),
    ]
    assert len(await backtest(one_session, 1, [])) == 1
    _, asked = model.select.seen[0]
    assert (asked["company_id"], asked["samples"], asked["vat_registered"]) == (str(tenant.company_id), 1, True)
    assert asked["transaction"] == {"merchant_name": "Biltema", "description": "Kortköp", "amount": Decimal(-125), "date": "2026-06-01", "currency": "SEK"}

  async def test_the_real_cascade_only_reads(self, session: AsyncSession, tenant: Seeded, one_session: categorize_eval.Sessions, service: Service) -> None:
    from api.agent.categorize import select_account

    await sandbox(session, tenant.company_id, is_sandbox=True)
    await booked(session, tenant, 1, "5410")
    await session.flush()
    await session.execute(text("SET TRANSACTION READ ONLY"))
    service.value = {"reasoning": "r", "choice": "needs_review", "confidence": "low"}
    with pytest.MonkeyPatch.context() as patch:
      patch.setattr(select_account, "get_ai_service", lambda: service)
      results = await backtest(one_session, 50, [])
    assert [(r.truth, r.proposed, r.correct) for r in results] == [("5410", None, None)]

  async def test_reports_the_segments(self) -> None:
    def row(proposed: str | None, top: str | None, confidence: float, *, underlag: bool) -> BacktestResult:
      return BacktestResult("Biltema", "5410", proposed, confidence, from_candidate=True, top_candidate=top, had_underlag=underlag)

    lines = report(
      [
        row("5410", "5410", 0.9, underlag=True),
        row("5410", "5460", 0.4, underlag=False),
        row("5460", "5460", 0.3, underlag=False),
        row(None, None, 0, underlag=False),
      ]
    )
    assert lines[0] == "✓ Biltema                truth=5410   pick=5410   conf=0.90 cand underlag topcand=5410"
    assert lines[3] == "· Biltema                truth=5410   pick=review conf=0.00 cand          topcand=-"
    assert lines[5:] == [
      "scored:                 3 / 4 (rest = needs_review)",
      "overall accuracy:       66.7%",
      "  model-decided (top candidate ≠ truth): 50.0%  (n=2)  ← leakage-free",
      "  with underlag:        100.0%  (n=1)",
      "needs_review rate:      25.0%",
      "reliability (conf ≥0.8): 100.0%  (n=1)",
      "reliability (conf <0.5): 50.0%  (n=2)",
    ]

  async def test_refuses_company_ids_that_are_no_uuids(self) -> None:
    result = CliRunner().invoke(app, ["backtest-categorize"], env={"BACKTEST_COMPANY_IDS": "all"})
    assert result.exit_code == 2
    assert "uuids" in result.output


class TestFitCalibration:
  async def samples(self, session: AsyncSession, count: int, confidence: float, correct: int) -> None:
    await session.execute(
      text(
        """
        INSERT INTO categorize_calibration_samples (confidence, was_correct, booked_account)
        SELECT :confidence, i <= :correct, '5410' FROM generate_series(1, :count) i
      """
      ),
      {"confidence": Decimal(str(confidence)), "correct": correct, "count": count},
    )

  async def test_says_so_without_samples_or_with_too_few_to_fit(self, session: AsyncSession) -> None:
    assert (await calibration_report(session))[1].startswith("No calibration samples yet")
    await self.samples(session, 4, 0.9, 3)
    lines = await calibration_report(session)
    assert lines[1:3] == ["Overall accuracy (proposal booked unedited): 75.0%", "Expected calibration error (ECE): 0.1500\n"]
    assert lines[4] == "  0.9-1.0  n=    4  conf=0.90  acc=0.75  ###############"
    assert "need >= 200" in lines[-1]

  async def test_fits_the_calibrator_and_shows_the_bands(self, session: AsyncSession) -> None:
    await self.samples(session, 100, 0.5, 0)
    await self.samples(session, 100, 0.9, 100)
    lines = await calibration_report(session)
    assert "\nFitted isotonic calibrator on 200 samples." in lines
    assert "  0.50 → 0.00   review" in lines
    assert "  0.90 → 1.00   auto" in lines
