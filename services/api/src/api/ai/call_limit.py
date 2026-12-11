"""A time limit on every model call (port of lib/ai/call-limit.ts).

How long one structured answer or one document reading may take, retries included, when the caller set no limit of
its own. Without it a call that hangs takes its whole run with it (Accounted saw documents/classify/cron killed at its
300 s 18 times in 30 days). Two minutes is far above a healthy call (a classification answers in seconds, a dense
scanned page in well under a minute) and leaves a 300 s run room to record what happened.

AI_CALL_TIMEOUT_SECONDS overrides the default (api.ai.config), for a self-hosted model that answers slower than a
hosted one. A caller whose one call is known to need more passes its own signal.
"""

import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import replace
from typing import Any, Literal

from api.ai.types import (
  AiCapabilities,
  AiProviderKind,
  AiService,
  AiTier,
  ExtractFromDocumentRequest,
  ExtractFromDocumentResult,
  GenerateStructuredRequest,
  GenerateStructuredResult,
  GenerateTextRequest,
  GenerateTextResult,
)
from api.common.abort import AbortController, AbortSignal
from api.common.js_error import UNDEFINED
from api.money import js_math_round

AI_CALL_LIMIT_MS = 120_000

type AiCallCut = Literal["call_limit", "run_deadline"]


def _now_ms() -> float:
  """Date.now(): the clock deadlines are written in (tests swap it for a fake one)."""
  return time.time() * 1000


def _call_later(delay_ms: float, callback: Callable[[], None]) -> asyncio.TimerHandle:
  """setTimeout (tests swap it for a fake one)."""
  return asyncio.get_running_loop().call_later(delay_ms / 1000, callback)


# The deadline (epoch ms) of the surrounding with_ai_deadline: AsyncLocalStorage in the TS.
_scope: ContextVar[float | None] = ContextVar("ai_deadline", default=None)


async def with_ai_deadline[T](deadline_at: float, fn: Callable[[], Awaitable[T]]) -> T:
  """Every model call made inside fn ends by `deadline_at` (epoch ms), whatever limit of its own it has. For a run with
  a hard stop: a call started late gets what is left of the run instead of a full limit, and a document that needs
  many calls cannot outlive the run either. A call that would start after the deadline fails at once. A scope opened
  inside another never reaches past the outer one."""
  current = current_ai_deadline()
  token = _scope.set(min(deadline_at, math.inf if current is None else current))
  try:
    return await fn()
  finally:
    _scope.reset(token)


def current_ai_deadline() -> float | None:
  """The deadline of the surrounding with_ai_deadline, if any."""
  return _scope.get()


# What a call cut by its run's deadline says in its message. The message is what survives where a failure is kept as
# text (a job's last_error, a read outcome's reason), so this is how the job queue tells the two cuts apart.
RUN_DEADLINE_CUT = "the run's time was up"


def is_run_deadline_cut(failure: object) -> bool:
  """Whether a failure, as an error or as its stored text, is a call cut by the run's deadline rather than by its own
  limit."""
  if isinstance(failure, BaseException):
    text = str(failure)
  elif isinstance(failure, str):
    text = failure
  else:
    text = ""
  return RUN_DEADLINE_CUT in text


class AiCallTimeoutError(Exception):
  """The call was ended by a time limit. Says nothing about the request itself: the document extraction reads it as
  the provider being unavailable, so the document stays unread or untyped and is tried again.

  `cut` says which limit: 'call_limit' is the call's own (the model gave no answer in the time one call gets, the
  provider's doing), and 'run_deadline' the surrounding with_ai_deadline (the run ended first)."""

  def __init__(self, cut: AiCallCut, limit_ms: float, cause: Any = UNDEFINED) -> None:
    seconds = int(js_math_round(limit_ms / 1000))
    if cut == "call_limit":
      message = f"Request timed out: no answer from the model within {seconds} s"
    elif limit_ms > 0:
      message = f"Request timed out: {RUN_DEADLINE_CUT} {seconds} s into the model call"
    else:
      message = f"Request timed out: {RUN_DEADLINE_CUT} before the model was asked"
    super().__init__(message)
    # An own attribute, as the TS's `readonly code` instance field: redact reads `code` from vars(err) only.
    self.code = "AI_CALL_TIMEOUT"
    self.message = message
    self.cut: AiCallCut = cut
    if cause is not UNDEFINED:
      self.cause = cause


def _abort_reason(signal: AbortSignal) -> BaseException:
  """What a call ended by its caller's own signal rejects with: the signal's reason, as fetch does."""
  return signal.reason if isinstance(signal.reason, BaseException) else Exception("Request was aborted.")


