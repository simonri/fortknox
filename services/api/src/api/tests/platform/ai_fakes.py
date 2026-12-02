"""A recorded chat-completions backend for the AI tests: every request the service sends is kept (its JSON body and
headers), and answers come from a queue, the last one repeating."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import pytest
from api.settings import settings

AI_SETTINGS = (
  "AI_PROVIDER",
  "AI_BASE_URL",
  "AI_API_KEY",
  "AI_MODEL",
  "AI_ASSISTANT_MODEL",
  "AI_HEAVY_MODEL",
  "AI_EXTRACTION_MODEL",
  "AI_CHEAP_MODEL",
  "AI_EXTRACTION_MAX_TOKENS",
  "AI_VISION",
  "AI_STRICT_JSON",
  "AI_PDF_MODE",
  "AI_PDF_MAX_PAGES",
  "AI_PDF_RASTERIZER_BIN",
  "AI_CALL_TIMEOUT_SECONDS",
  "OPENROUTER_API_KEY",
)


@contextmanager
def clean_ai_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
  for name in AI_SETTINGS:
    monkeypatch.setattr(settings, name, "")
  yield


def text_completion(
  text: str | None,
  *,
  finish_reason: str = "stop",
  usage: dict[str, Any] | None = None,
  tool_calls: list[dict[str, Any]] | None = None,
  native_finish_reason: str | None = None,
) -> dict[str, Any]:
  message: dict[str, Any] = {"role": "assistant", "content": text}
  if tool_calls:
    message["tool_calls"] = tool_calls
  choice: dict[str, Any] = {"index": 0, "message": message, "finish_reason": finish_reason}
  if native_finish_reason is not None:
    choice["native_finish_reason"] = native_finish_reason
  return {
    "choices": [choice],
    "usage": usage
    if usage is not None
    else {"prompt_tokens": 10, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 7, "cache_write_tokens": 0}},
  }


def sse_of(completion: dict[str, Any]) -> str:
  """A completion as OpenRouter streams it: each text part handed over in two pieces, the tool calls, then the finish
  reason and the usage in the last chunk."""
  choice = completion["choices"][0]
  message = choice["message"]
  chunks: list[dict[str, Any]] = [{"choices": [{"index": 0, "delta": {"role": "assistant"}}]}]
  text = message.get("content") or ""
  if text:
    half = -(-len(text) // 2)
    chunks += [{"choices": [{"index": 0, "delta": {"content": piece}}]} for piece in (text[:half], text[half:]) if piece]
  for index, call in enumerate(message.get("tool_calls") or []):
    chunks.append({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": index, **call}]}}]})
  last: dict[str, Any] = {"index": 0, "delta": {}, "finish_reason": choice["finish_reason"]}
  if "native_finish_reason" in choice:
    last["native_finish_reason"] = choice["native_finish_reason"]
  chunks.append({"choices": [last], "usage": completion.get("usage")})
  return "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + ": OPENROUTER PROCESSING\n\ndata: [DONE]\n\n"


def tool_call(call_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
  return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


class FakeBackend:
  def __init__(self) -> None:
    self.requests: list[httpx.Request] = []
    self.answers: list[dict[str, Any] | Exception] = [text_completion('{"ok":true}')]
    self.status = 200

  def queue(self, *answers: dict[str, Any] | Exception) -> None:
    self.answers = list(answers)

  @property
  def bodies(self) -> list[dict[str, Any]]:
    return [json.loads(r.content) for r in self.requests]

  def handler(self, request: httpx.Request) -> httpx.Response:
    self.requests.append(request)
    answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
    if isinstance(answer, Exception):
      raise answer
    if json.loads(request.content).get("stream"):
      return httpx.Response(self.status, text=sse_of(answer), headers={"content-type": "text/event-stream"})
    return httpx.Response(self.status, json=answer)

  def factory(self, base_url: str, headers: dict[str, str]) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=base_url, headers=headers, transport=httpx.MockTransport(self.handler))
