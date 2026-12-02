"""Port of src/lib/ai/__tests__/call-limit.test.ts: every structured answer and document reading has a time limit, and
a run can set a moment no model call may pass.

The TS drove the clock with vi.useFakeTimers; FakeClock stands in for Date.now and setTimeout (call_limit's _now_ms
and _call_later), and `advance` runs the timers that fall due, letting the event loop settle after each.
"""

import asyncio
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from api import ai as ai_package
from api.ai import call_limit
from api.ai import service as service_module
from api.ai.call_limit import AI_CALL_LIMIT_MS, AiCallTimeoutError, current_ai_deadline, is_run_deadline_cut, with_ai_deadline, with_call_limit
from api.ai.config import ai_call_limit_ms
from api.ai.types import (
  AiCapabilities,
  AiUsage,
  ExtractFromDocumentRequest,
  GenerateStructuredRequest,
  GenerateStructuredResult,
  GenerateTextRequest,
  GenerateTextResult,
  StructuredSchema,
  TextDocument,
)
from api.common.abort import AbortController, AbortSignal
from api.settings import settings
from api.tests.platform.ai_fakes import clean_ai_settings

STRUCTURED = GenerateStructuredRequest(tier="cheap", prompt="p", max_tokens=10, schema=StructuredSchema(name="s", json_schema={}))
DOCUMENT = ExtractFromDocumentRequest(document=TextDocument(text="x"), system="s", instruction="i", max_tokens=10)
TEXT = GenerateTextRequest(tier="cheap", prompt="p", max_tokens=10)
CAPABILITIES = AiCapabilities(pdf_native=True, image_input=True, tool_use=True, forced_tool_choice=True, strict_json_schema=False)


@dataclass
class FakeTimer:
  due: float
  callback: Callable[[], None]
  cancelled: bool = False

  def cancel(self) -> None:
    self.cancelled = True


@dataclass
class FakeClock:
  now: float = 1_000_000
  timers: list[FakeTimer] = field(default_factory=list)

  def now_ms(self) -> float:
    return self.now

  def call_later(self, delay_ms: float, callback: Callable[[], None]) -> FakeTimer:
    timer = FakeTimer(self.now + delay_ms, callback)
    self.timers.append(timer)
    return timer

  def timer_count(self) -> int:
    return sum(1 for t in self.timers if not t.cancelled)

  async def advance(self, ms: float) -> None:
    target = self.now + ms
    await settle()
    while True:
      due = sorted((t for t in self.timers if not t.cancelled and t.due <= target), key=lambda t: t.due)
      if not due:
        break
      timer = due[0]
      self.timers.remove(timer)
      self.now = timer.due
      timer.callback()
      await settle()
    self.now = target
    await settle()


async def settle() -> None:
  for _ in range(20):
    await asyncio.sleep(0)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
  fake = FakeClock()
  monkeypatch.setattr(call_limit, "_now_ms", fake.now_ms)
  monkeypatch.setattr(call_limit, "_call_later", fake.call_later)
  return fake


class HangingService:
  """A model that answers only when its request is aborted, the way a hung provider call behaves."""

  provider = "openrouter"
  capabilities = CAPABILITIES

  def __init__(self, deaf: bool = False) -> None:
    self.seen: list[AbortSignal | None] = []
    self.deaf = deaf

  def model_for(self, tier: str) -> str:
    return "model"

  async def _hang(self, req: Any) -> Any:
    self.seen.append(req.signal)
    answer: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    if req.signal is not None and not self.deaf:
      req.signal.add_event_listener(lambda: answer.done() or answer.set_exception(Exception("Request was aborted.")))
    return await answer

  async def generate_text(self, req: GenerateTextRequest) -> Any:
    return await self._hang(req)

  async def generate_structured(self, req: GenerateStructuredRequest) -> Any:
    return await self._hang(req)

  async def extract_from_document(self, req: ExtractFromDocumentRequest) -> Any:
    return await self._hang(req)


