"""What the company's agents know (agent.api.01): ports of src/app/api/agent/knowledge, agents, agents/knowledge,
agents/community/feedback and ai/connections __tests__/route.test.ts, and tests of GET /agent/skills, which has none in the
TS. The builders the routes call are stubs of agent.api.02-03 and are faked as the TS mocked them; the knowledge
options' own rules (the legal form, own knowledge) are in tests marked with those stubs."""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.agent.context import agent_competence, ledger_context, ledger_deep
from api.agent.skills import agent_bundle, knowledge_choices
from api.onboarding import hem_inputs
from api.tests.agent.conftest import Calls, leave_company, scalars, set_role
from api.tests.fixtures.pg import Seeded
from api.tests.integrity.knowledge_rows import insert_atom, insert_skill
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

COMMUNITY_SLUG = "community/stang-dagskassan"


@pytest_asyncio.fixture(autouse=True)
async def _company(tenant: Seeded) -> None: ...


@pytest.mark.parametrize(
  ("method", "path"),
  [
    ("GET", "/agent/skills"),
    ("GET", "/agent/knowledge"),
    ("GET", "/agents"),
    ("GET", "/agents/knowledge"),
    ("PATCH", "/agents/knowledge"),
    ("POST", "/agents/community/feedback"),
    ("GET", "/ai/connections"),
  ],
)
async def test_401_when_not_authenticated(anonymous: httpx.AsyncClient, method: str, path: str) -> None:
  assert (await anonymous.request(method, path, json=None if method == "GET" else {})).status_code == 401


