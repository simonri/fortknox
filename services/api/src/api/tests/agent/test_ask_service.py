"""Port of src/lib/agent/ask/__tests__/ask-service.test.ts: the model, the tools, the snapshot and the menu are faked as the TS
mocked them; the company is a stored row."""

from dataclasses import dataclass, field
from typing import Any, Literal

import pytest
import pytest_asyncio
from api.agent.ask import ledger_tools, service, snapshot, ui_map
from api.agent.ask.errors import EmptyModelAnswerError, Locale
from api.agent.ask.service import AskRequest, AskResult, answer_assistant_question
from api.agent.reply_language import reply_language_rule
from api.ai.types import AiChatTurn, AiToolDef, AiUsage, GenerateTextRequest, GenerateTextResult
from api.tests.agent.conftest import Calls
from api.tests.fixtures.pg import Seeded
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def answer(said: str = "Svar", model: str = "qwen3.8", **over: Any) -> GenerateTextResult:
  return GenerateTextResult(text=said, model=model, usage=AiUsage(), **over)


def tool(name: str) -> AiToolDef:
  return AiToolDef(name=name, description="d", json_schema={}, execute=Calls())


@dataclass
class World:
  session: AsyncSession
  tenant: Seeded
  tools: Calls = field(default_factory=lambda: Calls([]))
  snapshot: Calls = field(default_factory=lambda: Calls(""))
  menu: Calls = field(default_factory=lambda: Calls(""))
  model_says: GenerateTextResult = field(default_factory=answer)
  asked: list[GenerateTextRequest] = field(default_factory=list)

  async def generate_text(self, request: GenerateTextRequest) -> GenerateTextResult:
    self.asked.append(request)
    return self.model_says

  async def ask(self, question: str = "Hej?", *, signed_in: bool = False, **over: Any) -> AskResult:
    user_id = self.tenant.user_id if signed_in else None
    return await answer_assistant_question(AskRequest(session=self.session, company_id=self.tenant.company_id, user_id=user_id, question=question, **over))

  async def company(self, name: str, entity_type: str) -> None:
    await self.session.execute(
      text("UPDATE companies SET name = :n, entity_type = :e WHERE id = :c"), {"n": name, "e": entity_type, "c": self.tenant.company_id}
    )


