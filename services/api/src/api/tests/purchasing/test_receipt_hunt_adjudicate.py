"""Port of src/lib/receipt-hunt/__tests__/adjudicate.test.ts (purchasing.api.04) over
api.expenses.receipt_hunt.adjudicate.

The second opinion on pairs the arithmetic could not settle. These tests are about what the verdict may not do:
accept a pair nobody asked about, answer twice, or turn a failed call into approvals. A rejected pair simply does not
appear, which leaves the run where the formula left it. The TS mocked the AI client's messages.create; here the same
seam is create_ai_client, whose chat-completions call answers the forced tool."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from api.ai.config import DEFAULT_READING_CLAUDE_MODEL
from api.expenses.receipt_hunt import adjudicate as adjudicate_module
from api.expenses.receipt_hunt.adjudicate import UncertainPair, adjudicate

pytestmark = pytest.mark.asyncio


def tool_reply(arguments: Any) -> dict[str, Any]:
  return {"choices": [{"message": {"tool_calls": [{"id": "tu", "type": "function", "function": {"name": "verdicts", "arguments": json.dumps(arguments)}}]}}]}


class FakeAi:
  def __init__(self) -> None:
    self.reply: Any = None
    self.bodies: list[dict[str, Any]] = []

  @asynccontextmanager
  async def http(self) -> AsyncIterator["FakeAi"]:
    yield self

  async def post(self, path: str, *, json: dict[str, Any]) -> httpx.Response:
    self.bodies.append(json)
    if isinstance(self.reply, BaseException):
      raise self.reply
    return httpx.Response(200, json=self.reply, request=httpx.Request("POST", f"https://ai.test{path}"))


@pytest.fixture
def ai(monkeypatch: pytest.MonkeyPatch) -> FakeAi:
  fake = FakeAi()
  monkeypatch.setattr(adjudicate_module, "create_ai_client", lambda: fake)
  return fake


def pair(key: str = "t1::d1") -> UncertainPair:
  return {
    "key": key,
    "purchase": {"description": "VERCEL INC", "amount": 541.2, "currency": "SEK", "date": "2026-07-21"},
    "receipt": {"vendor": "Vercel Inc.", "total": 54.85, "currency": "USD", "sekTotal": 534.65, "date": "2026-07-14", "fileName": "Receipt-2955-0452.pdf"},
    "confidence": 0.62,
    "matchReasons": ["Belopp ±1%", "Handlare matchar"],
  }


async def test_returns_the_pairs_it_accepted_with_the_reason_a_human_will_read(ai: FakeAi) -> None:
  ai.reply = tool_reply({"verdicts": [{"key": "t1::d1", "accept": True, "reason": "Samma leverantör, beloppet stämmer efter växelkurs."}]})
  out = await adjudicate([pair()])
  assert len(out) == 1
  assert "växelkurs" in out[0]["reason"]


async def test_drops_a_pair_it_rejected_rather_than_proposing_it_anyway(ai: FakeAi) -> None:
  ai.reply = tool_reply({"verdicts": [{"key": "t1::d1", "accept": False, "reason": "Fakturan avser en annan månad."}]})
  assert await adjudicate([pair()]) == []


async def test_never_accepts_a_pair_nobody_asked_about(ai: FakeAi) -> None:
  # A key we did not send would attach a document to a purchase that was never weighed against it.
  ai.reply = tool_reply({"verdicts": [{"key": "invented::pair", "accept": True, "reason": "x"}]})
  assert await adjudicate([pair()]) == []


async def test_takes_the_first_answer_when_a_pair_is_answered_twice(ai: FakeAi) -> None:
  ai.reply = tool_reply({"verdicts": [{"key": "t1::d1", "accept": True, "reason": "ja"}, {"key": "t1::d1", "accept": False, "reason": "nej"}]})
  assert len(await adjudicate([pair()])) == 1


async def test_accepts_nothing_when_the_call_fails(ai: FakeAi) -> None:
  # The run is left exactly where the arithmetic left it.
  ai.reply = RuntimeError("bedrock timeout")
  assert await adjudicate([pair()]) == []


async def test_does_not_call_the_model_when_the_formula_settled_everything(ai: FakeAi) -> None:
  assert await adjudicate([]) == []
  assert ai.bodies == []


async def test_asks_about_the_whole_batch_in_one_call(ai: FakeAi) -> None:
  # The pairs are independent, but a run holds a handful and a call each would be latency for nothing.
  ai.reply = tool_reply({"verdicts": []})
  await adjudicate([pair("a::1"), pair("b::2"), pair("c::3")])
  assert len(ai.bodies) == 1
  # The reading tier, not the assistant's default model.
  assert ai.bodies[0]["model"].endswith(DEFAULT_READING_CLAUDE_MODEL)


async def test_shows_the_model_both_sides_of_the_amount_including_the_converted_one(ai: FakeAi) -> None:
  ai.reply = tool_reply({"verdicts": []})
  await adjudicate([pair()])
  sent = next(m["content"] for m in ai.bodies[0]["messages"] if m["role"] == "user")
  assert "534.65" in sent
  assert "541.2" in sent


async def test_accepts_a_verdict_list_the_model_sent_as_a_json_string(ai: FakeAi) -> None:
  ai.reply = tool_reply({"verdicts": json.dumps([{"key": "t1::d1", "accept": True, "reason": "ja"}])})
  assert len(await adjudicate([pair()])) == 1
