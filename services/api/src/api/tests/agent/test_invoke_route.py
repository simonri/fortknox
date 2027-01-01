"""POST /api/agent/invoke (agent.api.01): a port of src/app/api/agent/__tests__/invoke.test.ts. The turn itself
(agent.api.04) and the intents (agent.api.05) are faked as the TS mocked them; memberships, conversations and the first
turn's reads are real rows."""

import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from api.agent import chat_endpoints
from api.agent.chat import run_turn
from api.agent.chat.run_turn import ChatTurn
from api.agent.intents import registry
from api.agent.intents.registry import AgentIntent, IntentAtoms, PromptTemplateInput
from api.rate_limit.agent import AgentLimitResult
from api.settings import settings
from api.tests.agent.conftest import Calls, colleague, conversation, insert_row, second_company, set_role
from api.tests.fixtures.pg import Seeded
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse

pytestmark = pytest.mark.asyncio

URL = "/agent/invoke"
INTENTS = {"general.help": "Assistenten", "vat.review": "Momsgranskning", "verifikation.draft": "Verifikation"}
OFF_SV = "Chatten är avstängd. Koppla din egen assistent, till exempel Claude, under Agenter > Koppla en agent."
OFF_EN = "The chat is switched off. Connect your own assistant, for example Claude, under Agents > Connect an agent."


@pytest_asyncio.fixture(autouse=True)
async def _company(tenant: Seeded) -> None: ...


@pytest.fixture(autouse=True)
def turn(monkeypatch: pytest.MonkeyPatch, ai_status: Callable[..., Any]) -> Calls:
  turn = Calls()
  monkeypatch.setattr(run_turn, "run_chat_turn", turn)
  monkeypatch.setattr(chat_endpoints, "get_ai_status", ai_status(configured=True, assistant_available=True))
  monkeypatch.setattr(settings, "ASSISTANT_CHAT_ENABLED", "")
  return turn


@pytest.fixture(autouse=True)
def prompts(monkeypatch: pytest.MonkeyPatch) -> list[PromptTemplateInput]:
  """The intents, whose prompt template records what it was given."""
  seen: list[PromptTemplateInput] = []

  async def capture(args: dict[str, Any], _ctx: Any) -> dict[str, Any]:
    if args.get("fail"):
      raise RuntimeError("boom")
    return {"args": args}

  def template(given: PromptTemplateInput) -> str:
    seen.append(given)
    return "templated first turn"

  def get_intent(intent_id: str) -> AgentIntent | None:
    if intent_id not in INTENTS:
      return None
    atoms = IntentAtoms(mode="declarative", horizontal=[], include_company_vertical=False, include_company_modifiers=False)
    return AgentIntent(
      id=intent_id, button_label="Fråga", sheet_title=INTENTS[intent_id], atoms=atoms, tools=[], model="m", capture=capture, prompt_template=template
    )

  monkeypatch.setattr(registry, "get_intent", get_intent)
  return seen


async def invoke(client: httpx.AsyncClient, headers: dict[str, str] | None = None, **over: Any) -> httpx.Response:
  return await client.post(URL, json={"intent_id": "general.help", "user_message": "Hej", **over}, headers=headers)


def lines(response: httpx.Response) -> list[dict[str, Any]]:
  return [json.loads(line) for line in response.text.splitlines()]


def ran(turn: Calls) -> ChatTurn:
  return turn.seen[-1][0][1]


async def thread_count(session: AsyncSession) -> int:
  return (await session.execute(text("SELECT count(*) FROM agent_conversations"))).scalar_one()


