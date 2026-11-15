"""The AI layer (port of lib/ai/index.ts): OpenRouter (Claude) or a BYO OpenAI-compatible endpoint behind one
job-shaped service, every call metered into ai_usage_events."""

from api.ai.config import ResolvedAiConfig, get_ai_status, read_ai_config
from api.ai.json import extract_json_object
from api.ai.meter import AiUsageRow, MeteredAiService, current_ai_meter, with_ai_meter, with_metering
from api.ai.service import ChatCompletionsService
from api.ai.types import AiChatTurn, AiDocumentInput, AiImageMediaType, AiMeter, AiService, AiTier, AiToolDef, ExtractionSkipReason
from api.common.js_json import js_stringify

# One service per resolved configuration, keyed on the non-secret parts plus credential presence, so a changed
# configuration (tests, the smoke script) gets a fresh service while a long-lived process reuses one.
_cached: tuple[str, MeteredAiService] | None = None


def _cache_key(cfg: ResolvedAiConfig) -> str:
  return js_stringify(
    {
      "provider": cfg.provider,
      "configured": cfg.configured,
      "baseUrl": cfg.base_url,
      "hasKey": bool(cfg.api_key),
      "models": dict(cfg.models),
      "vision": cfg.vision,
      "strictJson": cfg.strict_json,
      "pdfMode": cfg.pdf_mode,
      "pdfMaxPages": cfg.pdf_max_pages,
    }
  )


def get_ai_service() -> MeteredAiService:
  """The AI service for this deployment. Never raises on construction: an unconfigured deployment still gets a
  service whose extract_from_document answers `skipped: ai_unconfigured`, so upload paths degrade quietly."""
  global _cached
  cfg = read_ai_config()
  key = _cache_key(cfg)
  if _cached is not None and _cached[0] == key:
    return _cached[1]
  service = with_metering(ChatCompletionsService(cfg))
  _cached = (key, service)
  return service


__all__ = [
  "AiChatTurn",
  "AiDocumentInput",
  "AiImageMediaType",
  "AiMeter",
  "AiService",
  "AiTier",
  "AiToolDef",
  "AiUsageRow",
  "ExtractionSkipReason",
  "current_ai_meter",
  "extract_json_object",
  "get_ai_service",
  "get_ai_status",
  "read_ai_config",
  "with_ai_meter",
]
