"""The wiki's reads (agent.api.15): ports of src/app/api/wiki/{context,picture,picture/activity,picture/agent,records/[kind]/[id]}/__tests__/
route.test.ts. What the doors load is tested with the loaders; here they stand in, as in the TS."""


import httpx
import pytest
from api.agent import wiki_endpoints
from api.agent.context import agent_picture, agent_work, wiki_load
from api.agent.context.agent_cards import PictureWork, PictureWorkCount
from api.agent.context.agent_picture import AgentPicturePorts, PictureActivity, PictureActorActivity
from api.agent.context.wiki_load import AgentContext, WikiRecord
from api.settings import settings
from api.tests.agent.conftest import Calls, leave_company, pending_operation, second_company
from api.tests.fixtures.pg import Seeded
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

RECORD_ID = "11111111-2222-4333-8444-555555555555"
WINDOW = {
  "scope": {"company": {"company_id": "company-1", "name": "Exempelbolaget AB", "org_number": None}, "group": None},
  "total_chars": 120,
  "memory_budget": {"used": 10, "budget": 60000, "truncated": False},
  "sections": [],
}
PICTURE = {"generated_at": "2026-03-02T09:00:00.000Z", "sources": [], "company": {"name": "Exempelbolaget AB", "memory_facts": 6}, "agents": None}
WORK = {
  "card": "claude",
  "questions": {"waiting": [{"question_id": "q1", "question": "Vad avser betalningen?"}], "waiting_total": 1, "answered": 2},
  "proposals": {"waiting": [], "waiting_total": 0, "approved": 4, "rejected": 1},
}
RECORD = {"kind": "journal_entry", "id": RECORD_ID, "title": "A1", "fields": [], "links": [], "maintainer": None, "native_href": None}


@pytest.fixture(autouse=True)
def _switched_on(tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "AGENT_PICTURE_COMPANY_IDS", str(tenant.company_id))


@pytest.fixture(autouse=True)
def loaders(monkeypatch: pytest.MonkeyPatch) -> dict[str, Calls]:
  actors = {"key-1": PictureActorActivity(14, "2026-03-02T08:59:30.000Z")}
  work = PictureWork({"key-1": PictureWorkCount(1, 2)}, {})
  activity = PictureActivity("2026-03-02T09:00:00.000Z", "2026-03-02", actors, capped=False, memory_facts=23, work=work)
  fakes = {
    "/wiki/context": (wiki_load, "load_agent_context", Calls(AgentContext(WINDOW, "{}"))),
    f"/wiki/records/journal_entry/{RECORD_ID}": (wiki_load, "load_wiki_record", Calls(WikiRecord(RECORD, "{}"))),  # type: ignore[arg-type]
    "/wiki/picture": (agent_picture, "load_agent_picture", Calls(PICTURE)),
    "/wiki/picture/activity": (agent_picture, "load_agent_activity", Calls(activity)),
    "/wiki/picture/agent?card=claude": (agent_work, "load_agent_card_work", Calls(WORK)),
  }
  for module, name, fake in fakes.values():
    monkeypatch.setattr(module, name, fake)
  return {path: fake for path, (_, _, fake) in fakes.items()}


PATHS = [
  "/wiki/context",
  f"/wiki/records/journal_entry/{RECORD_ID}",
  "/wiki/picture",
  "/wiki/picture/activity",
  "/wiki/picture/agent?card=claude",
]


def code(response: httpx.Response) -> str:
  return response.json()["error"]["code"]


@pytest.mark.parametrize("path", PATHS)
class TestEveryRead:
  async def test_401_when_not_authenticated(self, anonymous: httpx.AsyncClient, loaders: dict[str, Calls], path: str) -> None:
    assert (await anonymous.get(path)).status_code == 401
    assert loaders[path].seen == []

  async def test_400_without_an_active_company(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, loaders: dict[str, Calls], path: str
  ) -> None:
    await leave_company(session, tenant)
    assert (await client.get(path)).status_code == 400
    assert loaders[path].seen == []

  async def test_a_loader_that_raises_is_the_canonical_500(self, client: httpx.AsyncClient, loaders: dict[str, Calls], path: str) -> None:
    loaders[path].result = RuntimeError("boom")
    response = await client.get(path)
    assert response.status_code == 500
    assert isinstance(code(response), str)

  async def test_reads_the_active_company_for_the_signed_in_person(
    self, client: httpx.AsyncClient, tenant: Seeded, loaders: dict[str, Calls], path: str
  ) -> None:
    assert (await client.get(path)).status_code == 200
    [((_, *args), _)] = loaders[path].seen
    person = [] if path == "/wiki/picture/activity" else [tenant.user_id]
    assert args[: 1 + len(person)] == [tenant.company_id, *person]