async def outcome(awaitable: Any) -> Any:
  try:
    return await awaitable
  except Exception as err:
    return err


def started(awaitable: Any) -> "asyncio.Task[Any]":
  return asyncio.ensure_future(outcome(awaitable))


class TestWithCallLimit:
  @pytest.mark.asyncio
  async def test_ends_a_structured_call_that_hangs_at_the_limit(self, clock: FakeClock) -> None:
    service = with_call_limit(HangingService())
    call = started(service.generate_structured(STRUCTURED))
    await clock.advance(AI_CALL_LIMIT_MS - 1)
    assert not call.done()
    await clock.advance(1)
    err = await call
    assert isinstance(err, AiCallTimeoutError)
    assert str(err).startswith("Request timed out")
    # Its own limit, not a run's deadline: the provider gave no answer.
    assert err.cut == "call_limit"
    assert is_run_deadline_cut(err) is False

  @pytest.mark.asyncio
  async def test_ends_the_wait_at_the_limit_even_when_the_call_does_not_notice_its_signal(self, clock: FakeClock) -> None:
    call = started(with_call_limit(HangingService(deaf=True)).generate_structured(STRUCTURED))
    await clock.advance(AI_CALL_LIMIT_MS)
    assert isinstance(await call, AiCallTimeoutError)

  @pytest.mark.asyncio
  async def test_takes_the_limit_it_is_given_a_deployment_with_a_slow_model_raises_it(self, clock: FakeClock) -> None:
    service = with_call_limit(HangingService(), 300_000)
    call = started(service.generate_structured(STRUCTURED))
    await clock.advance(AI_CALL_LIMIT_MS * 2)
    assert not call.done()
    await clock.advance(60_000)
    assert isinstance(await call, AiCallTimeoutError)

  @pytest.mark.asyncio
  async def test_ends_a_document_reading_that_hangs_at_the_limit(self, clock: FakeClock) -> None:
    call = started(with_call_limit(HangingService()).extract_from_document(DOCUMENT))
    await clock.advance(AI_CALL_LIMIT_MS)
    assert isinstance(await call, AiCallTimeoutError)

  @pytest.mark.asyncio
  async def test_returns_the_answer_of_a_call_that_ends_in_time_and_passes_it_a_signal_to_end_by(self, clock: FakeClock) -> None:
    received: list[GenerateStructuredRequest] = []

    class Answering(HangingService):
      async def generate_structured(self, req: GenerateStructuredRequest) -> Any:
        received.append(req)
        return GenerateStructuredResult(value={"ok": True}, model="m", usage=AiUsage())

    result = await with_call_limit(Answering()).generate_structured(STRUCTURED)
    assert result.value == {"ok": True}
    assert isinstance(received[0].signal, AbortSignal)
    assert clock.timer_count() == 0

  @pytest.mark.asyncio
  async def test_leaves_a_caller_with_a_signal_of_its_own_to_its_own_limit(self, clock: FakeClock) -> None:
    hanging = HangingService()
    own = AbortController()
    call = started(with_call_limit(hanging).extract_from_document(_with_signal(DOCUMENT, own.signal)))
    await clock.advance(AI_CALL_LIMIT_MS * 2)
    assert hanging.seen[0] is own.signal
    own.abort()
    # The caller's own abort comes back as its own: the caller knows its signal fired.
    assert not isinstance(await call, AiCallTimeoutError)

  @pytest.mark.asyncio
  async def test_ends_the_wait_at_the_callers_own_signal_even_when_the_call_does_not_notice_it(self, clock: FakeClock) -> None:
    own = AbortController()
    # The caller's own deadline, as the inbox reading sets it (a timer here, so the test's clock drives it).
    clock.call_later(250_000, own.abort)
    call = started(with_call_limit(HangingService(deaf=True)).extract_from_document(_with_signal(DOCUMENT, own.signal)))
    await clock.advance(249_000)
    assert not call.done()
    await clock.advance(1_000)
    err = await call
    # The signal's own reason, so the caller reads it the way it reads its own abort.
    assert err is own.signal.reason
    assert not isinstance(err, AiCallTimeoutError)

  @pytest.mark.asyncio
  async def test_refuses_at_once_a_call_whose_callers_signal_has_already_fired(self, clock: FakeClock) -> None:
    hanging = HangingService()
    own = AbortController()
    own.abort()
    err = await outcome(with_call_limit(hanging).generate_structured(_with_signal(STRUCTURED, own.signal)))
    assert err is own.signal.reason
    assert hanging.seen == []

  @pytest.mark.asyncio
  async def test_sets_no_limit_of_its_own_on_a_text_answer(self, clock: FakeClock) -> None:
    received: list[GenerateTextRequest] = []

    class Answering(HangingService):
      async def generate_text(self, req: GenerateTextRequest) -> Any:
        received.append(req)
        return GenerateTextResult(text="ok", model="m", usage=AiUsage())

    await with_call_limit(Answering()).generate_text(TEXT)
    assert received == [TEXT]
    assert received[0].signal is None