class TestSkills:
  @pytest_asyncio.fixture(autouse=True)
  async def _atoms(self, session: AsyncSession, tenant: Seeded) -> None:
    await session.execute(text("UPDATE agent_atom_registry SET is_active = false"))
    await insert_atom(session, "vertical/t-bygg", "vertical", "Bygg", "Om bygg")
    await insert_atom(session, "modifier/t-holding", "modifier", "Holding", "Om holding")
    await insert_atom(session, "horizontal/t-vat", "horizontal", "Moms", "Om moms", body="# Moms")
    await insert_atom(session, "horizontal/t-bokslut", "horizontal", "Bokslut", "Om bokslut")
    await insert_atom(session, "horizontal/t-vat/ref", "horizontal", "Referens", "Intern", parent_atom_id="horizontal/t-vat")
    await insert_atom(session, "horizontal/t-hidden", "horizontal", "Dold", "Dold", mcp_exposed=False)
    await insert_atom(session, "horizontal/t-old", "horizontal", "Gammal", "Gammal", is_active=False)

  async def active(self, client: httpx.AsyncClient) -> dict[str, bool]:
    response = await client.get("/agent/skills")
    assert response.status_code == 200
    return {skill["id"]: skill["active"] for skill in response.json()["data"]}

  async def test_lists_the_visible_packs_with_the_companys_own_active(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    dormant = {"horizontal/t-bokslut": True, "horizontal/t-vat": True, "modifier/t-holding": False, "vertical/t-bygg": False}
    assert await self.active(client) == dormant
    assert list(await self.active(client)) == list(dormant)
    await session.execute(
      text("INSERT INTO agent_profiles (company_id, vertical_atoms, modifier_atoms) VALUES (:c, ARRAY['vertical/t-bygg'], ARRAY['modifier/t-holding'])"),
      {"c": tenant.company_id},
    )
    assert await self.active(client) == dict.fromkeys(dormant, True)

  async def test_no_body_in_the_list(self, client: httpx.AsyncClient) -> None:
    first = (await client.get("/agent/skills")).json()["data"][0]
    assert first == {"id": "horizontal/t-bokslut", "tier": "horizontal", "title": "Bokslut", "description": "Om bokslut", "active": True}

  async def test_a_slug_answers_the_body(self, client: httpx.AsyncClient) -> None:
    response = await client.get("/agent/skills", params={"slug": "horizontal/t-vat"})
    assert response.json() == {"data": {"id": "horizontal/t-vat", "title": "Moms", "body": "# Moms"}}

  @pytest.mark.parametrize("slug", ["horizontal/t-hidden", "horizontal/t-old", "nope"])
  async def test_404_for_a_pack_that_is_not_shown(self, client: httpx.AsyncClient, slug: str) -> None:
    response = await client.get("/agent/skills", params={"slug": slug})
    assert response.status_code == 404
    assert response.json() == {"error": {"code": "SKILL_NOT_FOUND", "message": "Kunskapen hittades inte.", "message_en": "Skill not found."}}


class TestAgentKnowledge:
  CONTEXT = {"meta": {"coverage": {}}, "explicit_rules": [], "vat_profile": {}, "conventions": {}}

  @pytest.fixture
  def builders(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Calls]:
    calls = {
      "build_ledger_context": (ledger_context, Calls(self.CONTEXT)),
      "build_deep_entities": (ledger_deep, Calls({"counterparty_entities": [], "supplier_entities": []})),
      "build_agent_competence": (agent_competence, Calls({"atoms": [], "facts": []})),
    }
    for name, (owner, fake) in calls.items():
      monkeypatch.setattr(owner, name, fake)
    return {name: fake for name, (_, fake) in calls.items()}

  async def test_400_when_there_is_no_active_company(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, builders: dict[str, Calls]
  ) -> None:
    await leave_company(session, tenant)
    assert (await client.get("/agent/knowledge")).status_code == 400

  async def test_aggregates_the_context_the_entities_the_competence_and_the_name(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, builders: dict[str, Calls]
  ) -> None:
    await session.execute(text("UPDATE companies SET name = 'Acme AB' WHERE id = :c"), {"c": tenant.company_id})
    response = await client.get("/agent/knowledge")
    assert response.status_code == 200
    assert response.json()["data"] == {
      "context": self.CONTEXT,
      "deep": {"counterparty_entities": [], "supplier_entities": []},
      "competence": {"atoms": [], "facts": []},
      "companyName": "Acme AB",
    }
    assert [fake.seen[0][0][1] for fake in builders.values()] == [tenant.company_id] * 3

  async def test_the_real_builders_answer_a_new_company(self, client: httpx.AsyncClient) -> None:
    response = await client.get("/agent/knowledge")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["context"]["counterparty_patterns"] == data["deep"]["counterparty_entities"] == data["competence"]["facts"] == []


class TestAgents:
  OVERVIEW = {"agents": [], "facts": 2, "agreements": 0, "remembered": 0, "documents": 0, "own_knowledge": {}, "own_default": []}

  @pytest.fixture
  def load(self, monkeypatch: pytest.MonkeyPatch) -> Calls:
    load = Calls(self.OVERVIEW)
    monkeypatch.setattr(agent_bundle, "load_agents_overview", load)
    return load

  @pytest.mark.parametrize("params", [{"client": "gemini"}, {"other": "1"}])
  async def test_rejects_an_unknown_client(self, client: httpx.AsyncClient, load: Calls, params: dict[str, str]) -> None:
    assert (await client.get("/agents", params=params)).status_code == 400
    assert load.seen == []

  async def test_returns_the_overview_for_the_active_company_and_client(self, client: httpx.AsyncClient, tenant: Seeded, load: Calls) -> None:
    response = await client.get("/agents", params={"client": "chatgpt"})
    assert (response.status_code, response.json()) == (200, {"data": self.OVERVIEW})
    assert response.headers["Cache-Control"] == "private, no-store"
    await client.get("/agents")
    assert [args[1:] for args, _ in load.seen] == [(tenant.company_id, "chatgpt"), (tenant.company_id, "claude")]


class TestAgentsKnowledge:
  URL = "/agents/knowledge"
  DEFAULTS = {"bookkeep": [], "quarterly-vat-review": ["horizontal/swedish-vat"]}

  @pytest_asyncio.fixture
  async def packs(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Calls:
    """Two registry packs, as the option list and the agents' defaults answer them."""
    options = []
    for atom_id, tier, title in (("horizontal/swedish-vat", "horizontal", "Swedish VAT"), ("vertical/bygg-hantverk", "vertical", "Bygg")):
      if not await scalars(session, "SELECT id FROM agent_atom_registry WHERE id = :id", id=atom_id):
        await insert_atom(session, atom_id, tier, title, title)
      options.append({"id": atom_id, "tier": tier, "title": title, "summary": title, "version": 1, "reviewed_at": None})
    load = Calls(options)
    monkeypatch.setattr(knowledge_choices, "load_knowledge_options", load)
    monkeypatch.setattr(knowledge_choices, "agent_defaults", Calls(lambda _session, _company_id, agent_id: self.DEFAULTS.get(agent_id)))
    return load

  async def own_rules(self, session: AsyncSession, tenant: Seeded) -> UUID:
    values = {"name": "Våra regler", "description": "Hur vi gör.", "body": "# Regler", "kind": "rules"}
    return await insert_skill(session, company_id=tenant.company_id, created_by=tenant.user_id, **values)

  async def patch(self, client: httpx.AsyncClient, **body: Any) -> httpx.Response:
    return await client.patch(self.URL, json=body)

  async def rows(self, session: AsyncSession) -> list[tuple[Any, ...]]:
    found = await session.execute(text("SELECT company_id, agent_id, atom_id, own_skill_id, included FROM company_agent_knowledge ORDER BY atom_id"))
    return [tuple(row) for row in found]

  async def test_keeps_viewers_from_changing_what_an_agent_knows(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, packs: Calls) -> None:
    await set_role(session, tenant, "viewer")
    assert (await self.patch(client, action="reset", agent_id="bookkeep")).status_code == 403
    assert packs.seen == []

  async def test_lists_the_packs_a_company_can_give_its_agents(self, client: httpx.AsyncClient, tenant: Seeded, packs: Calls) -> None:
    response = await client.get(self.URL)
    assert [option["id"] for option in response.json()["data"]] == ["horizontal/swedish-vat", "vertical/bygg-hantverk"]
    assert response.headers["Cache-Control"] == "private, no-store"
    assert packs.seen[0][0][1] == tenant.company_id

  @pytest.mark.parametrize(
    "body",
    [
      {"action": "add", "agent_id": "bookkeep"},
      {"action": "add", "agent_id": "Bad Agent", "atom_id": "vertical/bygg-hantverk"},
      {"action": "wipe", "agent_id": "bookkeep"},
      {"action": "reset", "agent_id": "bookkeep", "atom_id": "vertical/bygg-hantverk"},
      {"agent_id": "bookkeep"},
    ],
  )
  async def test_rejects_invalid_input(self, client: httpx.AsyncClient, packs: Calls, body: dict[str, str]) -> None:
    assert (await self.patch(client, **body)).status_code == 400
    assert packs.seen == []

  async def test_404_for_an_unknown_agent_or_an_unavailable_pack(self, client: httpx.AsyncClient, session: AsyncSession, packs: Calls) -> None:
    response = await self.patch(client, action="reset", agent_id="nope")
    assert (response.status_code, response.json()["error"]["message"]) == (404, "Agenten hittades inte.")
    response = await self.patch(client, action="add", agent_id="bookkeep", atom_id="vertical/withdrawn")
    assert (response.status_code, response.json()["error"]["message"]) == (404, "Kunskapen finns inte eller är inte tillgänglig.")
    assert await self.rows(session) == []

  async def test_adds_a_pack_as_a_row_and_takes_a_default_away_as_a_row(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, packs: Calls
  ) -> None:
    agent = "quarterly-vat-review"
    for _ in range(2):
      response = await self.patch(client, action="add", agent_id=agent, atom_id="vertical/bygg-hantverk")
      assert (response.status_code, response.json()) == (200, {"data": {"agent_id": agent}})
    assert (await self.patch(client, action="remove", agent_id=agent, atom_id="horizontal/swedish-vat")).status_code == 200
    assert await self.rows(session) == [
      (tenant.company_id, agent, "horizontal/swedish-vat", None, False),
      (tenant.company_id, agent, "vertical/bygg-hantverk", None, True),
    ]

  async def test_adding_a_default_back_deletes_the_row_and_reset_deletes_them_all(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, packs: Calls
  ) -> None:
    agent = "quarterly-vat-review"
    await self.patch(client, action="remove", agent_id=agent, atom_id="horizontal/swedish-vat")
    assert (await self.patch(client, action="add", agent_id=agent, atom_id="horizontal/swedish-vat")).status_code == 200
    assert await self.rows(session) == []
    await self.patch(client, action="remove", agent_id=agent, atom_id="horizontal/swedish-vat")
    await self.patch(client, action="add", agent_id="bookkeep", atom_id="vertical/bygg-hantverk")
    assert (await self.patch(client, action="reset", agent_id=agent)).status_code == 200
    assert await self.rows(session) == [(tenant.company_id, "bookkeep", "vertical/bygg-hantverk", None, True)]

  async def test_gives_the_companys_own_knowledge_as_its_own_row(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, packs: Calls) -> None:
    skill = await self.own_rules(session, tenant)
    packs.result.append({"id": f"own/{skill}", "tier": "own", "title": "Våra regler", "summary": "", "version": None, "reviewed_at": None})
    assert (await self.patch(client, action="add", agent_id="bookkeep", atom_id=f"own/{skill}")).status_code == 200
    assert await self.rows(session) == [(tenant.company_id, "bookkeep", None, skill, True)]
    assert (await self.patch(client, action="add", agent_id="bookkeep", atom_id=f"own/{uuid4()}")).status_code == 404
    assert (await self.patch(client, action="remove", agent_id="bookkeep", atom_id=f"own/{skill}")).status_code == 200
    assert await self.rows(session) == []

  @pytest.mark.needs_stub("api.agent.skills.knowledge_choices.load_knowledge_options")
  async def test_refuses_an_aktiebolag_only_pack_for_an_enskild_firma(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    await session.execute(text("UPDATE companies SET entity_type = 'enskild_firma' WHERE id = :c"), {"c": tenant.company_id})
    if not await scalars(session, "SELECT id FROM agent_atom_registry WHERE id = 'modifier/holding-ab'"):
      await insert_atom(session, "modifier/holding-ab", "modifier", "Holding", "Holding.")
    assert "modifier/holding-ab" not in [option["id"] for option in (await client.get(self.URL)).json()["data"]]
    assert (await self.patch(client, action="add", agent_id="bookkeep", atom_id="modifier/holding-ab")).status_code == 404
    assert await self.rows(session) == []

  @pytest.mark.needs_stub("api.agent.skills.knowledge_choices.load_knowledge_options")
  async def test_lists_the_companys_own_knowledge_last(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    skill = await self.own_rules(session, tenant)
    last = (await client.get(self.URL)).json()["data"][-1]
    assert (last["id"], last["tier"], last["title"]) == (f"own/{skill}", "own", "Våra regler")


class TestCommunityFeedback:
  URL = "/agents/community/feedback"

  async def votes(self, session: AsyncSession) -> list[tuple[Any, ...]]:
    return [tuple(row) for row in await session.execute(text("SELECT atom_id, company_id, user_id, vote FROM community_feedback"))]

  @pytest.mark.parametrize(
    "body",
    [
      {"slug": COMMUNITY_SLUG},
      {"slug": "bookkeep", "vote": True},
      {"slug": COMMUNITY_SLUG, "vote": "yes"},
      {"slug": COMMUNITY_SLUG, "feedback": "works"},
      {"slug": COMMUNITY_SLUG, "vote": True, "feedback": "works"},
      {"slug": COMMUNITY_SLUG, "vote": True, "company_id": "other"},
    ],
  )
  async def test_rejects_invalid_input(self, client: httpx.AsyncClient, body: dict[str, Any]) -> None:
    assert (await client.post(self.URL, json=body)).status_code == 400

  async def test_404_for_an_item_that_is_not_a_live_community_item(self, client: httpx.AsyncClient, session: AsyncSession) -> None:
    await insert_atom(session, "community/withdrawn", "community", "Borta", "Borta", is_active=False)
    await insert_atom(session, "community/hidden", "community", "Dold", "Dold", mcp_exposed=False)
    for slug in ("community/withdrawn", "community/hidden", "community/missing"):
      response = await client.post(self.URL, json={"slug": slug, "vote": True})
      assert (response.status_code, response.json()["error"]["message"]) == (404, "Community-instruktionen hittades inte.")
    assert await self.votes(session) == []

  async def test_a_viewer_saves_an_upvote_and_takes_it_back(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    await insert_atom(session, COMMUNITY_SLUG, "community", "Stäng dagskassan", "Så här")
    await set_role(session, tenant, "viewer")
    for vote in (True, False):
      response = await client.post(self.URL, json={"slug": COMMUNITY_SLUG, "vote": vote})
      assert (response.status_code, response.json()) == (200, {"data": {"slug": COMMUNITY_SLUG, "vote": vote}})
      assert await self.votes(session) == [(COMMUNITY_SLUG, tenant.company_id, tenant.user_id, vote)]


class TestAiConnections:
  @pytest.mark.parametrize(
    ("connected", "clients"),
    [(True, ["claude"]), (True, []), (False, [])],
    ids=["a client", "a key that names no client", "no key"],
  )
  async def test_returns_the_users_connections_with_no_store_caching(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch, connected: bool, clients: list[str]
  ) -> None:
    read = Calls({"connected": connected, "clients": clients})
    monkeypatch.setattr(hem_inputs, "read_ai_connection", read)
    response = await client.get("/ai/connections")
    assert response.json() == {"data": clients, "agentConnected": connected}
    assert "no-store" in response.headers["Cache-Control"]
    assert read.seen[0][0][1] == tenant.user_id

  async def test_a_failed_read_answers_no_connection(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hem_inputs, "read_ai_connection", Calls(RuntimeError("boom")))
    assert (await client.get("/ai/connections")).json() == {"data": [], "agentConnected": False}
