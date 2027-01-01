"""What the assistant remembers (agent.api.01): ports of src/app/api/agent/__tests__/memory.test.ts and
memory/__tests__/{route,given-facts}.test.ts, and of src/lib/agent-context/__tests__/remembered-facts' rule as the list
reads it, over real rows."""

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from api.agent.context.agent_picture import load_agent_activity
from api.agent.context.remembered_facts import GIVEN_FACTS, load_remembered_facts
from api.agent.questions import fact_questions
from api.companies import attribution
from api.settings import settings
from api.tests.agent.conftest import insert_row, leave_company, scalars, second_company, set_role
from api.tests.fixtures.pg import Seeded, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/agent/memory"
AGENT_PICTURE = pytest.mark.needs_stub("api.agent.context.agent_picture.load_agent_activity (agent.api.15)")
PICTURE_READ_AT = datetime(2026, 3, 4, 9, tzinfo=UTC)
QUESTION = "Leverantören drog 4 990 kr den 3 november. Vad har ändrats?"


@pytest_asyncio.fixture(autouse=True)
async def _company(tenant: Seeded) -> None: ...


async def memory(session: AsyncSession, tenant: Seeded, content: str = "Räkenskapsår jan-dec", **over: Any) -> str:
  values = {"company_id": tenant.company_id, "kind": "fact", "content": content, "source": "agent_learned", "relevance_score": 0.8, **over}
  return await insert_row(session, "agent_memory", **values)


async def listed(client: httpx.AsyncClient, **params: Any) -> list[dict[str, Any]]:
  response = await client.get(URL, params=params)
  assert response.status_code == 200
  return response.json()["data"]


def assert_read_only(response: httpx.Response) -> None:
  assert response.status_code == 403
  error = response.json()["error"]
  assert (error["code"], error["details"]["code"]) == ("FORBIDDEN", "ROLE_READ_ONLY")


@pytest.mark.parametrize(("method", "path"), [("GET", URL), ("POST", URL), ("PATCH", f"{URL}/mem-1")])
async def test_401_when_not_authenticated(anonymous: httpx.AsyncClient, method: str, path: str) -> None:
  assert (await anonymous.request(method, path, json={} if method != "GET" else None)).status_code == 401