class TestRefusals:
  async def test_401_when_not_authenticated(self, anonymous: httpx.AsyncClient) -> None:
    assert (await invoke(anonymous)).status_code == 401

  async def test_429_with_retry_after(self, client: httpx.AsyncClient, turn: Calls, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chat_endpoints, "check_agent_rate_limit", Calls(AgentLimitResult(ok=False, retry_after_sec=42)))
    response = await invoke(client)
    assert (response.status_code, response.headers["Retry-After"]) == (429, "42")
    assert turn.seen == []

  @pytest.mark.parametrize(
    "over",
    [
      {"intent_id": ""},
      {"user_message": "x" * 20_001},
      {"conversation_id": "x"},
      {"intent_args": {"a": "x" * 20_000}},
      {"intent_args": []},
      {"context_ref": "x" * 201},
    ],
  )
  async def test_400_on_an_invalid_body(self, client: httpx.AsyncClient, turn: Calls, over: dict[str, Any]) -> None:
    assert (await invoke(client, **over)).status_code == 400
    assert turn.seen == []

  async def test_400_on_a_body_that_is_not_json(self, client: httpx.AsyncClient) -> None:
    assert (await client.post(URL, content=b"{")).status_code == 400

  async def test_400_for_an_unknown_intent(self, client: httpx.AsyncClient) -> None:
    response = await invoke(client, intent_id="nope")
    assert (response.status_code, response.json()) == (400, {"error": "Unknown intent: nope"})

  async def test_refuses_a_new_turn_in_a_conversation_whose_intent_is_retired(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, turn: Calls
  ) -> None:
    row_id = await conversation(session, tenant, intent_id="onboarding.intake")
    assert (await invoke(client, intent_id="onboarding.intake", conversation_id=row_id, user_message="Vi är två anställda.")).status_code == 400
    assert turn.seen == []

  async def test_503_ai_unconfigured_when_the_deployment_has_no_assistant_backend(
    self, client: httpx.AsyncClient, session: AsyncSession, turn: Calls, monkeypatch: pytest.MonkeyPatch, ai_status: Callable[..., Any]
  ) -> None:
    # An OpenAI-compatible endpoint is configured, but the chat loop does not speak it.
    monkeypatch.setattr(chat_endpoints, "get_ai_status", ai_status(configured=True, assistant_available=False))
    response = await invoke(client)
    assert (response.status_code, response.json()["code"]) == (503, "ai_unconfigured")
    assert turn.seen == [] and await thread_count(session) == 0

  async def test_403_without_the_ai_capability(self, client: httpx.AsyncClient, tenant: Seeded, turn: Calls, monkeypatch: pytest.MonkeyPatch) -> None:
    gate = Calls(JSONResponse({"error": "pay"}, status_code=403))
    monkeypatch.setattr(chat_endpoints, "require_capability", gate)
    assert (await invoke(client)).status_code == 403
    assert gate.seen[0][0][1:] == (tenant.company_id, "ai")
    assert turn.seen == []

  async def test_403_when_the_user_is_not_a_member_or_only_an_invoicer(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, turn: Calls
  ) -> None:
    for role in (None, "invoicer"):
      company_id = await second_company(session, tenant, role)
      assert (await invoke(client, company_id=str(company_id))).status_code == 403
    assert turn.seen == []

  async def test_404_when_resuming_another_users_another_companys_or_a_missing_conversation(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, turn: Calls
  ) -> None:
    theirs = await conversation(session, tenant, user_id=await colleague(session, tenant))
    elsewhere = await conversation(session, tenant, company_id=await second_company(session, tenant))
    for row_id in (theirs, elsewhere, str(uuid4())):
      response = await invoke(client, conversation_id=row_id)
      assert (response.status_code, response.json()) == (404, {"error": "Konversationen hittades inte."})
    assert turn.seen == []

  async def test_400_when_the_conversation_belongs_to_a_different_intent(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, turn: Calls
  ) -> None:
    response = await invoke(client, conversation_id=await conversation(session, tenant, intent_id="vat.review"))
    assert (response.status_code, response.json()) == (400, {"error": "Konversationen hör till ett annat sammanhang."})
    assert turn.seen == []


