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
  "OPENROUTER_API_KEY",
)


@contextmanager
def clean_ai_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
  for name in AI_SETTINGS:
    monkeypatch.setattr(settings, name, "")
  yield


def text_completion(
  text: str | None, *, finish_reason: str = "stop", usage: dict[str, Any] | None = None, tool_calls: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
  message: dict[str, Any] = {"role": "assistant", "content": text}
  if tool_calls:
    message["tool_calls"] = tool_calls
  return {
    "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
    "usage": usage
    if usage is not None
    else {"prompt_tokens": 10, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 7, "cache_write_tokens": 0}},
  }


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
    return httpx.Response(self.status, json=answer)

  def factory(self, base_url: str, headers: dict[str, str]) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=base_url, headers=headers, transport=httpx.MockTransport(self.handler))
