"""Port of src/app/api/support/ask/__tests__/route.test.ts (22 with its table cases): who may ask, what is refused before
the answer starts, and what the stream carries.

The TS mocked the assistant's modules (rate limit, conversation, turns, service, page texts) and so does this; its
failure sentences and the rollout switch are the owners' too, answered here as the TS has them until the agent module
lands. The company, the sandbox flag and the event log are real."""

import asyncio
import json
from collections.abc import Callable
from typing import Any, cast
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
import structlog
from api.agent import rollouts, support_inputs
from api.agent.support_inputs import EmptyModelAnswerError, HandoffOffer, SupportAskRequest, SupportAskResult, SupportConversation, SupportLimitResult
from api.ai.errors import AiRequestError
from api.ai.meter import AiSwitchedOffError
from api.ai.types import AiChatTurn, AiTextProgress, AiToolsProgress
from api.common.route_context import RouteContext, request_user
from api.models.user import User
from api.onboarding import service as onboarding
from api.tests.fixtures.pg import Seeded
from api.tests.ledger.owner_fakes import fake_if_stubbed, guard_sandbox
from api.tests.workspace.conftest import set_role, settings_row
from api.workspace import endpoints, support_ask
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CONVERSATION = "11111111-2222-4333-8444-555555555555"
QUESTION = "Var skapar jag en faktura?"
START = {"type": "start", "conversation_id": CONVERSATION}

type Answer = Callable[[SupportAskRequest], SupportAskResult]


class Assistant:
  """The assistant's modules, with what they were asked."""

  def __init__(self) -> None:
    self.companies: str = "*"
    self.configured = True
    self.limit = SupportLimitResult(ok=True)
    self.conversation: SupportConversation | None = SupportConversation(CONVERSATION, created=True)
    self.earlier: list[AiChatTurn] = []
    self.reply: Answer | Exception = lambda _request: SupportAskResult("Under Fakturor.", "m", None)
    # What was done, in order: limit, resolve, history, question, model, answer.
    self.steps: list[str] = []
    self.resolved: list[tuple[Any, ...]] = []
    self.asked: list[SupportAskRequest] = []
    self.stored: list[tuple[str, str]] = []

  def is_support_assistant_enabled(self, company_id: str | None) -> bool:
    return company_id is not None and (self.companies == "*" or company_id in self.companies.split(","))

  def get_ai_status(self) -> Any:
    return type("Status", (), {"configured": self.configured})

  async def check_support_rate_limit(self, _session: Any, _user_id: Any) -> SupportLimitResult:
    self.steps.append("limit")
    return self.limit

  async def resolve_support_conversation(self, _session: Any, *args: Any) -> SupportConversation | None:
    self.steps.append("resolve")
    self.resolved.append(args)
    return self.conversation

  async def load_chat_history(self, _session: Any, _conversation_id: str) -> list[AiChatTurn]:
    self.steps.append("history")
    return self.earlier

  async def persist_user_turn(self, _session: Any, conversation_id: str, question: str) -> None:
    self.steps.append("question")
    self.stored.append((conversation_id, question))

  async def persist_assistant_turn(self, _session: Any, conversation_id: str, answer: str) -> None:
    self.steps.append("answer")
    self.stored.append((conversation_id, answer))

  async def answer_support_question(self, request: SupportAskRequest) -> SupportAskResult:
    self.steps.append("model")
    self.asked.append(request)
    if isinstance(self.reply, Exception):
      raise self.reply
    return self.reply(request)

  def load_page_text_index(self) -> Any:
    return {"routes": {"/invoices/[id]": []}}

  def match_route(self, _index: Any, route: str) -> str | None:
    return "/invoices/[id]" if route.startswith("/invoices/") else None


# lib/agent/ask/errors.ts
def empty_answer_message(err: EmptyModelAnswerError, locale: str | None = None) -> str:
  return "Assistenten gav inget svar. Försök igen."


def provider_unavailable_message(locale: str | None = None) -> str:
  return "AI-tjänsten är tillfälligt otillgänglig. Försök igen om en stund."


def is_ai_provider_unavailable(err: BaseException) -> bool:
  status = getattr(err, "status", None)
  return isinstance(status, int) and (status == 429 or status >= 500)