class TestTurn:
  async def test_runs_the_turn_when_the_caller_owns_the_conversation(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, turn: Calls
  ) -> None:
    await session.execute(text("UPDATE companies SET name = 'Nordvik Bygg AB' WHERE id = :c"), {"c": tenant.company_id})
    await session.execute(text("UPDATE profiles SET full_name = 'Johan Nordvik' WHERE id = :u"), {"u": tenant.user_id})
    turn.result = lambda _session, turn: turn.emit({"kind": "text", "text": "Hej å"})
    row_id = await conversation(session, tenant)
    response = await invoke(client, conversation_id=row_id, user_message_hidden=True)
    assert response.status_code == 200
    assert response.headers["Content-Type"] == "application/x-ndjson; charset=utf-8"
    assert (response.headers["Cache-Control"], response.headers["X-Accel-Buffering"]) == ("no-store", "no")
    assert lines(response) == [{"kind": "conversation", "conversation_id": row_id}, {"kind": "text", "text": "Hej å"}]
    assert len(turn.seen) == 1
    given = ran(turn)
    assert (given.user_id, given.company_id, given.conversation_id) == (tenant.user_id, tenant.company_id, row_id)
    assert (given.company_name, given.first_name) == ("Nordvik Bygg AB", "Johan")
    assert (given.user_message, given.user_message_hidden, given.profile_summary_loaded) == ("Hej", True, False)
    assert await thread_count(session) == 1

  @pytest.mark.parametrize(("role", "read_only"), [("viewer", True), ("member", False)])
  async def test_gives_a_viewer_a_read_only_turn_and_a_writer_a_full_one(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, turn: Calls, role: str, read_only: bool
  ) -> None:
    await set_role(session, tenant, role)
    assert (await invoke(client)).status_code == 200
    assert (ran(turn).read_only, ran(turn).role) == (read_only, role)

  async def test_creates_the_conversation_named_after_the_intent(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, turn: Calls) -> None:
    response = await invoke(client, intent_id="vat.review", context_ref="report:vat")
    [row] = await session.execute(text("SELECT id, company_id, user_id, intent_id, context_ref, title FROM agent_conversations"))
    assert tuple(row)[1:] == (tenant.company_id, tenant.user_id, "vat.review", "report:vat", "Momsgranskning")
    assert lines(response)[0] == {"kind": "conversation", "conversation_id": str(row.id)}
    assert (ran(turn).user_message, ran(turn).user_message_hidden) == ("Hej", False)

  async def test_hands_the_first_turns_profile_summary_to_the_turn(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, turn: Calls, prompts: list[PromptTemplateInput]
  ) -> None:
    await session.execute(text("INSERT INTO agent_profiles (company_id, profile_summary) VALUES (:c, 'Byggkonsult, K2')"), {"c": tenant.company_id})
    fact = {"company_id": tenant.company_id, "kind": "fact", "source": "user_taught", "relevance_score": 0.5}
    await insert_row(session, "agent_memory", content="Oläst", **fact)
    await insert_row(session, "agent_memory", content="Läst", last_accessed_at=datetime(2026, 7, 1, tzinfo=UTC), **fact)
    await insert_row(session, "agent_memory", content="Viktigast", **{**fact, "relevance_score": 1})
    await insert_row(session, "agent_memory", content="Dold", is_active=False, **fact)

    await client.post(URL, json={"intent_id": "general.help", "intent_args": {"transaction_id": "t"}})
    given = ran(turn)
    assert (given.preloaded_profile_summary, given.profile_summary_loaded) == ("Byggkonsult, K2", True)
    assert (given.user_message, given.user_message_hidden) == ("templated first turn", True)
    [prompt] = prompts
    assert prompt.captured == {"args": {"transaction_id": "t"}}
    assert prompt.profile_summary == "Byggkonsult, K2"
    assert [memory["content"] for memory in prompt.active_memory] == ["Viktigast", "Läst", "Oläst"]

  async def test_500_when_the_pages_context_cannot_be_read(self, client: httpx.AsyncClient, turn: Calls) -> None:
    response = await invoke(client, user_message=None, intent_args={"fail": True})
    assert response.status_code == 500
    assert response.json()["error"].startswith("Capture failed: ")
    assert turn.seen == []

  async def test_a_failed_turn_ends_the_stream_with_a_friendly_error(self, client: httpx.AsyncClient, turn: Calls) -> None:
    turn.result = RuntimeError("AccessDeniedException: arn:aws:bedrock")
    response = await invoke(client)
    assert response.status_code == 200
    last = lines(response)[-1]
    assert last == {"kind": "error", "message": run_turn.friendly_model_error(turn.result)}
    assert "arn:aws" not in last["message"]

  @pytest.mark.parametrize(("cookie", "expected"), [("gnubok-locale=en", "en"), ("gnubok-locale=sv", "sv"), ("a=b; gnubok-locale=en", "en"), (None, "sv")])
  async def test_hands_the_turn_the_locale_the_app_renders_in(self, client: httpx.AsyncClient, turn: Calls, cookie: str | None, expected: str) -> None:
    await invoke(client, headers={"cookie": cookie} if cookie else None)
    assert ran(turn).locale == expected


