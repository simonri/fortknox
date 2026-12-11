"""Token metering for every model call (port of lib/ai/meter.ts): one ai_usage_events row per call."""

import math
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import asdict, dataclass

from sqlalchemy import insert

from api.ai.types import (
  AiCapabilities,
  AiMeter,
  AiProviderKind,
  AiService,
  AiTier,
  AiUsage,
  ExtractFromDocumentRequest,
  ExtractFromDocumentResult,
  ExtractionSkipped,
  GenerateStructuredRequest,
  GenerateStructuredResult,
  GenerateTextRequest,
  GenerateTextResult,
)
from api.common.db.postgres import AsyncSessionMaker
from api.common.logger import create_logger
from api.models.platform import AiUsageEvent
from api.money import js_math_round
from api.settings import settings

log = create_logger("ai-meter")

# AsyncLocalStorage in the TS, one per process (Accounted's globalSingleton; a contextvar is one already): the label
# for model calls made a few layers down by code that doesn't know the company (the page reader, the party reader). A
# label on the request itself wins.
_scope: ContextVar[AiMeter | None] = ContextVar("ai_meter", default=None)


async def with_ai_meter[T](meter: AiMeter, fn: Callable[[], Awaitable[T]]) -> T:
  """Label every model call made inside fn."""
  token = _scope.set(meter)
  try:
    return await fn()
  finally:
    _scope.reset(token)


def current_ai_meter() -> AiMeter | None:
  return _scope.get()


@dataclass(frozen=True, slots=True)
class AiUsageRow:
  company_id: str | None
  feature: str
  tier: str | None
  model: str
  input_tokens: int
  output_tokens: int
  cache_read_tokens: int
  cache_write_tokens: int


def _tokens(value: float | None) -> int:
  if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
    return 0
  return max(0, int(js_math_round(float(value))))


def usage_row(request_meter: AiMeter | None, tier: AiTier | None, model: str, usage: AiUsage) -> AiUsageRow:
  meter = request_meter or current_ai_meter()
  return AiUsageRow(
    company_id=meter.company_id if meter else None,
    feature=(meter.feature if meter else None) or "unlabeled",
    tier=tier,
    model=model,
    input_tokens=_tokens(usage.input_tokens),
    output_tokens=_tokens(usage.output_tokens),
    cache_read_tokens=_tokens(usage.cache_read_input_tokens),
    cache_write_tokens=_tokens(usage.cache_creation_input_tokens),
  )


_sessionmaker: AsyncSessionMaker | None = None


def _meter_sessionmaker() -> AsyncSessionMaker | None:
  """A session of the meter's own, so the row lands whatever happens to the caller's transaction (Accounted used a
  separate service-role client). None under tests, as Accounted's meter had no client under NODE_ENV=test."""
  global _sessionmaker
  if settings.is_testing():
    return None
  if _sessionmaker is None:
    from api.common.db.postgres import create_async_sessionmaker
    from api.postgres import create_async_engine

    _sessionmaker = create_async_sessionmaker(create_async_engine("app"))
  return _sessionmaker


async def record_ai_usage(row: AiUsageRow, sessionmaker: AsyncSessionMaker | None = None) -> None:
  """Writes one row. Never raises: a meter that fails must not fail the call it measured."""
  maker = sessionmaker if sessionmaker is not None else _meter_sessionmaker()
  if maker is None:
    return
  try:
    async with maker() as session:
      await session.execute(insert(AiUsageEvent).values(**asdict(row)))
      await session.commit()
  except Exception as e:
    log.warn("ai usage not recorded", {"feature": row.feature, "reason": str(e)})


class AiSwitchedOffError(Exception):
  """Raised instead of calling the model when the company switched AI off (Inställningar, Datadelning och AI).
  Callers that already survive a failed model call survive this one; a caller that wants to say "skipped" rather than
  "failed" checks for it."""

  def __init__(self, company_id: str) -> None:
    super().__init__("AI is switched off for this company")
    # An own attribute, as the TS's `readonly code` instance field: redact reads `code` from vars(err) only.
    self.code = "AI_SWITCHED_OFF"
    self.company_id = company_id


def is_ai_switched_off_error(err: object) -> bool:
  return isinstance(err, AiSwitchedOffError) or getattr(err, "code", None) == "AI_SWITCHED_OFF"


def _company_of(request_meter: AiMeter | None) -> str | None:
  """The company a call is made for: the request's own label first, then the surrounding with_ai_meter scope."""
  if request_meter is not None and request_meter.company_id is not None:
    return request_meter.company_id
  scoped = current_ai_meter()
  return scoped.company_id if scoped is not None else None


async def _read_ai_switch(company_id: str) -> bool:
  maker = _meter_sessionmaker()
  if maker is None:
    return False
  from api.workspace.service import is_ai_switched_off

  async with maker() as session:
    return await is_ai_switched_off(session, company_id)


class MeteredAiService:
  """The service every caller gets, recording each call's tokens after it returns. One place, so a new feature is
  metered the day it ships.

  The same place keeps the company's AI switch: a call labelled with a company that switched AI off never reaches the
  model, whichever feature made it, so a new feature cannot forget the switch any more than the meter. The feature
  gates (has_capability) still decide first; this is the backstop, and the only gate where the paywall is bypassed
  (local development, self-hosted). An unlabelled call has no company to check."""

  def __init__(
    self, service: AiService, record: Callable[[AiUsageRow], Awaitable[None]], switched_off: Callable[[str], Awaitable[bool]] = _read_ai_switch
  ) -> None:
    self._service = service
    self._record = record
    self._switched_off = switched_off

  async def _refuse_if_switched_off(self, meter: AiMeter | None) -> None:
    company_id = _company_of(meter)
    if company_id and await self._switched_off(company_id):
      raise AiSwitchedOffError(company_id)

  @property
  def provider(self) -> AiProviderKind:
    return self._service.provider

  @property
  def capabilities(self) -> AiCapabilities:
    return self._service.capabilities

  def model_for(self, tier: AiTier) -> str:
    return self._service.model_for(tier)

  async def generate_text(self, req: GenerateTextRequest) -> GenerateTextResult:
    await self._refuse_if_switched_off(req.meter)
    out = await self._service.generate_text(req)
    await self._record(usage_row(req.meter, req.tier, out.model, out.usage))
    return out

  async def generate_structured(self, req: GenerateStructuredRequest) -> GenerateStructuredResult:
    await self._refuse_if_switched_off(req.meter)
    out = await self._service.generate_structured(req)
    await self._record(usage_row(req.meter, req.tier, out.model, out.usage))
    return out

  async def extract_from_document(self, req: ExtractFromDocumentRequest) -> ExtractFromDocumentResult:
    company_id = _company_of(req.meter)
    if company_id and await self._switched_off(company_id):
      return ExtractionSkipped(skipped="ai_switched_off")
    out = await self._service.extract_from_document(req)
    if out.ok:
      await self._record(usage_row(req.meter, req.tier or "extraction", out.model, out.usage))
    return out


def with_metering(
  service: AiService, record: Callable[[AiUsageRow], Awaitable[None]] | None = None, switched_off: Callable[[str], Awaitable[bool]] | None = None
) -> MeteredAiService:
  return MeteredAiService(service, record or record_ai_usage, switched_off or _read_ai_switch)
