"""The facts an agent is given and the question behind each (agent.api.01): ports of
src/lib/agent-context/__tests__/remembered-facts.test.ts and src/lib/questions/__tests__/{answer-fact,fact-questions}.test.ts.
Left out: the read without `origin` and `client` before their migration, and a question read answering rows nobody asked
for: the SQL itself names the company, the status and the facts. That the answer doors save with answer_fact_content
is tested with them (app-answer.ts, agent.api.08)."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.agent.context import remembered_facts
from api.agent.context.remembered_facts import REMEMBERED_FACTS_CHAR_BUDGET, RememberedFact, last_session_sync, load_remembered_facts
from api.agent.questions import fact_questions
from api.agent.questions.answer_fact import ANSWER_LOCALES, answer_as_given, answer_fact_content, is_answer_fact_content
from api.agent.questions.fact_questions import answered_questions_of_facts
from api.companies.attribution import Creator
from api.settings import settings
from api.tests.agent.conftest import insert_row, second_company
from api.tests.fixtures.pg import Seeded, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

QUESTION = "Leverantören drog 4 990 kr den 3 november. Vad har ändrats?"
OPTIONS = [{"id": "more", "label": "Fler licenser"}, {"id": "annual", "label": "Årsbetalning"}]


async def fact(session: AsyncSession, tenant: Seeded, content: str, day: int = 1, **over: Any) -> str:
  values = {"company_id": tenant.company_id, "kind": "fact", "content": content, "source": "user_taught", "relevance_score": 0.8, **over}
  return await insert_row(session, "agent_memory", created_at=datetime(2026, 10, day, 8, tzinfo=UTC), **values)


@pytest.mark.asyncio
class TestLoadRememberedFacts:
  async def test_returns_every_active_fact_newest_first_with_who_taught_it(self, session: AsyncSession, tenant: Seeded) -> None:
    await session.execute(text("UPDATE profiles SET full_name = 'Anna Andersson' WHERE id = :u"), {"u": tenant.user_id})
    old = await fact(session, tenant, "Hyresavtal löper till 2027.")
    new = await fact(session, tenant, "Två anställda.", 2, created_by_user_id=tenant.user_id, origin="session_sync", client="chatgpt")
    await fact(session, tenant, "Dold.", 3, is_active=False)
    await fact(session, tenant, "Ersatt.", 4, superseded_by=new)
    await fact(session, tenant, "Annat företag.", 5, company_id=await second_company(session, tenant))
    result = await load_remembered_facts(session, tenant.company_id)
    assert result.truncated is False
    assert [f.fact_id for f in result.facts] == [new, old]
    first, second = result.facts
    assert (first.kind, first.content, first.relevance_score, first.origin, first.client) == ("fact", "Två anställda.", 0.8, "session_sync", "chatgpt")
    assert first.created_by == Creator(name="Anna Andersson", deleted=False)
    assert first.saved_at is not None and first.saved_at.startswith("2026-10-02T08:00:00")
    assert (second.origin, second.client, second.created_by) == (None, None, None)

  async def test_marks_a_deleted_account_as_deleted(self, session: AsyncSession, tenant: Seeded) -> None:
    gone = await insert_user(session)
    await session.execute(
      text("""
        INSERT INTO profiles (id, email, deleted_at, anonymized_at) VALUES (:u, 'x@test.invalid', now(), now())
        ON CONFLICT (id) DO UPDATE SET full_name = NULL, deleted_at = now(), anonymized_at = now()
      """),
      {"u": gone},
    )
    await fact(session, tenant, "Två anställda.", created_by_user_id=gone)
    [loaded] = (await load_remembered_facts(session, tenant.company_id)).facts
    assert loaded.created_by == Creator(name=None, deleted=True)

  async def test_keeps_the_newest_facts_that_fit_the_budget_and_reads_no_creator_beyond_them(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    third = int(REMEMBERED_FACTS_CHAR_BUDGET / 2.5)
    await session.execute(text("ALTER TABLE agent_memory DROP CONSTRAINT IF EXISTS agent_memory_content_check"))
    other = await insert_user(session)
    await fact(session, tenant, "c" * third, 1, created_by_user_id=other)
    kept = [await fact(session, tenant, "b" * third, 2), await fact(session, tenant, "a" * third, 3, created_by_user_id=tenant.user_id)]
    asked: list[Any] = []

    async def resolve(_session: AsyncSession, user_ids: list[Any]) -> dict[str, Creator]:
      asked.extend(user_ids)
      return {}

    monkeypatch.setattr(remembered_facts, "resolve_creators", resolve)
    result = await load_remembered_facts(session, tenant.company_id)
    assert ([f.fact_id for f in result.facts], result.truncated) == (kept[::-1], True)
    assert asked == [str(tenant.user_id), None]

  async def test_raises_when_the_read_fails(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remembered_facts, "GIVEN_FACTS", "no_such_column")
    with pytest.raises(RuntimeError, match="Failed to load agent memory: "):
      await load_remembered_facts(session, tenant.company_id)


class TestLastSessionSync:
  def fact(self, saved_at: str | None, origin: str) -> RememberedFact:
    return RememberedFact(fact_id="f", kind="fact", content="x", relevance_score=None, saved_at=saved_at, origin=origin, client=None, created_by=None)

  def test_is_the_newest_session_sync_fact_whatever_the_order(self) -> None:
    facts = [
      self.fact("2026-10-01T08:00:00Z", "session_sync"),
      self.fact("2026-10-20T08:00:00Z", "conversation"),
      self.fact("2026-10-09T08:00:00Z", "session_sync"),
    ]
    assert last_session_sync(facts) == "2026-10-09T08:00:00Z"

  def test_is_none_without_one(self) -> None:
    assert last_session_sync([self.fact("2026-10-20T08:00:00Z", "conversation"), self.fact(None, "session_sync")]) is None


class TestAnswerFact:
  def test_is_the_question_and_the_answer_in_one_sentence_in_the_language_of_the_answer(self) -> None:
    assert answer_fact_content(f" {QUESTION} ", " Årsbetalning ", "sv") == f"{QUESTION} Svar: Årsbetalning"
    assert answer_fact_content("What changed?", "Annual payment", "en") == "What changed? Answer: Annual payment"
    assert list(ANSWER_LOCALES) == ["sv", "en"]

  @pytest.mark.parametrize(
    ("content", "known"),
    [
      (f"{QUESTION} Svar: Årsbetalning", True),
      (f"{QUESTION} Answer: Årsbetalning", True),
      (f" {QUESTION} Svar: Årsbetalning\n", True),
      (f"{QUESTION} Svar: Årsbetalning, från 2027.", False),
      ("Leverantören tar betalt per år sedan november.", False),
      (f"{QUESTION} Svar: Fler licenser", False),
      ("", False),
    ],
  )
  def test_knows_the_sentence_an_answer_saved(self, content: str, known: bool) -> None:
    assert is_answer_fact_content(content, QUESTION, " Årsbetalning ") is known

  @pytest.mark.parametrize(
    ("option", "written", "answer"),
    [
      ("annual", None, "Årsbetalning"),
      (None, " Vi bytte abonnemang. ", "Vi bytte abonnemang."),
      ("gone", "Årsvis", "Årsvis"),
      (None, None, None),
      (None, "   ", None),
    ],
    ids=["the option's label", "the written text, trimmed", "an option no longer there", "a saved fact alone", "a blank text"],
  )
  def test_answer_as_given(self, option: str | None, written: str | None, answer: str | None) -> None:
    assert answer_as_given(answer_option=option, answer_text=written, options=OPTIONS) == answer


@pytest.mark.asyncio
class TestAnsweredQuestionsOfFacts:
  @pytest.fixture(autouse=True)
  def _on(self, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "COMPANY_QUESTIONS_COMPANY_IDS", str(tenant.company_id))

  async def question(self, session: AsyncSession, company_id: UUID, fact_id: str, day: int = 20, **over: Any) -> str:
    values = {
      "status": "answered",
      "question": QUESTION,
      "options": OPTIONS,
      "answered_at": datetime(2026, 11, day, 8, tzinfo=UTC),
      "answered_via": "app",
      **over,
    }
    return await insert_row(session, "company_questions", company_id=company_id, fact_id=fact_id, fingerprint=uuid4().hex * 2, **values)

  async def test_gives_the_label_of_the_chosen_option_or_the_written_text(self, session: AsyncSession, tenant: Seeded) -> None:
    option, written, alone, unasked = [await fact(session, tenant, f"Fakta {i}") for i in range(4)]
    await self.question(session, tenant.company_id, option, answer_option="annual")
    await self.question(session, tenant.company_id, written, answer_text=" Vi gick över till årsbetalning. ")
    await self.question(session, tenant.company_id, alone)
    assert await answered_questions_of_facts(session, str(tenant.company_id), [option, written, alone, unasked]) == {
      option: {"question": QUESTION, "answer": "Årsbetalning"},
      written: {"question": QUESTION, "answer": "Vi gick över till årsbetalning."},
    }

  async def test_reads_its_own_companys_answered_questions_only(self, session: AsyncSession, tenant: Seeded) -> None:
    other = await second_company(session, tenant)
    elsewhere, still_open, own = [await fact(session, tenant, f"Fakta {i}") for i in range(3)]
    await self.question(session, other, elsewhere, question="Ett annat företags fråga?", answer_option="more")
    await self.question(session, tenant.company_id, own, answer_option="annual")
    await insert_row(
      session, "company_questions", company_id=tenant.company_id, question=QUESTION, options=OPTIONS, fact_id=still_open, fingerprint=uuid4().hex * 2
    )
    found = await answered_questions_of_facts(session, str(tenant.company_id), [elsewhere, still_open, own])
    assert list(found) == [own]

  async def test_takes_the_earliest_answered_question_when_several_name_one_fact(self, session: AsyncSession, tenant: Seeded) -> None:
    one = await fact(session, tenant, "Fakta")
    await self.question(session, tenant.company_id, one, 21, question="Andra frågan?", answer_option="annual")
    await self.question(session, tenant.company_id, one, 20, question="Första frågan?", answer_option="more")
    assert await answered_questions_of_facts(session, str(tenant.company_id), [one]) == {one: {"question": "Första frågan?", "answer": "Fler licenser"}}

  async def test_reads_nothing_when_switched_off_or_without_a_fact(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    one = await fact(session, tenant, "Fakta")
    await self.question(session, tenant.company_id, one, answer_option="annual")
    assert await answered_questions_of_facts(session, str(tenant.company_id), [None, ""]) == {}
    monkeypatch.setattr(settings, "COMPANY_QUESTIONS_COMPANY_IDS", "")
    assert await answered_questions_of_facts(session, str(tenant.company_id), [one]) == {}

  async def test_adds_nothing_when_the_read_fails_and_asks_for_each_fact_once_a_hundred_per_read(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    asked: list[list[str]] = []

    class Recording:
      def begin_nested(self) -> Any:
        return session.begin_nested()

      async def execute(self, statement: Any, params: dict[str, Any]) -> Any:
        asked.append(params["fact_ids"])
        return await session.execute(statement, params)

    ids = [str(uuid4()) for _ in range(150)]
    assert await answered_questions_of_facts(Recording(), str(tenant.company_id), [*ids, ids[0]]) == {}  # type: ignore[arg-type]
    assert [len(chunk) for chunk in asked] == [100, 50]
    monkeypatch.setattr(fact_questions, "_ANSWERED", text("SELECT :company_id, :fact_ids FROM no_such_table"))
    assert await answered_questions_of_facts(session, str(tenant.company_id), ids) == {}