class TestWithAiDeadline:
  @pytest.mark.asyncio
  async def test_gives_a_call_started_late_only_what_is_left_of_the_run(self, clock: FakeClock) -> None:
    service = with_call_limit(HangingService())
    call = started(with_ai_deadline(clock.now + 30_000, lambda: service.generate_structured(STRUCTURED)))
    await clock.advance(30_000)
    err = await call
    assert isinstance(err, AiCallTimeoutError)
    # Told apart from the call's own limit, as an error and as the text a job keeps of it.
    assert err.cut == "run_deadline"
    assert is_run_deadline_cut(err) is True
    assert is_run_deadline_cut(f"reader_unavailable: {err}") is True
    assert is_run_deadline_cut("reader_unavailable: 503 Bedrock is unable to process your request.") is False

  @pytest.mark.asyncio
  async def test_says_the_calls_own_limit_when_that_comes_before_the_deadline(self, clock: FakeClock) -> None:
    service = with_call_limit(HangingService())
    call = started(with_ai_deadline(clock.now + AI_CALL_LIMIT_MS + 60_000, lambda: service.generate_structured(STRUCTURED)))
    await clock.advance(AI_CALL_LIMIT_MS)
    err = await call
    assert isinstance(err, AiCallTimeoutError)
    assert err.cut == "call_limit"

  @pytest.mark.asyncio
  async def test_never_reaches_past_the_deadline_of_the_scope_around_it(self, clock: FakeClock) -> None:
    outer = clock.now + 10_000

    async def read() -> float | None:
      return current_ai_deadline()

    assert await with_ai_deadline(outer, lambda: with_ai_deadline(outer + 60_000, read)) == outer
    assert await with_ai_deadline(outer, lambda: with_ai_deadline(outer - 5_000, read)) == outer - 5_000

  @pytest.mark.asyncio
  async def test_ends_every_kind_of_call_at_the_deadline_a_text_answer_and_a_reading_with_a_signal_of_its_own(self, clock: FakeClock) -> None:
    service = with_call_limit(HangingService())
    own = AbortController()

    async def both() -> list[Any]:
      return list(await asyncio.gather(outcome(service.generate_text(TEXT)), outcome(service.extract_from_document(_with_signal(DOCUMENT, own.signal)))))

    calls = asyncio.ensure_future(with_ai_deadline(clock.now + 30_000, both))
    await clock.advance(30_000)
    text, reading = await calls
    assert isinstance(text, AiCallTimeoutError)
    assert isinstance(reading, AiCallTimeoutError)

  @pytest.mark.asyncio
  async def test_refuses_a_call_that_would_start_after_the_deadline_without_reaching_the_model(self, clock: FakeClock) -> None:
    hanging = HangingService()
    err = await outcome(with_ai_deadline(clock.now - 1, lambda: with_call_limit(hanging).generate_structured(STRUCTURED)))
    assert isinstance(err, AiCallTimeoutError)
    assert hanging.seen == []
    assert is_run_deadline_cut(err) is True

  @pytest.mark.asyncio
  async def test_reaches_calls_made_layers_below_across_awaits(self, clock: FakeClock) -> None:
    service = with_call_limit(HangingService())

    async def deep() -> Any:
      await asyncio.sleep(0)
      return await service.generate_structured(STRUCTURED)

    async def run() -> int:
      return len(await asyncio.gather(deep(), deep()))

    call = started(with_ai_deadline(clock.now + 5_000, run))
    await clock.advance(5_000)
    assert isinstance(await call, AiCallTimeoutError)

  @pytest.mark.needs_stub("api.documents.service.classify_extraction_error")
  @pytest.mark.asyncio
  async def test_the_extraction_reads_a_cut_call_as_the_provider_being_unavailable(self, clock: FakeClock) -> None:
    from api.documents.service import classify_extraction_error

    service = with_call_limit(HangingService())
    call = started(service.generate_structured(STRUCTURED))
    await clock.advance(AI_CALL_LIMIT_MS)
    assert classify_extraction_error(await call) == "provider_unavailable"
    late = await outcome(with_ai_deadline(clock.now - 1, lambda: service.generate_structured(STRUCTURED)))
    assert classify_extraction_error(late) == "provider_unavailable"


