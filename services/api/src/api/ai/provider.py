"""Which backend AI traffic goes to (port of lib/ai/provider.ts).

Accounted ran Claude on AWS Bedrock (hosted) or the direct Anthropic API (self-hosted), and any OpenAI-compatible
endpoint for a sovereign self-host. Fortknox runs Claude through OpenRouter (PLAN section 1, vendors), which takes
the place of both Anthropic-family backends, and keeps the OpenAI-compatible endpoint as is.

Precedence is deliberate:
  1. `AI_PROVIDER` wins when set: the escape hatch for a deployment that has both credential sets.
  2. An OpenRouter key means OpenRouter. An operator who adds a BYO endpoint for a side experiment must not
     silently move production inference (Bedrock's rule in Accounted).
  3. Otherwise an OpenAI-compatible base URL means that endpoint (the sovereign self-host path).
  4. Otherwise OpenRouter, unconfigured: `has_ai_credentials()` reports false and callers degrade quietly.
"""

import httpx

from api.ai.types import AiProviderKind
from api.settings import settings

type AiProvider = AiProviderKind

_PROVIDERS: tuple[AiProviderKind, ...] = ("openrouter", "openai-compatible")


def env(value: str | None) -> str | None:
  """A setting as Accounted's env(): trimmed, empty means unset."""
  if value is None:
    return None
  trimmed = value.strip()
  return trimmed or None


class AiProviderUnsupportedError(Exception):
  """Raised by create_ai_client() when the backend cannot run the Claude-shaped direct callers (the chat loop,
  composer, receipt hunt, WhatsApp interpreter). Routes check get_ai_status().assistant_available first, so users
  get a 503 instead of this."""

  def __init__(self, provider: AiProvider) -> None:
    super().__init__(f'AI provider "{provider}" has no Claude messages surface; use get_ai_service() from api.ai instead of create_ai_client()')
    self.provider = provider


def resolve_ai_provider() -> AiProvider:
  explicit = (settings.AI_PROVIDER or "").strip().lower()
  if explicit in _PROVIDERS:
    return explicit  # type: ignore[return-value]
  if env(settings.OPENROUTER_API_KEY):
    return "openrouter"
  if env(settings.AI_BASE_URL):
    return "openai-compatible"
  return "openrouter"


def has_ai_credentials() -> bool:
  """Whether this deployment has credentials. AI_API_KEY is optional: a local OpenAI-compatible server (llama.cpp,
  Ollama, LM Studio, vLLM) usually has no auth, so a base URL alone counts as configured."""
  if resolve_ai_provider() == "openai-compatible":
    return env(settings.AI_BASE_URL) is not None
  return env(settings.OPENROUTER_API_KEY) is not None


def to_provider_model_id(bare_model_id: str, provider: AiProvider | None = None) -> str:
  """A bare Anthropic model id in the form the provider expects. OpenRouter names Claude `anthropic/<id>` (as
  Bedrock needed `eu.anthropic.<id>`); an id that already names its vendor passes through, so an operator override
  in either form keeps working. OpenAI-compatible ids are the operator's own and pass through."""
  provider = provider or resolve_ai_provider()
  if provider == "openai-compatible":
    return bare_model_id
  if "/" in bare_model_id:
    return bare_model_id
  return f"anthropic/{bare_model_id}"


def ai_credential_prefix() -> str | None:
  """Non-secret identification of the configured credential, for startup logs. OpenRouter keys carry the public
  prefix `sk-or-v1`; OpenAI-compatible keys have no standard public prefix, so nothing is logged for them."""
  if resolve_ai_provider() == "openai-compatible":
    return None
  key = env(settings.OPENROUTER_API_KEY)
  return key[:8] if key else None


class AiClient:
  """The raw chat-completions surface of the Claude backend, for the direct callers that drive their own loop.
  New code goes through get_ai_service()."""

  def __init__(self, base_url: str, api_key: str | None) -> None:
    self.base_url = base_url.rstrip("/")
    self.api_key = api_key

  def headers(self) -> dict[str, str]:
    headers = {"HTTP-Referer": settings.FRONTEND_BASE_URL, "X-Title": "Fortknox"}
    if self.api_key:
      headers["Authorization"] = f"Bearer {self.api_key}"
    return headers

  def http(self) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=self.base_url, headers=self.headers(), timeout=120)


def create_ai_client() -> AiClient:
  provider = resolve_ai_provider()
  if provider == "openai-compatible":
    raise AiProviderUnsupportedError(provider)
  # The key may be unset: the call fails at request time rather than taking down everything that imports AI.
  return AiClient(settings.OPENROUTER_BASE_URL, env(settings.OPENROUTER_API_KEY))
