"""The assistant's Claude client (port of src/lib/agent/composer/client.ts, with what the chat used of the Anthropic SDK's
messages.stream).

The chat loop speaks Anthropic's Messages API, whose content blocks are also what agent_messages stores. OpenRouter serves that
API at /messages, next to the chat completions api.ai speaks, so thinking signatures, cache marks and the stored history pass
through unchanged."""

import asyncio
import random
from collections.abc import AsyncIterator, Callable
from typing import Any, Final

import httpx
import structlog

from api.ai.config import DEFAULT_CLAUDE_MODEL, resolve_tier_model
from api.ai.errors import AiRequestError
from api.ai.provider import AiClient, ai_credential_prefix, create_ai_client, has_ai_credentials, resolve_ai_provider, to_provider_model_id
from api.common.js_json import json_parse

log = structlog.get_logger("agent-ai-client")

# The two names are kept because the intents split on them: OPUS_MODEL marks the heavy-reasoning ones (supplier-invoice review,
# VAT review, bokslut), so the split survives if a larger model is set for that tier (FORTKNOX_AI_HEAVY_MODEL).
OPUS_MODEL: Final = to_provider_model_id(resolve_tier_model("heavy") or DEFAULT_CLAUDE_MODEL)
SONNET_MODEL: Final = to_provider_model_id(resolve_tier_model("assistant") or DEFAULT_CLAUDE_MODEL)

# Reasoning depth for the chat intents. Sonnet 5 rejects a fixed thinking budget; depth is an effort level.
EFFORT_STANDARD: Final = "high"
EFFORT_DEEP: Final = "xhigh"

# Output ceilings: max_tokens caps the thinking and the visible reply together. An intent without a thinking config still thinks
# at the model's default effort (high, text omitted), so it gets the standard ceiling, never a reply-sized one.
MAX_TOKENS_STANDARD: Final = 16_000
MAX_TOKENS_DEEP: Final = 24_000

# The SDK's own retries of a request that was refused before it streamed anything.
_MAX_RETRIES: Final = 2
_RETRIED_STATUSES: Final = frozenset({408, 409, 429})

type OnText = Callable[[str], None]
type OnEvent = Callable[[dict[str, Any]], None]


class ClaudeClient:
  def __init__(self, client: AiClient) -> None:
    self._client = client

  async def stream(self, request: dict[str, Any], *, on_text: OnText, on_event: OnEvent) -> dict[str, Any]:
    """messages.stream(...).finalMessage(): the assembled message. `on_event` sees each raw event as it arrives, `on_text` each
    piece of visible text."""
    attempt = 0
    while True:
      try:
        async with self._client.http() as http, http.stream("POST", "/messages", json={**request, "stream": True}) as response:
          if response.status_code < 400:
            return await assemble_message(response.aiter_lines(), on_text=on_text, on_event=on_event)
          body = (await response.aread()).decode(errors="replace")
          failure = AiRequestError(f"{response.status_code} {body}", response.status_code)
          retry_after = response.headers.get("retry-after")
          if response.status_code < 500 and response.status_code not in _RETRIED_STATUSES:
            raise failure
      except httpx.ConnectError as err:
        # The one transport failure that cannot have streamed anything; a cut stream is the chat loop's to retry.
        failure, retry_after = _transport_error(err), None
      except httpx.HTTPError as err:
        raise _transport_error(err) from err
      if attempt == _MAX_RETRIES:
        raise failure
      await asyncio.sleep(_retry_delay(attempt, retry_after))
      attempt += 1


def _transport_error(err: httpx.HTTPError) -> AiRequestError:
  reason = "Request timed out" if isinstance(err, httpx.TimeoutException) else "network error"
  return AiRequestError(f"{reason}: {type(err).__name__} {err}".strip())


def _retry_delay(attempt: int, retry_after: str | None) -> float:
  """Seconds: the server's own Retry-After when it is a reasonable one, else exponential backoff with jitter."""
  try:
    asked = float(retry_after or 0)
  except ValueError:
    asked = 0.0
  if 0 < asked < 60:
    return asked
  return min(0.5 * 2**attempt, 8.0) * (1 - random.random() * 0.25)


async def assemble_message(lines: AsyncIterator[str], *, on_text: OnText, on_event: OnEvent) -> dict[str, Any]:
  """The Messages API's server-sent events put together to the message a plain request answers."""
  message: dict[str, Any] | None = None
  inputs: dict[int, str] = {}
  async for line in lines:
    if not line.startswith("data:"):
      continue  # the event names, blank separators and keep-alive comments
    data = line[5:].strip()
    if data == "[DONE]":
      break
    try:
      event = json_parse(data)
    except ValueError as err:
      raise AiRequestError("Unexpected event order, got an event that is not JSON") from err
    kind = event.get("type")
    if kind == "error" or "error" in event:
      # No status, and the event itself as the message, as the SDK throws it.
      raise AiRequestError(data)
    if kind == "message_start":
      message = {**event["message"], "content": []}
    elif message is None:
      if kind == "ping":
        continue
      raise AiRequestError(f'Unexpected event order, got {kind} before "message_start"')
    on_event(event)
    content: list[dict[str, Any]] = message["content"]
    if kind == "content_block_start":
      content.append(dict(event["content_block"]))
    elif kind == "content_block_delta":
      block, delta = content[event["index"]], event["delta"]
      match delta["type"]:
        case "text_delta":
          block["text"] += delta["text"]
          on_text(delta["text"])
        case "thinking_delta":
          block["thinking"] += delta["thinking"]
        case "signature_delta":
          block["signature"] = delta["signature"]
        case "input_json_delta":
          inputs[event["index"]] = inputs.get(event["index"], "") + delta["partial_json"]
    elif kind == "content_block_stop" and inputs.get(event["index"]):
      content[event["index"]]["input"] = _tool_input(inputs[event["index"]])
    elif kind == "message_delta":
      message.update(event["delta"])
    elif kind == "message_stop":
      return message
  if message is None:
    raise AiRequestError("request ended without sending any chunks")
  raise AiRequestError("stream ended without producing a Message with role=assistant")


def _tool_input(raw: str) -> dict[str, Any]:
  """A call cut off at max_tokens has incomplete input; the chat never runs it."""
  try:
    value = json_parse(raw)
  except ValueError:
    return {}
  return value if isinstance(value, dict) else {}


_cached: ClaudeClient | None = None


def get_anthropic() -> ClaudeClient:
  """getAnthropic: raises AiProviderUnsupportedError on a backend without Claude. The first call logs a misconfiguration, which
  would otherwise only surface as a failed stream; never a secret."""
  global _cached
  if _cached is not None:
    return _cached
  if has_ai_credentials():
    log.info("agent AI client init", provider=resolve_ai_provider(), keyPrefix=ai_credential_prefix())
  else:
    log.error("agent AI credentials not loaded from env", provider=resolve_ai_provider(), hasCredentials=False)
  _cached = ClaudeClient(create_ai_client())
  return _cached