@pytest.fixture
def assistant(monkeypatch: pytest.MonkeyPatch) -> Assistant:
  fake = Assistant()
  monkeypatch.setattr(rollouts, "is_support_assistant_enabled", fake.is_support_assistant_enabled)
  monkeypatch.setattr(endpoints, "get_ai_status", fake.get_ai_status)
  for name in (
    "check_support_rate_limit",
    "resolve_support_conversation",
    "load_chat_history",
    "persist_user_turn",
    "persist_assistant_turn",
    "answer_support_question",
    "load_page_text_index",
    "match_route",
  ):
    monkeypatch.setattr(support_inputs, name, getattr(fake, name))
  for failure in (empty_answer_message, provider_unavailable_message, is_ai_provider_unavailable):
    fake_if_stubbed(monkeypatch, support_inputs, failure.__name__, failure)
  fake_if_stubbed(monkeypatch, onboarding, "guard_sandbox", guard_sandbox)
  return fake


@pytest_asyncio.fixture(autouse=True)
async def _company(tenant: Seeded) -> None: ...


async def ask(client: httpx.AsyncClient, **over: Any) -> httpx.Response:
  return await client.post("/support/ask", json={"question": QUESTION, "route": "/invoices/abc", "locale": "sv", **over})


def events(response: httpx.Response) -> list[dict[str, Any]]:
  return [json.loads(line) for line in response.text.split("\n") if line]


async def feedback(session: AsyncSession, tenant: Seeded) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT data FROM event_log WHERE company_id = :c AND event_type = 'agent.feedback'"), {"c": tenant.company_id})
  return list(rows.scalars())


class TestRefusedBeforeTheAnswerStarts:
  async def test_401_when_not_signed_in(self, app: FastAPI, client: httpx.AsyncClient, assistant: Assistant) -> None:
    app.dependency_overrides[request_user] = lambda: None
    assert (await ask(client)).status_code == 401
    assert assistant.steps == []

  @pytest.mark.parametrize("companies", ["some-other-company", ""])
  async def test_409_for_a_company_the_assistant_is_not_switched_on_for_and_for_everyone_when_it_is_unset(
    self, client: httpx.AsyncClient, assistant: Assistant, companies: str
  ) -> None:
    assistant.companies = companies
    response = await ask(client)
    assert (response.status_code, response.json()["error"]["code"]) == (409, "SUPPORT_ASSISTANT_OFF")
    assert assistant.steps == []

  @pytest.mark.parametrize(
    "over",
    [
      pytest.param({"question": "   "}, id="an empty question"),
      pytest.param({"question": "x" * 4001}, id="a question that is too long"),
      pytest.param({"route": "https://evil.example/x"}, id="a route that is a URL"),
      pytest.param({"conversation_id": "abc"}, id="a conversation id that is no uuid"),
      pytest.param({"locale": "de"}, id="an unknown locale"),
    ],
  )
  async def test_400(self, client: httpx.AsyncClient, assistant: Assistant, over: dict[str, Any]) -> None:
    assert (await ask(client, **over)).status_code == 400
    assert assistant.steps == []

  async def test_is_refused_in_the_sandbox(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, assistant: Assistant) -> None:
    await settings_row(session, tenant, is_sandbox=True)
    response = await ask(client)
    assert (response.status_code, response.json()["sandbox_blocked"]) == (403, True)
    assert assistant.steps == []

  async def test_is_refused_for_the_invoicing_only_role(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, assistant: Assistant) -> None:
    await set_role(session, tenant, "invoicer")
    assert (await ask(client)).status_code == 403
    assert assistant.steps == []

  async def test_503_when_the_installation_has_no_ai_backend(self, client: httpx.AsyncClient, assistant: Assistant) -> None:
    assistant.configured = False
    response = await ask(client)
    assert (response.status_code, response.json()["error"]["code"]) == (503, "SUPPORT_ASSISTANT_UNCONFIGURED")
    assert assistant.steps == []

  async def test_429_at_the_question_limit_with_the_day_sentence_for_the_day_limit_and_stores_nothing(
    self, client: httpx.AsyncClient, assistant: Assistant
  ) -> None:
    assistant.limit = SupportLimitResult(ok=False, scope="day")
    response = await ask(client)
    assert (response.status_code, response.json()["error"]["code"]) == (429, "SUPPORT_ASSISTANT_RATE_LIMITED")
    assert response.json()["error"]["message"] == (
      "Du har nått dagens gräns för frågor till AI-assistenten. Skriv till supporten i stället, eller försök igen i morgon."
    )
    assistant.limit = SupportLimitResult(ok=False, scope="minute")
    assert (await ask(client)).json()["error"]["message"].startswith("För många frågor till AI-assistenten just nu.")
    assert assistant.steps == ["limit", "limit"]

  async def test_404_for_a_conversation_that_is_not_the_users_own_before_any_model_call(self, client: httpx.AsyncClient, assistant: Assistant) -> None:
    assistant.conversation = None
    response = await ask(client, conversation_id=CONVERSATION)
    assert (response.status_code, response.json()["error"]["code"]) == (404, "SUPPORT_ASSISTANT_CONVERSATION_NOT_FOUND")
    assert assistant.steps == ["limit", "resolve"]