async def _limited[T](caller_signal: AbortSignal | None, own_limit_ms: float | None, call: Callable[[AbortSignal | None], Awaitable[T]]) -> T:
  """Run one service call under its limit: `own_limit_ms` unless the caller brought a signal (it has set its own
  limit), and never past the surrounding with_ai_deadline. The call gets a signal that fires at the limit, and the
  wait for it ends at the limit whether or not the call has noticed, for a limit of ours and for the caller's own
  signal alike. A call cut by a limit of ours raises AiCallTimeoutError; one cut by the caller's own signal raises that
  signal's reason, or what the service raised."""
  deadline_at = current_ai_deadline()
  until_deadline = math.inf if deadline_at is None else deadline_at - _now_ms()
  own_ms = math.inf if caller_signal is not None or own_limit_ms is None else own_limit_ms
  limit_ms = min(own_ms, until_deadline)
  # Nothing bounds this call: no limit of its own, no signal and no run around it (a text answer outside a run).
  if limit_ms == math.inf and caller_signal is None:
    return await call(None)
  cut: AiCallCut = "run_deadline" if until_deadline <= own_ms else "call_limit"
  if limit_ms <= 0:
    raise AiCallTimeoutError(cut, 0)
  if caller_signal is not None and caller_signal.aborted:
    raise _abort_reason(caller_signal)

  ours = AbortController()
  loop = asyncio.get_running_loop()
  ended: asyncio.Future[None] = loop.create_future()
  timer: asyncio.TimerHandle | None = None

  def end(error: BaseException) -> None:
    if not ended.done():
      ended.set_exception(error)

  if limit_ms != math.inf:

    def on_limit() -> None:
      ours.abort()
      end(AiCallTimeoutError(cut, limit_ms))

    timer = _call_later(limit_ms, on_limit)

  def on_caller_abort() -> None:
    assert caller_signal is not None
    end(_abort_reason(caller_signal))

  if caller_signal is not None:
    caller_signal.add_event_listener(on_caller_abort)

  if limit_ms == math.inf:
    signal = caller_signal
  elif caller_signal is not None:
    signal = AbortSignal.any([caller_signal, ours.signal])
  else:
    signal = ours.signal

  answer = asyncio.ensure_future(call(signal))
  try:
    await asyncio.wait({answer, ended}, return_when=asyncio.FIRST_COMPLETED)
    if answer.done():
      try:
        return answer.result()
      except Exception as err:
        caller_aborted = caller_signal is not None and caller_signal.aborted
        if ours.signal.aborted and not caller_aborted and not isinstance(err, AiCallTimeoutError):
          raise AiCallTimeoutError(cut, limit_ms, err) from err
        raise
    # The limit or the caller's abort won the race: the call is abandoned, as a promise nobody awaits any more.
    answer.cancel()
    error = ended.exception()
    assert error is not None
    raise error
  except asyncio.CancelledError:
    answer.cancel()
    raise
  finally:
    if timer is not None:
      timer.cancel()
    if caller_signal is not None:
      caller_signal.remove_event_listener(on_caller_abort)
    if ended.done():
      ended.exception()  # retrieved: the race above reported it, or the answer came first
    else:
      ended.cancel()


class LimitedAiService:
  """The service every caller gets, with a time limit on each call (get_ai_service wraps both backends in it). One
  place, so a new feature is bounded the day it ships, the same way it is metered.

  generate_structured and extract_from_document get `limit_ms` (the configured AI_CALL_LIMIT_MS). generate_text has
  no limit of its own: one call is a whole tool loop that a person is waiting on, and how long that may take is its
  caller's to say. All three end at a surrounding with_ai_deadline."""

  def __init__(self, service: AiService, limit_ms: float) -> None:
    self._service = service
    self._limit_ms = limit_ms

  @property
  def provider(self) -> AiProviderKind:
    return self._service.provider

  @property
  def capabilities(self) -> AiCapabilities:
    return self._service.capabilities

  def model_for(self, tier: AiTier) -> str:
    return self._service.model_for(tier)

  async def generate_text(self, req: GenerateTextRequest) -> GenerateTextResult:
    return await _limited(req.signal, None, lambda signal: self._service.generate_text(replace(req, signal=signal) if signal else req))

  async def generate_structured(self, req: GenerateStructuredRequest) -> GenerateStructuredResult:
    return await _limited(req.signal, self._limit_ms, lambda signal: self._service.generate_structured(replace(req, signal=signal) if signal else req))

  async def extract_from_document(self, req: ExtractFromDocumentRequest) -> ExtractFromDocumentResult:
    return await _limited(req.signal, self._limit_ms, lambda signal: self._service.extract_from_document(replace(req, signal=signal) if signal else req))


def with_call_limit(service: AiService, limit_ms: float = AI_CALL_LIMIT_MS) -> LimitedAiService:
  return LimitedAiService(service, limit_ms)