def _with_signal(req: Any, signal: AbortSignal) -> Any:
  from dataclasses import replace

  return replace(req, signal=signal)


class HungOpenRouter:
  def __init__(self) -> None:
    self.requests: list[httpx.Request] = []

  async def handler(self, request: httpx.Request) -> httpx.Response:
    self.requests.append(request)
    await asyncio.Event().wait()
    raise AssertionError("unreachable")

  def factory(self, base_url: str, headers: dict[str, str]) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=base_url, headers=headers, transport=httpx.MockTransport(self.handler))


@pytest.fixture
def hung(monkeypatch: pytest.MonkeyPatch) -> Iterator[HungOpenRouter]:
  backend = HungOpenRouter()
  with clean_ai_settings(monkeypatch):
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "sk-or-v1-example")
    monkeypatch.setattr(service_module, "http_client", backend.factory)
    monkeypatch.setattr(ai_package, "_cached", None)
    yield backend


class TestGetAiService:
  @pytest.mark.asyncio
  async def test_hands_every_caller_the_limited_service_a_hung_request_ends_at_the_limit(self, clock: FakeClock, hung: HungOpenRouter) -> None:
    call = started(ai_package.get_ai_service().generate_structured(STRUCTURED))
    await clock.advance(AI_CALL_LIMIT_MS)
    assert isinstance(await call, AiCallTimeoutError)
    assert len(hung.requests) == 1

  @pytest.mark.asyncio
  async def test_reads_the_limit_from_ai_call_timeout_seconds(self, clock: FakeClock, hung: HungOpenRouter, monkeypatch: pytest.MonkeyPatch) -> None:
    assert ai_call_limit_ms() == AI_CALL_LIMIT_MS
    monkeypatch.setattr(settings, "AI_CALL_TIMEOUT_SECONDS", "300")
    assert ai_call_limit_ms() == 300_000
    call = started(ai_package.get_ai_service().generate_structured(STRUCTURED))
    await clock.advance(AI_CALL_LIMIT_MS * 2)
    assert not call.done()
    await clock.advance(60_000)
    assert isinstance(await call, AiCallTimeoutError)
    # Not a number, or not positive: the default, never no limit.
    monkeypatch.setattr(settings, "AI_CALL_TIMEOUT_SECONDS", "0")
    assert ai_call_limit_ms() == AI_CALL_LIMIT_MS
    monkeypatch.setattr(settings, "AI_CALL_TIMEOUT_SECONDS", "soon")
    assert ai_call_limit_ms() == AI_CALL_LIMIT_MS
