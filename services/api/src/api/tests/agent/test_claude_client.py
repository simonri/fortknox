"""The assistant's Claude client: the Messages API's event stream assembled as the Anthropic SDK assembled it for the chat, its
errors, and the SDK's retries of a refused request."""

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from api.agent.chat.run_turn import is_provider_overload, is_transient_stream_error
from api.agent.composer import client as claude
from api.agent.composer.client import OPUS_MODEL, SONNET_MODEL, ClaudeClient, get_anthropic
from api.ai.errors import AiRequestError
from api.ai.provider import AiClient, AiProviderUnsupportedError
from api.settings import settings

pytestmark = pytest.mark.asyncio

START = {"type": "message_start", "message": {"id": "m", "role": "assistant", "content": [], "stop_reason": None}}
STOP = {"type": "message_stop"}


def block(index: int, opened: dict[str, Any], *deltas: dict[str, Any]) -> list[dict[str, Any]]:
  return [
    {"type": "content_block_start", "index": index, "content_block": opened},
    *({"type": "content_block_delta", "index": index, "delta": delta} for delta in deltas),
    {"type": "content_block_stop", "index": index},
  ]


def sse(*events: dict[str, Any]) -> str:
  return ": OPENROUTER PROCESSING\n\n" + "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)


def text_deltas(*parts: str) -> list[dict[str, Any]]:
  return [{"type": "text_delta", "text": part} for part in parts]


ANSWER = sse(START, *block(0, {"type": "text", "text": ""}, *text_deltas("Hej", " då")), {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}, STOP)


class Backend(AiClient):
  """Answers its responses in turn, the last one repeating."""

  def __init__(self, *answers: httpx.Response | Exception) -> None:
    super().__init__("https://openrouter.test/api/v1", "key")
    self.answers = list(answers)
    self.requests: list[httpx.Request] = []

  def http(self) -> httpx.AsyncClient:
    def answer(request: httpx.Request) -> httpx.Response:
      self.requests.append(request)
      given = self.answers[min(len(self.requests), len(self.answers)) - 1]
      if isinstance(given, Exception):
        raise given
      return httpx.Response(given.status_code, content=given.content, headers=given.headers)

    return httpx.AsyncClient(base_url=self.base_url, headers=self.headers(), transport=httpx.MockTransport(answer))

  async def ask(self, on_event: Callable[[dict[str, Any]], None] = lambda _event: None) -> tuple[dict[str, Any], str]:
    said: list[str] = []
    message = await ClaudeClient(self).stream({"model": "m", "messages": []}, on_text=said.append, on_event=on_event)
    return message, "|".join(said)


@pytest.fixture(autouse=True)
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
  seen: list[float] = []

  async def sleep(seconds: float) -> None:
    seen.append(seconds)

  monkeypatch.setattr(claude.asyncio, "sleep", sleep)
  monkeypatch.setattr(claude.random, "random", lambda: 0)
  monkeypatch.setattr(claude, "_cached", None)
  return seen


def streamed(body: str) -> httpx.Response:
  return httpx.Response(200, text=body)