class TestChatSwitch:
  @pytest.fixture
  def off(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ASSISTANT_CHAT_ENABLED", "false")

  async def test_still_401_when_not_authenticated(self, anonymous: httpx.AsyncClient, off: None) -> None:
    assert (await invoke(anonymous)).status_code == 401

  async def test_still_400_on_an_invalid_body_and_for_an_unknown_intent(self, client: httpx.AsyncClient, off: None) -> None:
    assert (await invoke(client, intent_id="")).status_code == 400
    assert (await invoke(client, intent_id="nope")).status_code == 400

  @pytest.mark.parametrize("over", [{}, {"intent_id": "verifikation.draft", "conversation_id": "11111111-1111-4111-8111-111111111111"}])
  async def test_answers_409_for_every_intent_and_runs_no_turn(
    self, client: httpx.AsyncClient, session: AsyncSession, turn: Calls, off: None, over: dict[str, Any]
  ) -> None:
    response = await invoke(client, **over)
    assert response.status_code == 409
    error = response.json()["error"]
    assert (error["code"], error["message"], error["message_en"]) == ("ASSISTANT_CHAT_OFF", OFF_SV, OFF_EN)
    assert turn.seen == [] and await thread_count(session) == 0

  @pytest.mark.parametrize(
    ("kept", "until", "member", "status"),
    [(True, "", True, 200), (False, "", True, 409), (False, "", False, 403), (True, "2000-01-31", True, 409)],
    ids=["kept", "another company", "a non-member learns nothing of the list", "after the last day"],
  )
  async def test_some_companies_keep_it(
    self,
    client: httpx.AsyncClient,
    session: AsyncSession,
    tenant: Seeded,
    turn: Calls,
    off: None,
    monkeypatch: pytest.MonkeyPatch,
    kept: bool,
    until: str,
    member: bool,
    status: int,
  ) -> None:
    company_id = await second_company(session, tenant, "owner" if member else None)
    monkeypatch.setattr(settings, "ASSISTANT_CHAT_COMPANY_IDS", str(company_id if kept else uuid4()))
    monkeypatch.setattr(settings, "ASSISTANT_CHAT_UNTIL", until)
    assert (await invoke(client, company_id=str(company_id))).status_code == status
    assert len(turn.seen) == (1 if status == 200 else 0)

  @pytest.mark.parametrize("value", ["", "true", "1", "anything"])
  async def test_on(self, client: httpx.AsyncClient, turn: Calls, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setattr(settings, "ASSISTANT_CHAT_ENABLED", value)
    assert (await invoke(client)).status_code == 200
    assert len(turn.seen) == 1
