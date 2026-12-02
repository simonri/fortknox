"""Settings parsing for the AI layer (port of lib/ai/config.ts).

Read on every call (cheap attribute reads) so tests see changed settings; the service cache in api.ai keys on the
resolved config. The variables are listed on Settings (AI_*).
"""

import math
from dataclasses import dataclass

from api.ai.call_limit import AI_CALL_LIMIT_MS
from api.ai.provider import AiProvider, env, has_ai_credentials, resolve_ai_provider, to_provider_model_id
from api.ai.types import AI_TIERS, AiCapabilities, AiPdfMode, AiStatus, AiTier
from api.common.js_json import js_to_number
from api.settings import settings

DEFAULT_CLAUDE_MODEL = "claude-sonnet-5"
# Reading and classifying (the extraction and cheap tiers) run on Haiku 5.5; conversation and deep reasoning stay on
# Sonnet. Accounted's bare id is claude-haiku-5-5 (Bedrock: eu.anthropic.claude-haiku-5-5); OpenRouter writes the
# version with a dot, anthropic/claude-haiku-5.5.
DEFAULT_READING_CLAUDE_MODEL = "claude-haiku-5.5"
DEFAULT_EXTRACTION_MAX_TOKENS = 8192
DEFAULT_PDF_MAX_PAGES = 4

_TIER_SETTINGS: dict[AiTier, str] = {
  "assistant": "AI_ASSISTANT_MODEL",
  "heavy": "AI_HEAVY_MODEL",
  "extraction": "AI_EXTRACTION_MODEL",
  "cheap": "AI_CHEAP_MODEL",
}

_TRUE = {"true", "1", "yes", "on"}
_FALSE = {"false", "0", "no", "off"}


def _setting(name: str) -> str | None:
  return env(getattr(settings, name, None))


def env_bool(name: str, fallback: bool) -> bool:
  value = _setting(name)
  if value is None:
    return fallback
  value = value.lower()
  if value in _TRUE:
    return True
  if value in _FALSE:
    return False
  return fallback


def env_positive_int(name: str) -> int | None:
  """The setting only if it is a positive number (floored). A deliberate `0` is an invalid configuration, not the
  intent to disable, so it falls back like garbage does."""
  raw = _setting(name)
  if raw is None:
    return None
  parsed = js_to_number(raw)
  return math.floor(parsed) if math.isfinite(parsed) and parsed > 0 else None


def _or_default(value: int | None, default: int) -> int:
  """`??`: only a missing value falls back."""
  return default if value is None else value


@dataclass(frozen=True, slots=True)
class ResolvedAiConfig:
  provider: AiProvider
  # Credentials present (and, for OpenAI-compatible, a model id for every tier).
  configured: bool
  reason: str
  base_url: str | None
  api_key: str | None
  # Bare model ids per tier (None only when OpenAI-compatible has none configured).
  models: dict[AiTier, str | None]
  extraction_max_tokens: int
  vision: bool
  strict_json: bool
  pdf_mode: AiPdfMode
  pdf_max_pages: int
  # The time limit of one structured answer or document reading whose caller set none (api.ai.call_limit), in ms.
  call_limit_ms: int


def resolve_tier_model(tier: AiTier, provider: AiProvider | None = None) -> str | None:
  """Model id for a tier, most specific wins: AI_<TIER>_MODEL, then AI_MODEL, then the Claude default on OpenRouter.
  An OpenAI-compatible endpoint has no sane default model, so the result is None there and the status reports
  `no_model`. (Accounted's legacy BEDROCK_*_MODEL_ID tier variables have no Fortknox deployment to keep working.)"""
  provider = provider or resolve_ai_provider()
  specific = _setting(_TIER_SETTINGS[tier]) or _setting("AI_MODEL")
  if specific:
    return specific
  if provider == "openai-compatible":
    return None
  if tier in ("cheap", "extraction"):
    return DEFAULT_READING_CLAUDE_MODEL
  return DEFAULT_CLAUDE_MODEL


def read_ai_config() -> ResolvedAiConfig:
  provider = resolve_ai_provider()
  models: dict[AiTier, str | None] = {tier: resolve_tier_model(tier, provider) for tier in AI_TIERS}
  credentials = has_ai_credentials()
  is_openai_compatible = provider == "openai-compatible"
  has_models = not is_openai_compatible or all(m is not None for m in models.values())

  pdf_mode_raw = (_setting("AI_PDF_MODE") or "").lower()
  pdf_mode: AiPdfMode
  if pdf_mode_raw in ("native", "rasterize"):
    pdf_mode = pdf_mode_raw  # type: ignore[assignment]
  else:
    pdf_mode = "rasterize" if is_openai_compatible else "native"

  if not credentials:
    reason = "no_credentials"
  elif not has_models:
    reason = "no_model"
  else:
    reason = "ok"

  return ResolvedAiConfig(
    provider=provider,
    configured=credentials and has_models,
    reason=reason,
    base_url=_setting("AI_BASE_URL") if is_openai_compatible else None,
    api_key=_setting("AI_API_KEY") if is_openai_compatible else None,
    models=models,
    extraction_max_tokens=_or_default(env_positive_int("AI_EXTRACTION_MAX_TOKENS"), DEFAULT_EXTRACTION_MAX_TOKENS),
    vision=env_bool("AI_VISION", True),
    strict_json=env_bool("AI_STRICT_JSON", False),
    pdf_mode=pdf_mode,
    pdf_max_pages=_or_default(env_positive_int("AI_PDF_MAX_PAGES"), DEFAULT_PDF_MAX_PAGES),
    call_limit_ms=ai_call_limit_ms(),
  )


def ai_call_limit_ms() -> int:
  """The configured call limit: AI_CALL_TIMEOUT_SECONDS, else the default."""
  seconds = env_positive_int("AI_CALL_TIMEOUT_SECONDS")
  return AI_CALL_LIMIT_MS if seconds is None else seconds * 1000


def capabilities_for(cfg: ResolvedAiConfig) -> AiCapabilities:
  if cfg.provider == "openai-compatible":
    return AiCapabilities(
      pdf_native=cfg.pdf_mode == "native",
      image_input=cfg.vision,
      tool_use=True,
      forced_tool_choice=False,
      strict_json_schema=cfg.strict_json,
    )
  return AiCapabilities(pdf_native=True, image_input=True, tool_use=True, forced_tool_choice=True, strict_json_schema=False)


def get_ai_status() -> AiStatus:
  """Single source of truth for "is AI wired up here, and for what". Cheap: settings reads only, no network. Drives
  the extraction fail-fast path (a document is stamped `skipped:ai_unconfigured` instead of waiting for nothing), the
  status route, agent routes (503 instead of a stream that dies), and the smoke script."""
  cfg = read_ai_config()
  return AiStatus(
    provider=cfg.provider,
    configured=cfg.configured,
    reason=cfg.reason,  # type: ignore[arg-type]
    capabilities=capabilities_for(cfg),
    models={tier: (to_provider_model_id(model, cfg.provider) if model else None) for tier, model in cfg.models.items()},
    pdf_mode=cfg.pdf_mode,
    # The chat loop speaks the Claude surface, so it needs the Claude backend; extraction and single-call jobs do not.
    assistant_available=cfg.configured and cfg.provider != "openai-compatible",
  )