class TestStream:
  async def test_assembles_every_kind_of_block(self) -> None:
    body = sse(
      START,
      {"type": "ping"},
      *block(
        0, {"type": "thinking", "thinking": "", "signature": ""}, {"type": "thinking_delta", "thinking": "Hm"}, {"type": "signature_delta", "signature": "s"}
      ),
      *block(1, {"type": "text", "text": ""}, *text_deltas("Jag ", "hämtar")),
      *block(
        2,
        {"type": "tool_use", "id": "tu_1", "name": "t", "input": {}},
        {"type": "input_json_delta", "partial_json": '{"limit'},
        {"type": "input_json_delta", "partial_json": '": 3}'},
      ),
      *block(3, {"type": "tool_use", "id": "tu_2", "name": "u", "input": {}}),
      *block(4, {"type": "tool_use", "id": "tu_3", "name": "v", "input": {}}, {"type": "input_json_delta", "partial_json": '{"cut'}),
      {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 5}},
      STOP,
    )
    backend, events = Backend(streamed(body)), []
    message, said = await backend.ask(events.append)
    assert message["content"] == [
      {"type": "thinking", "thinking": "Hm", "signature": "s"},
      {"type": "text", "text": "Jag hämtar"},
      {"type": "tool_use", "id": "tu_1", "name": "t", "input": {"limit": 3}},
      {"type": "tool_use", "id": "tu_2", "name": "u", "input": {}},
      {"type": "tool_use", "id": "tu_3", "name": "v", "input": {}},
    ]
    assert message["stop_reason"] == "tool_use"
    assert said == "Jag |hämtar"
    assert events[0]["type"] == "message_start"
    # What the chat's tool chips are drawn from: the block as it was opened.
    assert [e["content_block"]["id"] for e in events if e["type"] == "content_block_start" and e["content_block"]["type"] == "tool_use"] == [
      "tu_1",
      "tu_2",
      "tu_3",
    ]

  async def test_posts_to_the_messages_api(self) -> None:
    backend = Backend(streamed(ANSWER))
    assert (await backend.ask())[1] == "Hej| då"
    (request,) = backend.requests
    assert str(request.url) == "https://openrouter.test/api/v1/messages"
    assert request.headers["authorization"] == "Bearer key"
    assert json.loads(request.content) == {"model": "m", "messages": [], "stream": True}

  async def test_an_error_event_keeps_its_json_and_reads_as_an_overload(self) -> None:
    event = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
    with pytest.raises(AiRequestError) as raised:
      await Backend(streamed(sse(START, event))).ask()
    assert json.loads(str(raised.value)) == event
    assert is_provider_overload(raised.value)
    assert is_transient_stream_error(raised.value)

  @pytest.mark.parametrize(
    ("body", "message"),
    [
      ("", "request ended without sending any chunks"),
      (sse(START), "stream ended without producing a Message with role=assistant"),
      (sse(STOP), "Unexpected event order, got message_stop"),
      ("data: {broken\n\n", "Unexpected event order"),
    ],
  )
  async def test_a_broken_stream_raises(self, body: str, message: str) -> None:
    backend = Backend(streamed(body))
    with pytest.raises(AiRequestError, match=message):
      await backend.ask()
    assert len(backend.requests) == 1


class TestRetries:
  @pytest.mark.parametrize("refused", [httpx.Response(429), httpx.Response(503), httpx.ConnectError("refused")])
  async def test_sends_a_refused_request_again(self, waits: list[float], refused: httpx.Response | Exception) -> None:
    backend = Backend(refused, refused, streamed(ANSWER))
    assert (await backend.ask())[1] == "Hej| då"
    assert waits == [0.5, 1.0]

  async def test_waits_as_long_as_the_server_asks(self, waits: list[float]) -> None:
    await Backend(httpx.Response(429, headers={"retry-after": "7"}), streamed(ANSWER)).ask()
    assert waits == [7.0]

  async def test_gives_up_after_two_retries_with_the_status(self) -> None:
    backend = Backend(httpx.Response(503, text="busy"))
    with pytest.raises(AiRequestError, match="503 busy") as raised:
      await backend.ask()
    assert raised.value.status == 503
    assert len(backend.requests) == 3

  async def test_does_not_repeat_a_bad_request_or_a_cut_connection(self) -> None:
    for refused, status in ((httpx.Response(400, text="bad"), 400), (httpx.ReadError("cut"), None)):
      backend = Backend(refused)
      with pytest.raises(AiRequestError) as raised:
        await backend.ask()
      assert raised.value.status == status
      assert len(backend.requests) == 1
      assert is_transient_stream_error(raised.value) is (status is None)


class TestGetAnthropic:
  async def test_keeps_one_client_for_openrouter(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AI_PROVIDER", "openrouter")
    assert get_anthropic() is get_anthropic()
    assert SONNET_MODEL.startswith("anthropic/claude-")
    assert OPUS_MODEL.startswith("anthropic/claude-")

  async def test_refuses_a_backend_without_claude(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AI_PROVIDER", "openai-compatible")
    with pytest.raises(AiProviderUnsupportedError):
      get_anthropic()