class TestTheAnswer:
  async def test_streams_the_conversation_id_the_text_as_it_is_written_and_the_finished_answer(self, client: httpx.AsyncClient, assistant: Assistant) -> None:
    def reply(request: SupportAskRequest) -> SupportAskResult:
      assert request.on_progress is not None
      for progress in (AiTextProgress("Jag kollar."), AiToolsProgress(["read_page"]), AiTextProgress("Under Fakturor.")):
        request.on_progress(progress)
      return SupportAskResult("Under Fakturor.", "m", None)

    assistant.reply = reply
    response = await ask(client)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/x-ndjson; charset=utf-8"
    assert (response.headers["cache-control"], response.headers["x-accel-buffering"]) == ("no-store", "no")
    assert events(response) == [
      START,
      {"type": "text", "delta": "Jag kollar."},
      {"type": "tools", "names": ["read_page"]},
      {"type": "text", "delta": "Under Fakturor."},
      {"type": "done", "answer": "Under Fakturor.", "handoff": None},
    ]

  async def test_asks_as_the_signed_in_user_in_the_active_company_from_the_page_the_user_is_on(
    self, client: httpx.AsyncClient, tenant: Seeded, assistant: Assistant
  ) -> None:
    await ask(client)
    assert assistant.resolved == [(tenant.user_id, tenant.company_id, None, QUESTION, "/invoices/abc")]
    (asked,) = assistant.asked
    assert (asked.company_id, asked.user_id, asked.conversation_id) == (tenant.company_id, tenant.user_id, CONVERSATION)
    assert (asked.question, asked.route, asked.locale, asked.history) == (QUESTION, "/invoices/abc", "sv", [])

  async def test_stores_the_question_before_the_answer_is_asked_for_and_the_answer_after(self, client: httpx.AsyncClient, assistant: Assistant) -> None:
    await ask(client)
    assert assistant.steps == ["limit", "resolve", "question", "model", "answer"]
    assert assistant.stored == [(CONVERSATION, QUESTION), (CONVERSATION, "Under Fakturor.")]

  async def test_reads_the_earlier_turns_of_a_resumed_conversation_and_none_for_a_new_one(self, client: httpx.AsyncClient, assistant: Assistant) -> None:
    assistant.conversation = SupportConversation(CONVERSATION, created=False)
    assistant.earlier = [AiChatTurn("user", "Hej"), AiChatTurn("assistant", "Hej!")]
    await ask(client, conversation_id=CONVERSATION)
    assert assistant.resolved[0][2] == CONVERSATION
    assert assistant.asked[0].history == assistant.earlier

    assistant.conversation = SupportConversation(CONVERSATION, created=True)
    assistant.steps.clear()
    await ask(client)
    assert "history" not in assistant.steps

  async def test_carries_the_offer_of_a_person_and_records_it_without_a_word_of_the_users_or_the_models(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, assistant: Assistant
  ) -> None:
    offer = HandoffOffer("problem_report", "Kunden Anna Andersson kan inte skicka fakturan.")
    assistant.reply = lambda _request: SupportAskResult("Det kan supporten hjälpa dig med.", "m", offer)
    assert events(await ask(client))[-1] == {
      "type": "done",
      "answer": "Det kan supporten hjälpa dig med.",
      "handoff": {"reason": "problem_report", "summary": "Kunden Anna Andersson kan inte skicka fakturan."},
    }
    (recorded,) = await feedback(session, tenant)
    assert {k: recorded.get(k) for k in ("sentiment", "sessionId", "actorType", "suggestion")} == {
      "sentiment": "neutral",
      "sessionId": CONVERSATION,
      "actorType": "user",
      "suggestion": None,
    }
    # The page as its route pattern, never the record id; the reason, never the summary.
    assert recorded["context"] == "Supportassistenten hänvisade till en människa (problem_report) från /invoices/[id]."
    assert "Anna" not in json.dumps(recorded)
    assert "abc" not in recorded["context"]

  async def test_names_a_page_outside_the_menu_and_no_page_in_words(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, assistant: Assistant
  ) -> None:
    assistant.reply = lambda _request: SupportAskResult("Skriv till supporten.", "m", HandoffOffer("other", "x"))
    await ask(client, route="/hemlig/123")
    await client.post("/support/ask", json={"question": QUESTION})
    assert sorted(row["context"].split(" från ")[1] for row in await feedback(session, tenant)) == ["en sida utanför menyn.", "okänd sida."]

  async def test_records_nothing_when_the_assistant_simply_answered(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, assistant: Assistant
  ) -> None:
    await ask(client)
    assert await feedback(session, tenant) == []

  async def test_a_reader_that_leaves_does_not_stop_the_answer(self, session: AsyncSession, user: User, tenant: Seeded, assistant: Assistant) -> None:
    ctx = RouteContext("req_1", structlog.get_logger(), user, session, tenant.company_id)
    response = support_ask.stream_answer(ctx, conversation_id=CONVERSATION, question=QUESTION, route=None, locale="sv", history=[])
    reader = cast(Any, response.body_iterator)
    assert json.loads(await anext(reader)) == START
    (task,) = support_ask._running
    await reader.aclose()
    await asyncio.wait_for(task, 5)
    assert assistant.stored == [(CONVERSATION, "Under Fakturor.")]