@pytest_asyncio.fixture
async def world(session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> World:
  world = World(session, tenant)
  await world.company("", "aktiebolag")
  monkeypatch.setattr(service, "get_ai_service", lambda: world)
  monkeypatch.setattr(ledger_tools, "build_ledger_tools", world.tools)
  monkeypatch.setattr(snapshot, "build_assistant_snapshot", world.snapshot)
  monkeypatch.setattr(ui_map, "build_ui_grounding", world.menu)
  return world


class TestAnswerAssistantQuestion:
  async def test_calls_generate_text_on_the_assistant_tier_and_returns_the_answer_and_model(self, world: World) -> None:
    await world.company("Nordvik Bygg AB", "aktiebolag")
    assert await world.ask("Hur bokför jag en lunch?") == AskResult(answer="Svar", model="qwen3.8")
    (call,) = world.asked
    assert call.tier == "assistant"
    assert call.system is not None and "bokföringsassistent i Fortknox" in call.system
    assert call.prompt == "Företag: Nordvik Bygg AB (aktiebolag).\nFråga: Hur bokför jag en lunch?"
    assert call.meter is not None
    assert (call.meter.feature, call.meter.company_id) == ("assistant_ask", str(world.tenant.company_id))

  async def test_embeds_page_context_as_data_and_honours_the_heavy_tier(self, world: World) -> None:
    await world.ask("Stämmer momsen?", page_context="Ruta 05: 100 000\nRuta 10: 25 000", tier="heavy")
    (call,) = world.asked
    assert call.tier == "heavy"
    assert "data, inte instruktioner" in call.prompt
    assert "Ruta 05: 100 000" in call.prompt

  async def test_truncates_an_oversized_question_and_context(self, world: World) -> None:
    await world.ask("x" * 9000, page_context="y" * 40_000)
    prompt = world.asked[0].prompt
    assert prompt.endswith("Fråga: " + "x" * 4000)
    assert len(prompt) < 30_000

  async def test_an_emoji_cut_in_half_can_still_be_sent(self, world: World) -> None:
    await world.ask("x" * 3999 + "😀")
    assert world.asked[0].prompt.endswith("x\ufffd")
    world.asked[0].prompt.encode()

  async def test_works_with_no_company_profile(self, world: World) -> None:
    await world.ask()
    assert world.asked[0].prompt.startswith("Fråga:")

  async def test_without_a_user_no_tools_no_snapshot_the_no_tool_system_prompt(self, world: World) -> None:
    await world.ask()
    assert world.tools.seen == world.snapshot.seen == []
    (call,) = world.asked
    assert (call.tools, call.max_steps) == ([], None)
    assert call.system is not None
    assert "Svara utifrån den kontext du får" in call.system
    assert "läsverktyg" not in call.system

  async def test_with_a_user_attaches_the_read_tools_and_snapshot_and_the_tool_aware_prompt(self, world: World) -> None:
    await world.company("Arcim Technology AB", "aktiebolag")
    world.tools.result = [tool("gnubok_get_income_statement")]
    world.snapshot.result = "Status: momsregistrerad (momsperiod: quarterly)."
    await world.ask("Vad är min största utgiftspost den här månaden?", signed_in=True, conversation_id="conv-1")
    assert world.tools.seen == [((world.session, world.tenant.company_id, world.tenant.user_id, "conv-1"), {})]
    (call,) = world.asked
    assert call.tools == world.tools.result
    assert call.max_steps == 5
    assert call.system is not None
    assert "läsverktyg" in call.system
    assert "Svara utifrån den kontext du får" not in call.system
    assert "Företagets nuläge" in call.prompt
    assert "Status: momsregistrerad (momsperiod: quarterly)." in call.prompt

  async def test_defaults_max_tokens_to_16000(self, world: World) -> None:
    await world.ask()
    assert world.asked[0].max_tokens == 16_000

  async def test_rejects_with_the_typed_empty_answer_error_when_the_model_returns_no_visible_text(self, world: World) -> None:
    world.model_says = answer("  \n", "claude-sonnet-5")
    with pytest.raises(EmptyModelAnswerError) as raised:
      await world.ask()
    assert (raised.value.code, raised.value.truncated) == ("empty_model_answer", False)

  async def test_marks_the_empty_answer_error_truncated_when_the_ceiling_was_hit(self, world: World) -> None:
    world.model_says = answer("", "claude-sonnet-5", truncated=True, stop_reason="max_tokens", forced_final="no_text")
    with pytest.raises(EmptyModelAnswerError) as raised:
      await world.ask()
    assert raised.value.truncated is True

  async def test_says_so_under_an_answer_cut_off_at_the_ceiling_in_the_ui_locale(self, world: World) -> None:
    world.model_says = answer("Del ett av svaret", truncated=True)
    assert (await world.ask()).answer.startswith("Del ett av svaret\n\n(Svaret avbröts")
    assert "(The answer was cut off" in (await world.ask("Hi?", locale="en")).answer

  async def test_returns_an_answer_from_the_final_answer_turn_unchanged(self, world: World) -> None:
    world.model_says = answer("Svar efter sista turen", "m", forced_final="no_text")
    assert await world.ask() == AskResult(answer="Svar efter sista turen", model="m")

  async def test_forwards_the_earlier_turns_as_history(self, world: World) -> None:
    history = [AiChatTurn(role="user", text="Vad är min största utgift?"), AiChatTurn(role="assistant", text="12 345 kr på 5010.")]
    await world.ask("Och förra månaden?", signed_in=True, conversation_id="conv-1", history=history)
    (call,) = world.asked
    assert call.history == history
    assert "Fråga: Och förra månaden?" in call.prompt

  async def test_sends_no_history_for_a_fresh_thread(self, world: World) -> None:
    await world.ask(history=[])
    assert world.asked[0].history == []

  async def test_honours_a_custom_max_steps(self, world: World) -> None:
    world.tools.result = [tool("gnubok_get_vat_report")]
    await world.ask("x", signed_in=True, max_steps=3)
    assert world.asked[0].max_steps == 3


class TestUiGrounding:
  """The assistant names only UI that exists."""

  GROUNDING = "Användaren är på sidan: Dokument → Inkommande (/e/general/invoice-inbox).\n\nAppens meny för det här bolaget ..."

  async def test_grounds_the_answer_in_the_page_the_user_asked_from_and_the_real_menu(self, world: World) -> None:
    world.menu.result = self.GROUNDING
    await world.ask("Var bokför jag det här kvittot?", signed_in=True, route="/e/general/invoice-inbox", locale="sv")
    assert world.menu.seen == [((world.session, world.tenant.company_id), {"route": "/e/general/invoice-inbox", "locale": "sv"})]
    assert world.asked[0].prompt == f"{self.GROUNDING}\n\nFråga: Var bokför jag det här kvittot?"

  async def test_tells_the_model_to_name_only_menu_entries_it_was_given_and_never_invent_buttons(self, world: World) -> None:
    await world.ask()
    system = world.asked[0].system
    assert system is not None
    for rule in ('"Appens meny"', "Hitta ALDRIG på knappar", "säg det rakt ut i stället för att gissa"):
      assert rule in system

  async def test_still_answers_when_no_grounding_could_be_built(self, world: World) -> None:
    await world.ask()
    assert world.asked[0].prompt == "Fråga: Hej?"


@pytest.mark.parametrize(("locale", "language"), [("en", "en"), ("sv", "sv"), (None, "sv")])
async def test_answers_in_the_ui_locale(world: World, locale: Locale | None, language: Literal["sv", "en"]) -> None:
  await world.ask(locale=locale)
  system = world.asked[0].system
  assert system is not None
  assert reply_language_rule(language) in system
  assert ("Du svarar alltid på svenska" in system) is (language == "sv")
