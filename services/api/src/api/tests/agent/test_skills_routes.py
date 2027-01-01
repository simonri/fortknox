"""The Agentinstruktioner page (agent.api.01): ports of src/app/api/skills/__tests__/routes.test.ts and
skills/usage/__tests__/route.test.ts, with lib/agent-skills/__tests__/validation.test.ts, over real rows. The catalogue itself
(load_skill_catalog, load_catalog_skill) is agent.api.02's and stands in as an answer."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.agent import service, skills_endpoints
from api.agent.skills import agents, catalog, company_skills
from api.agent.skills.validation import CreateCompanySkill, SkillBody, UpdateCompanySkill, is_reserved_handle
from api.common.zod import safe_parse
from api.reconciliation import db
from api.settings import settings
from api.tests.agent.conftest import Calls, insert_row, scalars, second_company, set_role
from api.tests.fixtures.pg import Seeded, insert_company, insert_user
from api.tests.integrity.knowledge_rows import insert_atom, insert_skill, insert_team
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

URL = "/skills"
MISSING = "00000000-0000-4000-8000-000000000000"
OWN = {"kind": "own", "name": "Kassalikviditet", "description": "När kassan är låg", "body": "# Steg\n\n1. Läs saldot."}
EDIT = {"action": "edit", "name": "Ny", "description": "Nytt", "body": "Nytt innehåll."}
SUBMIT = {"action": "submit", "author_handle": "anna-bokforing", "confirmed_no_customer_data": True}


@pytest_asyncio.fixture
async def team(session: AsyncSession, tenant: Seeded) -> UUID:
  """The firm the company belongs to."""
  team_id = await insert_team(session, tenant.user_id, "Byrån", kind="byra")
  await session.execute(text("UPDATE companies SET team_id = :t WHERE id = :c"), {"t": team_id, "c": tenant.company_id})
  return team_id


async def join_team(session: AsyncSession, tenant: Seeded, team: UUID, role: str) -> None:
  await session.execute(text("DELETE FROM team_members WHERE team_id = :t AND user_id = :u"), {"t": team, "u": tenant.user_id})
  await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, :r)"), {"t": team, "u": tenant.user_id, "r": role})


async def own_skill(session: AsyncSession, tenant: Seeded, **over: Any) -> str:
  values = {"company_id": tenant.company_id, "created_by": tenant.user_id, "name": "Egen", "description": "D", "body": "B", **over}
  status = values.pop("share_status", "private")
  id_ = str(await insert_skill(session, **values))
  if status != "private":
    await session.execute(
      text("UPDATE company_skills SET share_status = 'submitted', author_handle = 'anna', share_confirmed_at = now() WHERE id = CAST(:id AS uuid)"), {"id": id_}
    )
  if status == "published":
    atom = f"community/{uuid4().hex}"
    await insert_atom(session, atom, "community", "T", "D")
    sql = "UPDATE company_skills SET share_status = 'published', published_atom_id = :a, reviewed_at = now() WHERE id = CAST(:id AS uuid)"
    await session.execute(text(sql), {"a": atom, "id": id_})
  return id_


async def skill(session: AsyncSession, id_: str) -> dict[str, Any] | None:
  return await db.one(session, "SELECT * FROM company_skills WHERE id = CAST(:id AS uuid)", {"id": id_})


def code(response: httpx.Response) -> tuple[int, str]:
  return response.status_code, response.json()["error"]["code"]


@pytest.fixture(autouse=True)
def mails(monkeypatch: pytest.MonkeyPatch) -> Calls:
  """The jobs the routes enqueue."""
  jobs = Calls()
  monkeypatch.setattr(skills_endpoints, "enqueue_job", jobs.sync)
  return jobs


@pytest.mark.asyncio
@pytest.mark.parametrize(
  ("method", "path"), [("GET", URL), ("POST", URL), ("PATCH", f"{URL}/{MISSING}"), ("DELETE", f"{URL}/{MISSING}"), ("GET", f"{URL}/usage")]
)
async def test_401_when_not_authenticated(anonymous: httpx.AsyncClient, method: str, path: str) -> None:
  assert (await anonymous.request(method, path)).status_code == 401


@pytest.mark.asyncio
async def test_a_viewer_changes_nothing(client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
  id_ = await own_skill(session, tenant)
  await set_role(session, tenant, "viewer")
  for method, path, body in (("POST", URL, OWN), ("PATCH", f"{URL}/{id_}", EDIT), ("DELETE", f"{URL}/{id_}", None)):
    assert (await client.request(method, path, json=body)).status_code == 403
  row = await skill(session, id_)
  assert row is not None
  assert row["name"] == "Egen"


@pytest.mark.asyncio
@pytest.mark.usefixtures("tenant")
class TestRead:
  async def test_lists_metadata_without_the_bodies(self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    creator = {"name": "Anna Andersson", "deleted": False}
    load = Calls([{"slug": "own/1", "name": "Egen", "body": "Hemligt", "tier": "own", "createdBy": creator}])
    monkeypatch.setattr(catalog, "load_skill_catalog", load)
    response = await client.get(URL)
    assert (response.status_code, response.headers["cache-control"]) == (200, "private, no-store")
    (listed,) = response.json()["data"]
    assert (listed["slug"], listed["createdBy"], "body" in listed) == ("own/1", creator, False)
    # Who saved each own item is part of the page.
    assert load.seen[0][0][1] == tenant.company_id
    assert load.seen[0][1] == {"with_creators": True}

  async def test_only_community_items_carry_counts_and_the_callers_vote(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_atom(session, "community/manad", "community", "T", "D", trigger_signals={"author": "anna", "kind": "rules"})
    sql = "INSERT INTO community_feedback (atom_id, user_id, company_id, vote) VALUES ('community/manad', :u, :c, true)"
    await session.execute(text(sql), {"u": tenant.user_id, "c": tenant.company_id})
    items = [{"slug": "own/1", "tier": "own", "body": "B"}, {"slug": "community/manad", "tier": "community", "body": "B", "reviewedAt": None}]
    monkeypatch.setattr(catalog, "load_skill_catalog", Calls(items))
    own, community = (await client.get(URL)).json()["data"]
    assert "community" not in own
    assert (community["community"]["votes"], community["community"]["voted"]) == (1, True)

  async def test_reads_one_with_its_body(self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    load = Calls({"slug": "own/1", "body": "Review first."})
    monkeypatch.setattr(catalog, "load_catalog_skill", load)
    response = await client.get(URL, params={"slug": "own/1"})
    assert (response.json()["data"]["body"], response.headers["cache-control"]) == ("Review first.", "private, no-store")
    # The page may read a draft; an agent never may.
    assert load.seen[0][0][1:] == (tenant.company_id, "own/1")
    assert load.seen[0][1] == {"include_inactive": True, "with_creators": True}
    load.result = None
    assert code(await client.get(URL, params={"slug": "own/other"})) == (404, "NOT_FOUND")

  @pytest.mark.parametrize("params", [{"company_id": "x"}, {"slug": ""}, {"slug": "x" * 251}])
  async def test_400_for_an_invalid_query(self, client: httpx.AsyncClient, params: dict[str, str]) -> None:
    assert (await client.get(URL, params=params)).status_code == 400


@pytest.mark.asyncio
@pytest.mark.usefixtures("tenant")
class TestCreate:
  async def test_saves_an_own_item_for_the_company(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    for kind in ("workflow", "rules"):
      response = await client.post(URL, json={**OWN, **({"item_kind": kind} if kind == "rules" else {})})
      assert response.status_code == 201
      row = await skill(session, response.json()["data"]["id"])
      assert row is not None
      assert (row["company_id"], row["team_id"], row["created_by"]) == (str(tenant.company_id), None, str(tenant.user_id))
      assert (row["name"], row["body"], row["kind"], row["share_status"], row["draft"]) == (OWN["name"], OWN["body"], kind, "private", False)

  @pytest.mark.parametrize("over", [{"body": "<script />"}, {"item_kind": "connection"}, {"company_id": "foreign"}, {"name": " "}, {"kind": "other"}])
  async def test_400_for_an_invalid_item(self, client: httpx.AsyncClient, session: AsyncSession, over: dict[str, str]) -> None:
    assert (await client.post(URL, json={**OWN, **over})).status_code == 400
    assert await scalars(session, "SELECT count(*) FROM company_skills") == [0]

  async def test_adds_a_catalogue_item_once(self, client: httpx.AsyncClient, session: AsyncSession) -> None:
    await insert_atom(session, "vertical/test", "vertical", "T", "D")
    await insert_atom(session, "horizontal/test", "horizontal", "T", "D")
    await insert_atom(session, "community/withdrawn", "community", "T", "D", is_active=False)

    def add(atom_id: str) -> Any:
      return client.post(URL, json={"kind": "catalog", "atom_id": atom_id})

    assert (await add("vertical/test")).status_code == 201
    assert code(await add("vertical/test")) == (409, "CONFLICT")
    assert code(await add("horizontal/test")) == (400, "VALIDATION_ERROR")
    assert code(await add("community/withdrawn")) == (404, "NOT_FOUND")
    assert await scalars(session, "SELECT atom_id FROM company_skills") == ["vertical/test"]

  async def test_only_a_firms_administrator_saves_for_the_firm(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, team: UUID) -> None:
    for role, status in (("member", 403), ("admin", 201)):
      await join_team(session, tenant, team, role)
      response = await client.post(URL, json={**OWN, "scope": "team"})
      assert response.status_code == status
    row = await skill(session, response.json()["data"]["id"])
    assert row is not None
    assert (row["company_id"], row["team_id"]) == (None, str(team))

  async def test_a_company_without_a_firm_has_no_shared_items(self, client: httpx.AsyncClient) -> None:
    assert code(await client.post(URL, json={**OWN, "scope": "team"})) == (400, "VALIDATION_ERROR")


@pytest.mark.asyncio
@pytest.mark.usefixtures("tenant")
class TestChange:
  async def test_shares_with_consent_evidence_and_tells_the_reviewers(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, mails: Calls, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(skills_endpoints, "get_canonical_app_origin", lambda: "https://app.example.se")
    id_ = await own_skill(session, tenant, kind="rules")
    response = await client.patch(f"{URL}/{id_}", json=SUBMIT, headers={"host": "evil.example"})
    assert (response.status_code, response.json()) == (200, {"data": {"id": id_}})
    row = await skill(session, id_)
    assert row is not None
    # The saved kind stays when the author names none.
    assert (row["share_status"], row["author_handle"], row["kind"]) == ("submitted", "anna-bokforing", "rules")
    assert row["share_confirmed_at"] is not None
    told = {"title": "Egen", "handle": "anna-bokforing", "kind": "rules", "review_url": "https://app.example.se/skills/granskning"}
    assert mails.seen == [(("agent.notify_community_reviewers",), told)]

  async def test_stores_the_kind_the_author_gives(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, mails: Calls) -> None:
    id_ = await own_skill(session, tenant)
    assert (await client.patch(f"{URL}/{id_}", json={**SUBMIT, "kind": "analysis"})).status_code == 200
    row = await skill(session, id_)
    assert row is not None
    assert (row["kind"], mails.seen[0][1]["kind"]) == ("analysis", "analysis")

  @pytest.mark.parametrize(
    "over",
    [
      {"confirmed_no_customer_data": False},
      {"confirmed_no_customer_data": None},
      {"author_handle": "accounted"},
      {"kind": "connection"},
      {"area": "moms"},
      {"industries": ["vertical/restaurang-cafe"]},
    ],
  )
  async def test_400_for_an_invalid_share(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, mails: Calls, over: dict[str, Any]) -> None:
    id_ = await own_skill(session, tenant)
    assert (await client.patch(f"{URL}/{id_}", json={**SUBMIT, **over})).status_code == 400
    assert mails.seen == []

  async def test_sharing_waits_for_the_community_to_open_but_withdrawing_does_not(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(agents, "COMMUNITY_OPEN", False)
    assert code(await client.patch(f"{URL}/{await own_skill(session, tenant)}", json=SUBMIT)) == (403, "FORBIDDEN")
    shared = await own_skill(session, tenant, share_status="submitted")
    assert (await client.patch(f"{URL}/{shared}", json={"action": "withdraw"})).status_code == 200

  @pytest.mark.parametrize("status", ["submitted", "published"])
  async def test_a_shared_item_is_frozen_until_it_is_withdrawn(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, mails: Calls, status: str
  ) -> None:
    id_ = await own_skill(session, tenant, share_status=status)
    await session.execute(text("UPDATE company_skills SET review_note = 'Gammalt' WHERE id = CAST(:id AS uuid)"), {"id": id_})
    for change in (EDIT, SUBMIT):
      assert code(await client.patch(f"{URL}/{id_}", json=change)) == (409, "CONFLICT")
    assert code(await client.delete(f"{URL}/{id_}")) == (409, "CONFLICT")
    assert mails.seen == []

    assert (await client.patch(f"{URL}/{id_}", json={"action": "withdraw"})).status_code == 200
    row = await skill(session, id_)
    assert row is not None
    assert (row["share_status"], row["review_note"], row["published_atom_id"]) == ("private", None, None)
    assert code(await client.patch(f"{URL}/{id_}", json={"action": "withdraw"})) == (409, "CONFLICT")
    assert (await client.delete(f"{URL}/{id_}")).status_code == 200

  async def test_edits_in_place(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    id_ = await own_skill(session, tenant, draft=True)
    response = await client.patch(f"{URL}/{id_}", json=EDIT)
    assert (response.status_code, response.json()) == (200, {"data": {"id": id_}})
    row = await skill(session, id_)
    assert row is not None
    # A draft may be edited before it is added, and stays a draft.
    assert (row["name"], row["description"], row["body"], row["draft"]) == ("Ny", "Nytt", "Nytt innehåll.", True)

  @pytest.mark.parametrize("over", [{"body": "<script />"}, {"name": ""}, {"description": ""}, {"kind": "rules"}])
  async def test_400_for_an_edit_that_would_not_be_saved(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, over: dict[str, str]) -> None:
    id_ = await own_skill(session, tenant)
    assert (await client.patch(f"{URL}/{id_}", json={**EDIT, **over})).status_code == 400

  async def test_a_firms_item_is_changed_by_its_administrators_only(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, team: UUID) -> None:
    id_ = await own_skill(session, tenant, company_id=None, team_id=team)
    await join_team(session, tenant, team, "member")
    assert code(await client.patch(f"{URL}/{id_}", json=EDIT)) == (409, "CONFLICT")
    assert code(await client.delete(f"{URL}/{id_}")) == (403, "FORBIDDEN")
    await join_team(session, tenant, team, "owner")
    assert (await client.patch(f"{URL}/{id_}", json=EDIT)).status_code == 200
    assert (await client.delete(f"{URL}/{id_}")).status_code == 200

  async def test_409_when_the_row_changed_under_the_edit(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, mails: Calls, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    id_ = await own_skill(session, tenant, share_status="submitted")
    rows = await company_skills.load_company_skill_rows(session, tenant.company_id)
    monkeypatch.setattr(company_skills, "load_company_skill_rows", Calls([{**rows[0], "share_status": "private"}]))
    assert code(await client.patch(f"{URL}/{id_}", json=EDIT)) == (409, "CONFLICT")
    # A share that was not saved is not told.
    assert code(await client.patch(f"{URL}/{id_}", json=SUBMIT)) == (409, "CONFLICT")
    assert mails.seen == []

  async def test_adds_a_draft_once(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    id_ = await own_skill(session, tenant, draft=True)
    assert (await client.patch(f"{URL}/{id_}", json={"action": "add"})).status_code == 200
    row = await skill(session, id_)
    assert row is not None
    assert row["draft"] is False
    assert code(await client.patch(f"{URL}/{id_}", json={"action": "add"})) == (409, "CONFLICT")

  async def test_404_for_another_companys_item_and_400_for_a_malformed_id(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    stranger = await insert_user(session)
    foreign = await own_skill(session, tenant, company_id=await insert_company(session, stranger, name="Främmande AB"), created_by=stranger)
    # Also in a company the user belongs to, while another one is active.
    inactive = await own_skill(session, tenant, company_id=await second_company(session, tenant))
    for id_ in (foreign, inactive, str(uuid4())):
      assert code(await client.patch(f"{URL}/{id_}", json=EDIT)) == (404, "NOT_FOUND")
      assert code(await client.delete(f"{URL}/{id_}")) == (404, "NOT_FOUND")
    assert code(await client.patch(f"{URL}/x", json=EDIT)) == (400, "VALIDATION_ERROR")
    assert code(await client.delete(f"{URL}/x")) == (400, "VALIDATION_ERROR")

  async def test_an_added_catalogue_item_is_removed_but_never_edited(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    await insert_atom(session, "vertical/test", "vertical", "T", "D")
    id_ = str(await insert_skill(session, company_id=tenant.company_id, created_by=tenant.user_id, atom_id="vertical/test"))
    assert code(await client.patch(f"{URL}/{id_}", json=EDIT)) == (404, "NOT_FOUND")
    assert (await client.delete(f"{URL}/{id_}")).json() == {"data": {"id": id_}}
    assert await skill(session, id_) is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("tenant")
class TestKnowledgeOfADeletedFlow:
  async def choice(self, session: AsyncSession, tenant: Seeded, agent_id: str, company_id: UUID | None = None) -> str:
    if not await scalars(session, "SELECT 1 FROM agent_atom_registry WHERE id = 'community/regler'"):
      await insert_atom(session, "community/regler", "community", "T", "D")
    company = company_id or tenant.company_id
    return await insert_row(session, "company_agent_knowledge", company_id=company, agent_id=agent_id, atom_id="community/regler", included=True)

  async def remaining(self, session: AsyncSession) -> set[str]:
    return set(await scalars(session, "SELECT id::text FROM company_agent_knowledge"))

  async def test_goes_with_the_flow(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    id_ = await own_skill(session, tenant)
    await self.choice(session, tenant, f"own/{id_}")
    other = await self.choice(session, tenant, "kvittojakten")
    assert (await client.delete(f"{URL}/{id_}")).status_code == 200
    assert await self.remaining(session) == {other}

  async def test_a_firms_flow_takes_it_in_every_company_the_caller_writes_in(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, team: UUID
  ) -> None:
    await join_team(session, tenant, team, "admin")
    id_ = await own_skill(session, tenant, company_id=None, team_id=team)
    await self.choice(session, tenant, f"own/{id_}")
    await self.choice(session, tenant, f"own/{id_}", await second_company(session, tenant))
    read_only = await self.choice(session, tenant, f"own/{id_}", await second_company(session, tenant, "viewer"))
    assert (await client.delete(f"{URL}/{id_}")).status_code == 200
    assert await self.remaining(session) == {read_only}

  async def test_a_failed_clean_up_does_not_undo_the_deletion(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(company_skills, "delete_knowledge_choices", Calls(RuntimeError("no")))
    id_ = await own_skill(session, tenant)
    assert (await client.delete(f"{URL}/{id_}")).status_code == 200
    assert await skill(session, id_) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("picture", [True, False])
async def test_the_own_items_do_not_read_the_agents_pages_switch(
  client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch, picture: bool
) -> None:
  monkeypatch.setattr(service, "is_agents_page_enabled", lambda *_: False)
  monkeypatch.setattr(settings, "AGENT_PICTURE_COMPANY_IDS", str(tenant.company_id) if picture else "another-company")
  monkeypatch.setattr(catalog, "load_skill_catalog", Calls([{"slug": "own/1", "tier": "own", "name": "Egen", "body": "B"}]))
  monkeypatch.setattr(catalog, "load_catalog_skill", Calls({"slug": "own/1", "body": "B"}))
  assert (await client.get(URL)).json()["data"] == [{"slug": "own/1", "tier": "own", "name": "Egen"}]
  assert (await client.get(URL, params={"slug": "own/1"})).status_code == 200
  created = (await client.post(URL, json=OWN)).json()["data"]["id"]
  for change in (EDIT, SUBMIT, {"action": "withdraw"}):
    assert (await client.patch(f"{URL}/{created}", json=change)).status_code == 200
  assert (await client.delete(f"{URL}/{created}")).status_code == 200


@pytest.mark.asyncio
async def test_usage_counts_the_companys_loads_of_half_a_year(client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
  now = datetime.now(UTC).replace(microsecond=0)

  async def loaded(slug: str | None, days_ago: int, **over: Any) -> None:
    values = {"company_id": tenant.company_id, "user_id": tenant.user_id, "event_type": "mcp.skill_loaded", "data": {"slug": slug}}
    event = {**values, "created_at": now - timedelta(days=days_ago), **over}
    sql = "INSERT INTO event_log (company_id, user_id, event_type, data, created_at) VALUES (:company_id, :user_id, :event_type, :data, :created_at)"
    await session.execute(text(sql).bindparams(bindparam("data", type_=JSONB)), event)

  for slug, days_ago in (("bookkeep", 20), ("bookkeep", 1), ("kvittojakten-claude", 9), ("kvittojakten", 8), (None, 1), ("bookkeep", 181)):
    await loaded(slug, days_ago)
  await loaded("bookkeep", 1, event_type="mcp.tool_called")
  await loaded("bookkeep", 1, company_id=await second_company(session, tenant))

  response = await client.get(f"{URL}/usage")
  assert (response.status_code, response.headers["cache-control"]) == (200, "private, no-store")
  usage = response.json()["data"]
  assert {slug: (use["count"], datetime.fromisoformat(use["last_at"])) for slug, use in usage.items()} == {
    "bookkeep": (2, now - timedelta(days=1)),
    "kvittojakten": (2, now - timedelta(days=8)),
  }


class TestValidation:
  @pytest.mark.parametrize(
    "body",
    [
      "<script>alert(1)</script>",
      "<div>hello</div>",
      '{fetch("secret")}',
      'import x from "remote"',
      "export const x = 1",
      "[click](javascript:alert(1))",
      "```\nnot closed",
      # A shorter fence does not end the block, so the tag is inside it and the block is never closed.
      "````\n```\n<script>\n",
      "å" * 16385,
      "  ",
    ],
  )
  def test_refuses_executable_malformed_or_too_long_markdown(self, body: str) -> None:
    assert not safe_parse(SkillBody, body).success

  @pytest.mark.parametrize("body", ['Use `<tag>` literally.\n\n```json\n{"a": 1}\n```', "å" * 16384])
  def test_takes_plain_markdown_with_examples_in_code(self, body: str) -> None:
    assert safe_parse(SkillBody, body).success

  @pytest.mark.parametrize("handle", ["accounted", "fortknox", "admin", "support", "gnubok", "accounted-team", "fortknox-team", "skatteverket"])
  def test_refuses_a_reserved_handle(self, handle: str) -> None:
    assert is_reserved_handle(handle)
    assert not safe_parse(UpdateCompanySkill, {**SUBMIT, "author_handle": handle}).success

  @pytest.mark.parametrize("handle", ["anna-bokforing", "accountedfan", "my-accounted", "supporter"])
  def test_takes_an_ordinary_handle(self, handle: str) -> None:
    assert not is_reserved_handle(handle)
    assert safe_parse(UpdateCompanySkill, {**SUBMIT, "author_handle": handle}).success

  def test_refuses_mixed_catalogue_and_own_content(self) -> None:
    assert not safe_parse(CreateCompanySkill, {"kind": "catalog", "atom_id": "vertical/x", "body": "X"}).success