class TestAFailedAnswer:
  async def test_ends_the_stream_with_what_to_do_when_the_model_gave_no_answer_and_stores_no_empty_answer(
    self, client: httpx.AsyncClient, assistant: Assistant
  ) -> None:
    assistant.reply = EmptyModelAnswerError("m")
    assert events(await ask(client)) == [START, {"type": "error", "message": "Assistenten gav inget svar. Försök igen.", "code": "empty_model_answer"}]
    assert assistant.stored == [(CONVERSATION, QUESTION)]

  async def test_says_to_wait_when_the_ai_provider_is_down(self, client: httpx.AsyncClient, assistant: Assistant) -> None:
    assistant.reply = AiRequestError("503", status=503)
    assert events(await ask(client))[1]["code"] == "ai_provider_unavailable"

  async def test_says_where_ai_is_switched_back_on_when_the_company_switched_it_off(self, client: httpx.AsyncClient, assistant: Assistant) -> None:
    assistant.reply = AiSwitchedOffError(str(uuid4()))
    assert events(await ask(client, locale="en"))[1] == {
      "type": "error",
      "code": "SUPPORT_ASSISTANT_AI_SWITCHED_OFF",
      "message": "AI is switched off for this company under Settings > Data sharing and AI. Write to support instead.",
    }
    assert "Inställningar > Datadelning och AI" in events(await ask(client))[1]["message"]

  async def test_ends_the_stream_with_a_generic_sentence_for_any_other_failure(self, client: httpx.AsyncClient, assistant: Assistant) -> None:
    assistant.reply = RuntimeError("boom")
    failed = events(await ask(client))[1]
    assert (failed["type"], failed["code"]) == ("error", "support_answer_failed")
    assert "boom" not in failed["message"]


async def test_the_assistants_values_are_the_ts_ones() -> None:
  # lib/agent/support/rate-limit.ts and lib/agent/ask/errors.ts at the pin.
  assert support_inputs.SUPPORT_DAY_LIMIT_MESSAGE["en"] == (
    "You have reached today's limit for questions to the AI assistant. Write to support instead, or try again tomorrow."
  )
  error = EmptyModelAnswerError("claude", truncated=True)
  assert (str(error), error.code, error.truncated) == ("Model claude returned an empty answer", "empty_model_answer", True)
  assert EmptyModelAnswerError("claude").truncated is False