@pytest.mark.parametrize("path", [path for path in PATHS if path.startswith("/wiki/picture")])
class TestThePictureSwitch:
  async def test_404_for_a_company_the_picture_is_not_switched_on_for_and_nothing_is_read(
    self, client: httpx.AsyncClient, loaders: dict[str, Calls], monkeypatch: pytest.MonkeyPatch, path: str
  ) -> None:
    for value in ("", RECORD_ID):
      monkeypatch.setattr(settings, "AGENT_PICTURE_COMPANY_IDS", value)
      response = await client.get(path)
      assert (response.status_code, code(response)) == (404, "NOT_FOUND")
    assert loaders[path].seen == []

  async def test_is_on_for_every_company_with_a_star(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    monkeypatch.setattr(settings, "AGENT_PICTURE_COMPANY_IDS", "*")
    assert (await client.get(path)).status_code == 200


class TestContext:
  async def test_the_window_and_the_raw_text(self, client: httpx.AsyncClient) -> None:
    assert (await client.get("/wiki/context")).json() == {"data": {"window": WINDOW, "text": "{}", "scopes": "default_connector"}}

  async def test_404_when_the_agent_tools_are_not_installed(self, client: httpx.AsyncClient, loaders: dict[str, Calls]) -> None:
    loaders["/wiki/context"].result = None
    response = await client.get("/wiki/context")
    assert (response.status_code, code(response)) == (404, "AGENT_CONTEXT_UNAVAILABLE")


class TestRecord:
  async def test_the_record_and_the_raw_text(self, client: httpx.AsyncClient, loaders: dict[str, Calls]) -> None:
    [path] = [path for path in PATHS if "/records/" in path]
    assert (await client.get(path)).json() == {"data": {"record": RECORD, "text": "{}"}}
    assert loaders[path].seen[0][0][3:] == ("journal_entry", RECORD_ID)

  async def test_400_for_a_kind_the_wiki_does_not_open_and_for_an_id_that_is_no_uuid(self, client: httpx.AsyncClient, loaders: dict[str, Calls]) -> None:
    for address in (f"invoice/{RECORD_ID}", "document/not-a-uuid"):
      response = await client.get(f"/wiki/records/{address}")
      assert (response.status_code, code(response)) == (400, "VALIDATION_ERROR")
    assert all(fake.seen == [] for fake in loaders.values())

  @pytest.mark.parametrize(
    ("outcome", "answered"), [("not_found", "NOT_FOUND"), ("not_enabled", "ARKIV_NOT_ENABLED"), ("unavailable", "AGENT_CONTEXT_UNAVAILABLE")]
  )
  async def test_404_for_a_record_that_cannot_be_shown(self, client: httpx.AsyncClient, loaders: dict[str, Calls], outcome: str, answered: str) -> None:
    [path] = [path for path in PATHS if "/records/" in path]
    loaders[path].result = outcome
    response = await client.get(path)
    assert (response.status_code, code(response)) == (404, answered)
    assert response.json()["error"]["message"] and response.json()["error"]["message_en"]


class TestPicture:
  @pytest.fixture
  def readers(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Calls]:
    fakes = {
      "read_skatteverket_connection": Calls("connected"),
      "read_reported_skattekonto_saldo": Calls({"saldo": 100, "fetched_at": "2026-03-01T21:14:00.000Z"}),
    }
    for name, fake in fakes.items():
      monkeypatch.setattr(wiki_endpoints, name, fake)
    return fakes

  async def ports(self, client: httpx.AsyncClient, loaders: dict[str, Calls]) -> AgentPicturePorts:
    response = await client.get("/wiki/picture")
    assert (response.status_code, response.json()) == (200, {"data": PICTURE})
    return loaders["/wiki/picture"].seen[-1][0][3]

  async def test_runs_the_checks_behind_the_sie_import_lease_as_the_unexplained_list_does(
    self, client: httpx.AsyncClient, tenant: Seeded, loaders: dict[str, Calls], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    lease, read = Calls("answer"), Calls()
    monkeypatch.setattr(wiki_endpoints, "with_sie_external_report", lease)
    ports = await self.ports(client, loaders)
    assert ports.ledger_read is not None
    assert await ports.ledger_read(read) == "answer"
    assert lease.seen[0][0][1:] == (tenant.company_id, "unexplained.list", read)

  async def test_reads_the_skatteverket_connection_with_the_last_saldo_fetch_while_connected(
    self, client: httpx.AsyncClient, tenant: Seeded, loaders: dict[str, Calls], readers: dict[str, Calls]
  ) -> None:
    ports = await self.ports(client, loaders)
    assert ports.skatteverket is not None
    assert await ports.skatteverket() == {"state": "connected", "last_sync_at": "2026-03-01T21:14:00.000Z"}
    assert [fake.seen[0][0][1:] for fake in readers.values()] == [(tenant.company_id,)] * 2

  async def test_leaves_out_the_time_of_a_saldo_kept_after_a_disconnect(
    self, client: httpx.AsyncClient, loaders: dict[str, Calls], readers: dict[str, Calls]
  ) -> None:
    ports = await self.ports(client, loaders)
    assert ports.skatteverket is not None
    readers["read_skatteverket_connection"].result = "not_connected"
    assert await ports.skatteverket() == {"state": "not_connected", "last_sync_at": None}
    readers["read_skatteverket_connection"].result = "connected"
    readers["read_reported_skattekonto_saldo"].result = None
    assert await ports.skatteverket() == {"state": "connected", "last_sync_at": None}

  async def test_counts_what_waits_on_the_companys_people_with_the_counters_hem_and_the_menu_read(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, loaders: dict[str, Calls], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    ports = await self.ports(client, loaders)
    assert ports.waiting is not None
    await pending_operation(session, tenant, None)
    await pending_operation(session, tenant, None, company_id=await second_company(session, tenant))
    # No question waits in a company without the question list.
    assert await ports.waiting() == {"questions": 0, "proposals": 1}
    counter = Calls(2)
    monkeypatch.setattr(wiki_endpoints, "count_open_questions", counter)
    assert await ports.waiting() == {"questions": 2, "proposals": 1}
    assert counter.seen[0][0][1:] == (tenant.company_id,)

  async def test_says_whether_the_installation_has_a_cash_register_connector(
    self, client: httpx.AsyncClient, loaders: dict[str, Calls], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    ports = await self.ports(client, loaders)
    assert ports.pos_connector is not None
    for configured in (True, False):
      monkeypatch.setattr(wiki_endpoints, "is_pos_connect_configured", lambda configured=configured: configured)
      assert ports.pos_connector() is configured


async def test_the_activity_of_the_active_company(client: httpx.AsyncClient) -> None:
  assert (await client.get("/wiki/picture/activity")).json()["data"] == {
    "now": "2026-03-02T09:00:00.000Z",
    "day": "2026-03-02",
    "actors": {"key-1": {"calls_today": 14, "last_call_at": "2026-03-02T08:59:30.000Z"}},
    "capped": False,
    "memory_facts": 23,
    "work": {"by_connection": {"key-1": {"questions": 1, "proposals": 2}}, "by_label": {}},
  }


class TestAgentCard:
  PATH = "/wiki/picture/agent?card=claude"

  async def test_400_for_a_card_that_is_missing_or_is_not_a_card_id_and_reads_nothing(self, client: httpx.AsyncClient, loaders: dict[str, Calls]) -> None:
    bad = ("", "?card=", "?card=Claude", "?card=key:", "?card=key:not/an/id", f"?card=other:{RECORD_ID}", f"?card={'a' * 41}", "?card=claude%20or%201")
    for query in (*bad, "?card=claude%0A"):
      response = await client.get(f"/wiki/picture/agent{query}")
      assert (response.status_code, response.json()["type"]) == (400, "validation_error"), query
    assert loaders[self.PATH].seen == []

  async def test_404_for_a_card_the_person_cannot_list(self, client: httpx.AsyncClient, loaders: dict[str, Calls]) -> None:
    loaders[self.PATH].result = None
    response = await client.get("/wiki/picture/agent?card=chatgpt")
    assert (response.status_code, code(response)) == (404, "NOT_FOUND")

  async def test_what_the_card_did_by_the_id_of_every_kind_of_card(self, client: httpx.AsyncClient, loaders: dict[str, Calls]) -> None:
    for card in ("claude", f"key:{RECORD_ID}", f"account:{RECORD_ID}", "mcp", "local"):
      response = await client.get("/wiki/picture/agent", params={"card": card})
      assert (response.status_code, response.json()) == (200, {"data": WORK})
      assert loaders[self.PATH].seen[-1][0][3] == card