class TestList:
  @pytest.mark.parametrize("params", [{"kind": "gossip"}, {"limit": "0"}, {"limit": "201"}, {"given": "1"}])
  async def test_400_for_an_invalid_query(self, client: httpx.AsyncClient, params: dict[str, str]) -> None:
    assert (await client.get(URL, params=params)).status_code == 400

  async def test_400_when_no_active_company(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    await leave_company(session, tenant)
    assert (await client.get(URL)).status_code == 400

  async def test_returns_rows_for_the_active_company(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    row_id = await memory(session, tenant, source="composer", relevance_score=0.8)
    await memory(session, tenant, company_id=await second_company(session, tenant))
    [row] = await listed(client)
    assert {k: v for k, v in row.items() if not k.endswith("_at")} == {
      "id": row_id,
      "kind": "fact",
      "content": "Räkenskapsår jan-dec",
      "source": "composer",
      "source_ref": None,
      "relevance_score": 0.8,
      "is_pinned": False,
      "is_active": True,
      "created_by_user_id": None,
      "client": None,
      "created_by": None,
      "answered_question": None,
    }

  async def test_pinned_first_then_relevance_then_the_latest_read(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    at = datetime(2026, 7, 1, tzinfo=UTC)
    low = await memory(session, tenant, relevance_score=0.2)
    never_read = await memory(session, tenant)
    read = await memory(session, tenant, last_accessed_at=at)
    pinned = await memory(session, tenant, relevance_score=0.1, is_pinned=True)
    hidden = await memory(session, tenant, is_active=False, is_pinned=True)
    assert [r["id"] for r in await listed(client, include_dismissed="true")] == [pinned, read, never_read, low, hidden]
    assert [r["id"] for r in await listed(client, limit=2)] == [pinned, read]

  async def test_kind_filters(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    await memory(session, tenant)
    preference = await memory(session, tenant, kind="preference")
    assert [r["id"] for r in await listed(client, kind="preference")] == [preference]

  async def test_names_who_saved_each_fact_never_by_email(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    named, unnamed, deleted = [await insert_user(session) for _ in range(3)]
    for user_id, name, gone in ((named, " Anna Andersson ", None), (unnamed, "  ", None), (deleted, None, datetime(2026, 10, 1, tzinfo=UTC))):
      await session.execute(
        text("""
          INSERT INTO profiles (id, email, full_name, deleted_at, anonymized_at) VALUES (:id, :email, :name, :gone, :gone)
          ON CONFLICT (id) DO UPDATE SET full_name = EXCLUDED.full_name, deleted_at = EXCLUDED.deleted_at, anonymized_at = EXCLUDED.anonymized_at
        """),
        {"id": user_id, "email": "hemlig@test.invalid", "name": name, "gone": gone},
      )
    ids = {who: await memory(session, tenant, created_by_user_id=who) for who in (named, unnamed, deleted, None)}
    response = await client.get(URL)
    found = {row["id"]: row["created_by"] for row in response.json()["data"]}
    assert found == {
      ids[named]: {"name": "Anna Andersson", "deleted": False},
      ids[unnamed]: {"name": None, "deleted": False},
      ids[deleted]: {"name": None, "deleted": True},
      ids[None]: None,
    }
    assert "test.invalid" not in response.text

  async def test_never_labels_a_creator_deleted_when_the_profiles_read_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await memory(session, tenant, created_by_user_id=tenant.user_id)

    def boom(*_: Any) -> None:
      raise RuntimeError("boom")

    monkeypatch.setattr(attribution, "select", boom)
    [row] = await listed(client)
    assert row["created_by"] == {"name": None, "deleted": False}

  async def test_does_not_require_write_permission_for_read(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    await set_role(session, tenant, "viewer")
    assert await listed(client) == []


class TestGivenFacts:
  """One rule for the facts an agent is given: the list with ?given=true and the briefing read the same rows."""

  @pytest_asyncio.fixture
  async def rows(self, session: AsyncSession, tenant: Seeded) -> dict[str, str]:
    """Every state a memory row can be in, and one row of another company."""
    newer = await memory(session, tenant, "newer", created_at=datetime(2026, 3, 3, tzinfo=UTC))
    old = {"created_at": datetime(2026, 3, 1, tzinfo=UTC)}
    ids = {
      "newer": newer,
      "current": await memory(session, tenant, "current", **old),
      # Hidden by a person: not given, and it can be brought back.
      "hidden": await memory(session, tenant, "hidden", is_active=False, **old),
      # Replaced by `newer`: hidden when it was replaced.
      "replaced": await memory(session, tenant, "replaced", is_active=False, superseded_by=newer, **old),
      # Replaced by `newer`, then shown again: still replaced.
      "replaced-shown-again": await memory(session, tenant, "replaced-shown-again", superseded_by=newer, **old),
    }
    await memory(session, tenant, "other-company", company_id=await second_company(session, tenant))
    return ids

  @pytest.mark.parametrize(
    ("params", "expected"),
    [
      ({"given": "true"}, ["current", "newer"]),
      ({"given": "true", "include_dismissed": "true"}, ["current", "hidden", "newer"]),
      ({}, ["current", "newer", "replaced-shown-again"]),
      ({"include_dismissed": "true"}, ["current", "hidden", "newer", "replaced", "replaced-shown-again"]),
      ({"given": "false"}, ["current", "newer", "replaced-shown-again"]),
    ],
  )
  async def test_lists(self, client: httpx.AsyncClient, rows: dict[str, str], params: dict[str, str], expected: list[str]) -> None:
    assert sorted(row["content"] for row in await listed(client, **params)) == expected

  async def test_the_briefing_reads_the_same_rows(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, rows: dict[str, str]) -> None:
    facts = (await load_remembered_facts(session, tenant.company_id)).facts
    assert [fact.fact_id for fact in facts] == [rows["newer"], rows["current"]]
    assert sorted(fact.fact_id for fact in facts) == sorted(row["id"] for row in await listed(client, given="true"))

  async def test_a_count_read_through_the_rule_is_the_same_number(self, session: AsyncSession, tenant: Seeded, rows: dict[str, str]) -> None:
    sql = f"SELECT count(*) FROM agent_memory WHERE company_id = :company_id AND {GIVEN_FACTS}"
    assert await scalars(session, sql, company_id=tenant.company_id) == [2]

  @AGENT_PICTURE
  async def test_the_agent_picture_does_not_count_a_replaced_row(self, session: AsyncSession, tenant: Seeded, rows: dict[str, str]) -> None:
    activity = await load_agent_activity(session, tenant.company_id, PICTURE_READ_AT)
    assert activity.memory_facts == 2

  @AGENT_PICTURE
  async def test_the_agent_pictures_count_is_the_length_of_the_list_and_of_the_briefing(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, rows: dict[str, str]
  ) -> None:
    given = await listed(client, given="true")
    facts = (await load_remembered_facts(session, tenant.company_id)).facts
    activity = await load_agent_activity(session, tenant.company_id, PICTURE_READ_AT)
    assert sorted(row["id"] for row in given) == sorted(fact.fact_id for fact in facts)
    assert activity.memory_facts == len(given) == 2


class TestAnsweredQuestion:
  async def question(self, session: AsyncSession, tenant: Seeded, fact_id: str, **over: Any) -> str:
    values = {
      "company_id": tenant.company_id,
      "status": "answered",
      "question": QUESTION,
      "options": [{"id": "more", "label": "Fler licenser"}, {"id": "annual", "label": "Årsbetalning"}],
      "answered_at": datetime(2026, 11, 20, 8, tzinfo=UTC),
      "answered_via": "app",
      "fact_id": fact_id,
      "fingerprint": uuid4().hex * 2,
      **over,
    }
    return await insert_row(session, "company_questions", **values)

  async def answers(self, client: httpx.AsyncClient) -> dict[str, Any]:
    return {row["id"]: row["answered_question"] for row in await listed(client)}

  async def test_adds_the_question_and_the_answer_as_the_person_gave_it(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "COMPANY_QUESTIONS_COMPANY_IDS", str(tenant.company_id))
    option = await memory(session, tenant, f"{QUESTION} Svar: Årsbetalning")
    written = await memory(session, tenant, "Varför två hyror i oktober? Svar: Vi betalade november i förskott.")
    plain = await memory(session, tenant)
    await self.question(session, tenant, option, answer_option="annual")
    await self.question(session, tenant, written, question="Varför två hyror i oktober?", answer_text=" Vi betalade november i förskott. ")
    assert await self.answers(client) == {
      option: {"question": QUESTION, "answer": "Årsbetalning"},
      written: {"question": "Varför två hyror i oktober?", "answer": "Vi betalade november i förskott."},
      plain: None,
    }
    # The stored text is handed on as it is.
    assert f"{QUESTION} Svar: Årsbetalning" in [row["content"] for row in await listed(client)]

  async def test_adds_nothing_from_another_company_or_from_a_question_answered_by_a_saved_fact_alone(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "COMPANY_QUESTIONS_COMPANY_IDS", "*")
    first, second = await memory(session, tenant), await memory(session, tenant, "Leverantören tar betalt per år.")
    await self.question(session, tenant, first, company_id=await second_company(session, tenant), answer_option="annual")
    await self.question(session, tenant, second)
    assert await self.answers(client) == {first: None, second: None}

  async def test_lists_the_rows_when_the_questions_cannot_be_read(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "COMPANY_QUESTIONS_COMPANY_IDS", "*")
    row_id = await memory(session, tenant)
    assert await self.answers(client) == {row_id: None}
    await self.question(session, tenant, row_id, answer_option="annual")
    monkeypatch.setattr(fact_questions, "_ANSWERED", text("SELECT :company_id, :fact_ids FROM no_such_table"))
    assert await self.answers(client) == {row_id: None}

  async def test_reads_no_question_for_a_company_the_list_is_not_switched_on_for(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "COMPANY_QUESTIONS_COMPANY_IDS", str(uuid4()))
    row_id = await memory(session, tenant)
    await self.question(session, tenant, row_id, answer_option="annual")
    assert await self.answers(client) == {row_id: None}


class TestCreate:
  @pytest.mark.parametrize(
    "body",
    [{}, {"content": "x"}, {"content": "x" * 2001}, {"content": "Ett minne", "kind": "gossip"}, {"content": "Ett minne", "relevance_score": 1.1}],
  )
  async def test_400_for_an_invalid_body(self, client: httpx.AsyncClient, session: AsyncSession, body: dict[str, Any]) -> None:
    assert (await client.post(URL, json=body)).status_code == 400
    assert await scalars(session, "SELECT id FROM agent_memory") == []

  async def test_blocks_viewers(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    await set_role(session, tenant, "viewer")
    assert_read_only(await client.post(URL, json={"content": "Ett minne"}))

  @pytest.mark.parametrize("role", ["viewer", None])
  async def test_refuses_a_target_company_the_caller_may_not_write_in(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, role: str | None
  ) -> None:
    company_id = await second_company(session, tenant, role)
    assert_read_only(await client.post(URL, json={"company_id": str(company_id), "content": "Ett minne"}))
    assert await scalars(session, "SELECT id FROM agent_memory") == []

  async def test_inserts_and_returns_the_row(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    await session.execute(text("UPDATE profiles SET full_name = 'Anna Andersson' WHERE id = :id"), {"id": tenant.user_id})
    response = await client.post(URL, json={"content": "Ett minne", "source_ref": "chat:1"})
    assert response.status_code == 200
    data = response.json()["data"]
    assert (data["kind"], data["source"], data["source_ref"], data["relevance_score"], data["is_active"]) == ("fact", "user_taught", "chat:1", 1.0, True)
    assert data["created_by_user_id"] == str(tenant.user_id)
    assert data["created_by"] == {"name": "Anna Andersson", "deleted": False}
    assert await scalars(session, "SELECT company_id FROM agent_memory WHERE id = CAST(:id AS uuid)", id=data["id"]) == [tenant.company_id]

  async def test_inserts_in_another_company_the_caller_writes_in(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    company_id = await second_company(session, tenant, "member")
    assert (await client.post(URL, json={"company_id": str(company_id), "content": "Ett minne", "kind": "preference"})).status_code == 200
    assert await scalars(session, "SELECT company_id FROM agent_memory") == [company_id]


class TestUpdate:
  @pytest.mark.parametrize("body", [{}, {"content": "x"}, {"is_pinned": None}])
  async def test_400_for_an_empty_or_invalid_body(self, client: httpx.AsyncClient, body: dict[str, Any]) -> None:
    assert (await client.patch(f"{URL}/{uuid4()}", json=body)).status_code == 400

  async def test_blocks_viewers(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    row_id = await memory(session, tenant)
    await set_role(session, tenant, "viewer")
    assert_read_only(await client.patch(f"{URL}/{row_id}", json={"is_pinned": True}))

  async def test_404_when_it_is_missing_or_the_user_has_no_membership_in_its_company(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded
  ) -> None:
    elsewhere = await memory(session, tenant, company_id=await second_company(session, tenant, role=None))
    for row_id in (str(uuid4()), "mem-1", elsewhere):
      response = await client.patch(f"{URL}/{row_id}", json={"is_pinned": True})
      assert response.status_code == 404
      assert response.json() == {"error": {"code": "MEMORY_NOT_FOUND", "message": "Minnet hittades inte.", "message_en": "Memory not found."}}
    assert await scalars(session, "SELECT is_pinned FROM agent_memory") == [False]

  async def test_pins_edits_and_dismisses_a_row(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    row_id = await memory(session, tenant)
    data = (await client.patch(f"{URL}/{row_id}", json={"is_pinned": True})).json()["data"]
    assert (data["id"], data["is_pinned"], data["is_active"], data["content"]) == (row_id, True, True, "Räkenskapsår jan-dec")
    assert "created_by_user_id" not in data and "client" not in data
    data = (await client.patch(f"{URL}/{row_id}", json={"is_active": False, "content": "Nytt"})).json()["data"]
    assert (data["is_pinned"], data["is_active"], data["content"]) == (True, False, "Nytt")
