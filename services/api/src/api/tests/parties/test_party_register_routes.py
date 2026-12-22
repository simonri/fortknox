"""Ports of the party register, list, registry, resolver and enrichment route tests (parties.api.01):

- src/app/api/parties/__tests__/route.test.ts, the GET /parties, GET /parties/[id] and POST /parties/suggest cases
  (9 of 21; the decide/merge/promote cases are in test_party_routes.py)
- src/app/api/parties/__tests__/counterparts.test.ts, the GET /parties/list and POST /parties/resolver/run cases (6 of
  10; the aliases cases are in test_party_routes.py)
- src/app/api/parties/registry/__tests__/route.test.ts (9 cases)
- src/app/api/parties/resolver/cron/__tests__/route.test.ts (5 cases; 4 ported, 1 dropped)
- src/app/api/parties/[id]/enrich/__tests__/route.test.ts (21 cases)

The register, list, suggest and resolver cases mocked the lib function the route calls (getRegister, getDossier,
suggestPartiesForCompany, getCounterpartList, resolveCompanyCounterparts) and assert its arguments; they are replaced
the same way here. The enrich cases queued Supabase answers; here the party, fact, supplier and customer rows are real
and the ported record_party_facts runs, with the SCB client, the model reader and the AI capability faked as the TS
mocked them.

Dropped: the cron's "rejects a caller without the cron secret": the cron is a Dramatiq actor with no HTTP route and no
CRON_SECRET (PLAN 4.5). The listing failure, which the route answered 500 `{failed: true}`, makes the actor raise and
the worker record the failed run (the accrual cron's precedent).
"""

from dataclasses import dataclass, field, replace
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.parties import ai_name, jobs, register_endpoints
from api.parties import list as list_module
from api.parties import register as register_module
from api.parties import suggest as suggest_module
from api.parties.resolver import run as resolver_module
from api.parties.resolver.run import RunSummary
from api.parties.scb import client as scb_client
from api.parties.scb import config as scb_config
from api.parties.scb.client import ScbCandidate, ScbLookupResult, ScbSearchResult
from api.parties.scb.map import ScbFact
from api.settings import settings
from api.tests.parties.conftest import anonymous, as_viewer, insert_customer, insert_party, insert_supplier, refuse, row
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PARTY = "11111111-1111-4111-8111-111111111111"


@dataclass
class Calls:
  args: list[tuple[Any, ...]] = field(default_factory=list)
  result: Any = None
  error: Exception | None = None

  async def __call__(self, *args: Any, **kwargs: Any) -> Any:
    self.args.append((*args[1:], kwargs))
    if self.error is not None:
      raise self.error
    return self.result


@pytest.fixture
def get_register(monkeypatch: pytest.MonkeyPatch) -> Calls:
  calls = Calls()
  monkeypatch.setattr(register_module, "get_register", calls)
  return calls


@pytest.fixture
def get_dossier(monkeypatch: pytest.MonkeyPatch) -> Calls:
  calls = Calls()
  monkeypatch.setattr(register_module, "get_dossier", calls)
  return calls


class TestGetParties:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, get_register: Calls) -> None:
    assert (await anonymous(app, "GET", "/parties")).status_code == 401

  async def test_rejects_an_unknown_view_with_400(self, client: httpx.AsyncClient, company: UUID, get_register: Calls) -> None:
    assert (await client.get("/parties?view=nope")).status_code == 400
    assert get_register.args == []

  async def test_passes_view_query_and_period_to_the_read_model_for_the_active_company(
    self, client: httpx.AsyncClient, company: UUID, get_register: Calls
  ) -> None:
    register = {
      "counts": {"suggested": 1, "suggestedSuppliers": 1, "suggestedCustomers": 0, "observed": 0, "confirmed": 3},
      "rows": [],
      "observed": [],
      "generic": {"count": 0, "expenseSek": 0, "examples": []},
      "period": "all",
    }
    get_register.result = register
    res = await client.get("/parties?view=observed&q=beijer&period=all")
    assert res.status_code == 200
    assert res.json()["data"] == register
    assert get_register.args == [(company, {"view": "observed", "q": "beijer", "period": "all"})]

  async def test_no_longer_accepts_the_register_views_that_moved_to_leverantorer_and_kunder(
    self, client: httpx.AsyncClient, company: UUID, get_register: Calls
  ) -> None:
    assert (await client.get("/parties?view=suppliers")).status_code == 400


class TestGetPartyDossier:
  async def test_returns_404_for_a_party_that_is_not_in_the_company(self, client: httpx.AsyncClient, company: UUID, get_dossier: Calls) -> None:
    get_dossier.result = None
    assert (await client.get(f"/parties/{PARTY}")).status_code == 404

  async def test_returns_404_for_a_malformed_id_without_touching_the_database(self, client: httpx.AsyncClient, company: UUID, get_dossier: Calls) -> None:
    assert (await client.get("/parties/not-a-uuid")).status_code == 404
    assert get_dossier.args == []

  async def test_returns_the_dossier(self, client: httpx.AsyncClient, company: UUID, get_dossier: Calls) -> None:
    get_dossier.result = {"party": {"id": PARTY, "displayName": "Loopia AB"}, "facts": [], "identities": [], "decisions": [], "vouchers": [], "similar": []}
    res = await client.get(f"/parties/{PARTY}")
    assert res.status_code == 200
    assert res.json()["data"]["party"]["displayName"] == "Loopia AB"
    # No period named: the whole history.
    assert get_dossier.args == [(company, PARTY, {"period": "all"})]

  async def test_reads_the_stats_for_the_period_the_list_shows(self, client: httpx.AsyncClient, company: UUID, get_dossier: Calls) -> None:
    get_dossier.result = {"party": {"id": PARTY}, "facts": [], "identities": [], "decisions": [], "vouchers": [], "similar": []}
    await client.get(f"/parties/{PARTY}", params={"period": "12m"})
    await client.get(f"/parties/{PARTY}", params={"period": "forever"})
    assert get_dossier.args == [(company, PARTY, {"period": "12m"}), (company, PARTY, {"period": "all"})]


class TestSuggest:
  async def test_runs_the_pipeline_for_the_caller_and_company(
    self, client: httpx.AsyncClient, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    summary = {"observed": 10, "suggested": 4, "skipped": 6, "created": 3, "attached": 1, "identities": 2, "facts": 5}
    calls = Calls(result=summary)
    monkeypatch.setattr(suggest_module, "suggest_parties_for_company", calls)
    res = await client.post("/parties/suggest")
    assert res.status_code == 200
    assert res.json()["data"] == summary
    assert calls.args == [(company, user.id, {})]


class TestGetCounterpartList:
  async def test_returns_401_without_a_session(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/parties/list")).status_code == 401

  async def test_rejects_an_unknown_period(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get("/parties/list?period=3y")).status_code == 400

  async def test_hands_the_page_the_list_for_the_active_company(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = Calls(result={"rows": [], "counts": {"total": 0}, "period": "12m", "scbConfigured": False})
    monkeypatch.setattr(list_module, "get_counterpart_list", calls)
    res = await client.get("/parties/list?q=anthropic&period=all")
    assert res.status_code == 200
    assert calls.args == [(company, {"q": "anthropic", "period": "all"})]
    assert res.json()["data"]["period"] == "12m"


class TestResolverRun:
  @pytest.fixture
  def resolve(self, monkeypatch: pytest.MonkeyPatch) -> Calls:
    calls = Calls()
    monkeypatch.setattr(resolver_module, "resolve_company_counterparts", calls)
    monkeypatch.setattr(settings, "COUNTERPARTY_RESOLVER_MODE", "")
    return calls

  async def test_runs_the_resolver_for_the_active_company_and_returns_the_counts(self, client: httpx.AsyncClient, company: UUID, resolve: Calls) -> None:
    resolve.result = RunSummary(company_id=str(company), strings=5, planned=2, written=2, model_lines=1, by_band={"link": 2, "tentative": 0, "nil": 0})
    res = await client.post("/parties/resolver/run")
    assert res.status_code == 200
    assert resolve.args == [(company, {"max_model_lines": 200})]
    data = res.json()["data"]
    assert (data["written"], data["skipped"]) == (2, False)

  async def test_skips_when_the_resolver_is_off(self, client: httpx.AsyncClient, company: UUID, resolve: Calls, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "COUNTERPARTY_RESOLVER_MODE", "off")
    res = await client.post("/parties/resolver/run")
    assert res.json()["data"]["skipped"] is True
    assert resolve.args == []

  async def test_does_not_leak_the_failure_text(self, client: httpx.AsyncClient, company: UUID, resolve: Calls) -> None:
    resolve.error = RuntimeError("relation counterparty_aliases does not exist")
    res = await client.post("/parties/resolver/run")
    assert res.status_code == 500
    assert "does not exist" not in res.text


# ── SCB fakes ───────────────────────────────────────────────────────────


@dataclass
class Scb:
  configured: bool = True
  lookups: list[str] = field(default_factory=list)
  searches: list[str] = field(default_factory=list)
  lookup_result: Any = None
  search_results: list[Any] = field(default_factory=list)

  async def lookup_by_org_number(self, org_number: str) -> ScbLookupResult:
    self.lookups.append(org_number)
    if isinstance(self.lookup_result, Exception):
      raise self.lookup_result
    return self.lookup_result

  async def search_by_name(self, query: str, **_: Any) -> ScbSearchResult:
    self.searches.append(query)
    result = self.search_results.pop(0) if len(self.search_results) > 1 else self.search_results[0]
    if isinstance(result, Exception):
      raise result
    return result


@pytest.fixture
def scb(monkeypatch: pytest.MonkeyPatch) -> Scb:
  fake = Scb()
  monkeypatch.setattr(scb_config, "is_scb_configured", lambda env=None: fake.configured)
  monkeypatch.setattr(scb_config, "scb_config_from_env", lambda env=None: scb_config.ScbConfig("https://scb.test", b"x", "p", 1))
  monkeypatch.setattr(scb_client, "create_scb_client", lambda *_a, **_k: fake)
  return fake


def lookup(pe: str, facts: list[tuple[str, Any]], fetched_at: str = "2026-09-03T10:00:00Z") -> ScbLookupResult:
  return ScbLookupResult(found=True, pe_org_nr=pe, row={}, facts=[ScbFact(field=f, value=v) for f, v in facts], fetched_at=fetched_at)


def not_found(pe: str) -> ScbLookupResult:
  return ScbLookupResult(found=False, pe_org_nr=pe, row=None, facts=[], fetched_at="2026-09-03T10:00:00Z")


class TestRegistryLookup:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, scb: Scb) -> None:
    assert (await anonymous(app, "GET", "/parties/registry?org_number=5562529155")).status_code == 401
    assert scb.lookups == []

  async def test_returns_403_for_a_viewer_the_lookup_exists_to_create_a_row(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, scb: Scb
  ) -> None:
    await as_viewer(session, company, user)
    assert (await client.get("/parties/registry?org_number=5562529155")).status_code == 403
    assert scb.lookups == []

  async def test_returns_503_when_scb_is_not_configured_before_validating_anything(self, client: httpx.AsyncClient, company: UUID, scb: Scb) -> None:
    scb.configured = False
    res = await client.get("/parties/registry")
    assert res.status_code == 503
    assert res.json()["error"]["code"] == "SCB_NOT_CONFIGURED"
    assert scb.lookups == []

  async def test_returns_400_without_an_org_number(self, client: httpx.AsyncClient, company: UUID, scb: Scb) -> None:
    res = await client.get("/parties/registry")
    assert res.status_code == 400
    assert res.json()["type"] == "validation_error"
    assert scb.lookups == []

  async def test_refuses_a_personnummer_with_400_and_never_calls_scb(self, client: httpx.AsyncClient, company: UUID, scb: Scb) -> None:
    res = await client.get("/parties/registry", params={"org_number": "800101-1231"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "SCB_NOT_A_LEGAL_PERSON"
    assert scb.lookups == []

  async def test_refuses_an_incomplete_number_or_a_wrong_check_digit_the_same_way(self, client: httpx.AsyncClient, company: UUID, scb: Scb) -> None:
    assert (await client.get("/parties/registry", params={"org_number": "556252-915"})).status_code == 400
    assert (await client.get("/parties/registry", params={"org_number": "5562529156"})).status_code == 400
    assert scb.lookups == []

  async def test_maps_an_scb_failure_to_502(self, client: httpx.AsyncClient, company: UUID, scb: Scb) -> None:
    scb.lookup_result = RuntimeError("boom")
    res = await client.get("/parties/registry", params={"org_number": "5562529155"})
    assert res.status_code == 502
    assert res.json()["error"]["code"] == "SCB_LOOKUP_FAILED"

  async def test_reports_a_number_the_register_does_not_hold(self, client: httpx.AsyncClient, company: UUID, scb: Scb) -> None:
    scb.lookup_result = not_found("165562529155")
    res = await client.get("/parties/registry", params={"org_number": "556252-9155"})
    assert res.status_code == 200
    assert res.json()["data"] == {"found": False, "orgNumber": "5562529155"}

  async def test_answers_with_the_display_name_and_the_summary_touching_no_table(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, scb: Scb
  ) -> None:
    scb.lookup_result = lookup(
      "165562529155",
      [
        ("legal_name", "WEBHALLEN SVERIGE AB"),
        ("vat_number", "SE556252915501"),
        ("company_status", {"code": "1", "label": "Verksamt"}),
        ("postal_address", {"street": "Storgatan 1", "co": None, "postal_code": "111 22", "city": "Stockholm"}),
      ],
      "2026-09-06T10:00:00Z",
    )
    before = await table_counts(session)
    res = await client.get("/parties/registry", params={"org_number": "16 556252-9155"})
    assert res.status_code == 200
    assert scb.lookups == ["5562529155"]
    data = res.json()["data"]
    assert (data["found"], data["orgNumber"], data["name"]) == (True, "5562529155", "Webhallen Sverige AB")
    assert (data["registry"]["legal_name"], data["registry"]["vat_number"]) == ("WEBHALLEN SVERIGE AB", "SE556252915501")
    address = data["registry"]["contact"]["address"]
    assert (address["street"], address["city"]) == ("Storgatan 1", "Stockholm")
    assert await table_counts(session) == before


async def table_counts(session: AsyncSession) -> tuple[int, ...]:
  return tuple(
    (
      await session.execute(
        text("SELECT (SELECT count(*) FROM parties), (SELECT count(*) FROM party_facts), (SELECT count(*) FROM suppliers), (SELECT count(*) FROM customers)")
      )
    ).one()
  )


# ── the resolver cron ───────────────────────────────────────────────────


class TestResolverCron:
  @pytest.fixture
  def cron(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"companies": [], "called": []}

    class SessionContext:
      async def __aenter__(self) -> AsyncSession:
        return session

      async def __aexit__(self, *args: Any) -> None:
        return None

    async def companies() -> list[str]:
      if isinstance(state["companies"], Exception):
        raise state["companies"]
      return list(dict.fromkeys(state["companies"]))

    async def resolve(_s: AsyncSession, company_id: Any, **_: Any) -> RunSummary:
      state["called"].append(company_id)
      return RunSummary(
        company_id=company_id, strings=3, already_resolved=1, planned=2, by_band={"link": 1, "tentative": 0, "nil": 1}, model_lines=2, model_failed=1, written=2
      )

    async def commit() -> None:
      return None

    monkeypatch.setattr(jobs, "AsyncSessionMaker", SessionContext)
    monkeypatch.setattr(jobs, "active_company_ids", companies)
    monkeypatch.setattr(jobs.resolver, "resolve_company_counterparts", resolve)
    monkeypatch.setattr(session, "commit", commit)
    monkeypatch.setattr(settings, "COUNTERPARTY_RESOLVER_MODE", "")
    return state

  async def test_skips_when_the_mode_is_off(self, cron: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "COUNTERPARTY_RESOLVER_MODE", "off")
    summary = await jobs.resolve_counterparts()
    assert summary.to_dict()["skipped"] is True
    assert cron["called"] == []

  async def test_runs_once_per_company_with_recent_transactions_and_sums_the_results(self, cron: dict[str, Any]) -> None:
    cron["companies"] = ["a", "a", "b"]
    summary = (await jobs.resolve_counterparts()).to_dict()
    assert cron["called"] == ["a", "b"]
    # Strings left unread by a failed model batch are counted, not hidden.
    assert (summary["total"], summary["written"], summary["strings"], summary["modelLines"], summary["modelFailed"]) == (2, 4, 6, 4, 2)

  async def test_a_company_behind_more_than_1000_recent_transactions_still_runs(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    other = await make_company(session, user)

    async def seed(company_id: UUID, count: int, days_ago: int) -> None:
      await session.execute(
        text("""
          INSERT INTO transactions (user_id, company_id, date, description, amount, currency)
          SELECT :u, :c, CURRENT_DATE - CAST(:days AS int), 'Köp ' || i, -1, 'SEK' FROM generate_series(1, CAST(:n AS int)) i
        """),
        {"u": user.id, "c": company_id, "days": days_ago, "n": count},
      )

    await seed(company, 1000, 1)
    await seed(other, 1, 1)
    await seed(await make_company(session, user), 1, 40)

    class SessionContext:
      async def __aenter__(self) -> AsyncSession:
        return session

      async def __aexit__(self, *args: Any) -> None:
        return None

    monkeypatch.setattr(jobs, "AsyncSessionMaker", SessionContext)
    active = await jobs.active_company_ids()
    assert len(active) == 2
    assert set(active) == {company, other}

  async def test_reports_a_failed_company_listing_without_leaking_the_error_text(self, cron: dict[str, Any]) -> None:
    cron["companies"] = RuntimeError("relation missing")
    with pytest.raises(RuntimeError):
      await jobs.resolve_counterparts()
    assert cron["called"] == []


# ── enrich ──────────────────────────────────────────────────────────────


async def facts(session: AsyncSession, party: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("SELECT field, value, source, reference, superseded_at FROM party_facts WHERE party_id = :p ORDER BY recorded_at, field"), {"p": party}
  )
  return [dict(r) for r in rows.mappings()]


def read_party_as(monkeypatch: pytest.MonkeyPatch, org_number: str) -> None:
  """The route reads the party with this number. parties_org_number_check stores ten digits only, so a written form
  that column refuses is put in the answer, as the TS suite does with its queued rows."""
  real = register_endpoints.attempt

  async def read(session: AsyncSession, sql: str, params: Any = None) -> Any:
    answer = await real(session, sql, params)
    if sql.startswith("SELECT id::text AS id, display_name, org_number"):
      return replace(answer, rows=[{**dict(r), "org_number": org_number} for r in answer.rows])
    return answer

  monkeypatch.setattr(register_endpoints, "attempt", read)


class TestEnrich:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, scb: Scb) -> None:
    assert (await anonymous(app, "POST", f"/parties/{PARTY}/enrich")).status_code == 401

  async def test_returns_503_when_scb_is_not_configured_before_touching_the_database(self, client: httpx.AsyncClient, company: UUID, scb: Scb) -> None:
    scb.configured = False
    res = await client.post(f"/parties/{PARTY}/enrich")
    assert res.status_code == 503
    assert res.json()["error"]["code"] == "SCB_NOT_CONFIGURED"

  async def test_returns_404_for_a_party_outside_the_company(self, client: httpx.AsyncClient, company: UUID, scb: Scb) -> None:
    assert (await client.post(f"/parties/{PARTY}/enrich")).status_code == 404
    assert scb.lookups == []

  async def test_refuses_a_sole_trader_with_400_and_never_calls_scb(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, scb: Scb
  ) -> None:
    party = await insert_party(session, company, user.id, org_number="8001011234")
    res = await client.post(f"/parties/{party}/enrich")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "SCB_NOT_A_LEGAL_PERSON"
    assert scb.lookups == []

  async def test_looks_up_a_number_stored_in_its_twelve_digit_form(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, scb: Scb, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    sent: list[Any] = []

    async def json_(_config: Any, _method: str, _path: str, body: Any) -> Any:
      sent.append(body)
      return [{"OrgNr": "5560125790", "Företagsnamn": "AKTIEBOLAGET VOLVO"}]

    real = scb_client.ScbClient(scb_config.ScbConfig("https://scb.test", b"x", "p", 1), json=json_)
    monkeypatch.setattr(scb_client, "create_scb_client", lambda *_a, **_k: real)
    party = await insert_party(session, company, user.id, org_number="5560125790")
    read_party_as(monkeypatch, "165560125790")
    res = await client.post(f"/parties/{party}/enrich")
    assert res.status_code == 200
    assert res.json()["data"]["found"] is True
    assert sent == [scb_client.identity_lookup_body("5560125790")]
    assert {f["reference"]["pe_org_nr"] for f in await facts(session, party)} == {"165560125790"}

  async def test_refuses_a_foreign_number_whose_digits_read_as_a_swedish_company(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, scb: Scb, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    party = await insert_party(session, company, user.id, org_number="5560125790")
    read_party_as(monkeypatch, "BE5560125790")
    res = await client.post(f"/parties/{party}/enrich")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "SCB_NOT_A_LEGAL_PERSON"
    assert scb.lookups == []

  async def test_maps_an_scb_failure_to_502(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, scb: Scb) -> None:
    party = await insert_party(session, company, user.id, org_number="5560125790")
    scb.lookup_result = RuntimeError("boom")
    res = await client.post(f"/parties/{party}/enrich")
    assert res.status_code == 502
    assert res.json()["error"]["code"] == "SCB_LOOKUP_FAILED"

  async def test_reports_not_found_without_writing_anything(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, scb: Scb
  ) -> None:
    party = await insert_party(session, company, user.id, org_number="5560125790")
    scb.lookup_result = not_found("165560125790")
    res = await client.post(f"/parties/{party}/enrich")
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["found"], data["orgNumber"]) == (False, "5560125790")
    assert await facts(session, party) == []

  async def test_records_the_facts_with_provenance_and_fills_an_empty_legal_name(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, scb: Scb
  ) -> None:
    party = await insert_party(session, company, user.id, display_name="Beijer Byggmaterial AB", org_number="5560125790")
    scb.lookup_result = lookup("165560125790", [("legal_name", "Beijer Byggmaterial AB"), ("f_tax", {"code": "1", "label": "Godkänd för F-skatt"})])
    res = await client.post(f"/parties/{party}/enrich")
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["found"], data["inserted"], len(data["facts"])) == (True, 2, 2)
    recorded = await facts(session, party)
    assert [(f["field"], f["value"], f["source"], f["reference"]) for f in recorded] == [
      ("f_tax", {"code": "1", "label": "Godkänd för F-skatt"}, "registry_scb", {"layout": "Je", "pe_org_nr": "165560125790"}),
      ("legal_name", "Beijer Byggmaterial AB", "registry_scb", {"layout": "Je", "pe_org_nr": "165560125790"}),
    ]
    assert scb.lookups == ["5560125790"]
    assert (await row(session, "parties", party))["legal_name"] == "Beijer Byggmaterial AB"

  async def test_fills_empty_supplier_contact_fields_from_the_register_never_a_typed_one_and_reports_what_it_filled(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, scb: Scb
  ) -> None:
    party = await insert_party(session, company, user.id, display_name="Webhallen Sverige AB", org_number="5565588224", legal_name="WEBHALLEN SVERIGE AB")
    supplier = await insert_supplier(session, company, user.id, name="Webhallen Sverige AB", email="faktura@webhallen.com", party_id=party)
    scb.lookup_result = lookup(
      "165565588224",
      [
        ("legal_name", "WEBHALLEN SVERIGE AB"),
        ("email", "info@webhallen.com"),
        ("phone", "086736000"),
        ("postal_address", {"co": None, "street": "TELEGRAFGATAN 4", "postal_code": "169 72", "city": "SOLNA"}),
      ],
      "2026-09-05T10:00:00Z",
    )
    res = await client.post(f"/parties/{party}/enrich")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["renamedTo"] is None
    assert data["filled"] == {"suppliers": ["phone", "address_line1", "address_line2", "postal_code", "city"]}
    stored = await row(session, "suppliers", supplier)
    assert (stored["email"], stored["phone"], stored["address_line1"], stored["city"]) == ("faktura@webhallen.com", "086736000", "TELEGRAFGATAN 4", "SOLNA")

  async def test_renames_a_memo_named_party_and_its_supplier_row_to_the_registry_name_in_title_case_and_reports_it(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, scb: Scb
  ) -> None:
    party = await insert_party(session, company, user.id, display_name="Webhallen Oktober", org_number="5565588224")
    supplier = await insert_supplier(session, company, user.id, name="Webhallen Oktober", party_id=party)
    customer = await insert_customer(session, company, user.id, name="Webhallen Oktober", party_id=party)
    scb.lookup_result = lookup("165565588224", [("legal_name", "WEBHALLEN SVERIGE AB")], "2026-09-05T10:00:00Z")
    res = await client.post(f"/parties/{party}/enrich")
    assert res.status_code == 200
    assert res.json()["data"]["renamedTo"] == "Webhallen Sverige AB"
    stored = await row(session, "parties", party)
    assert (stored["display_name"], stored["legal_name"]) == ("Webhallen Sverige AB", "WEBHALLEN SVERIGE AB")
    assert (await row(session, "suppliers", supplier))["name"] == "Webhallen Sverige AB"
    assert (await row(session, "customers", customer))["name"] == "Webhallen Sverige AB"

  async def test_keeps_the_supplier_and_customer_names_when_the_database_refuses_the_rename(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, scb: Scb
  ) -> None:
    # parties_share_register_guard refuses a member's rename of a party the aktiebok names (no upstream case).
    party = await insert_party(session, company, user.id, display_name="Webhallen Oktober", org_number="5565588224")
    supplier = await insert_supplier(session, company, user.id, name="Webhallen Oktober", party_id=party)
    await refuse(session, "parties", when="BEFORE UPDATE OF display_name", message="SHARE_REGISTER_HOLDER_ADMIN_ONLY", errcode="42501")
    scb.lookup_result = lookup("165565588224", [("legal_name", "WEBHALLEN SVERIGE AB")], "2026-09-05T10:00:00Z")
    res = await client.post(f"/parties/{party}/enrich")
    assert res.status_code == 200
    assert res.json()["data"]["renamedTo"] is None
    assert (await row(session, "parties", party))["display_name"] == "Webhallen Oktober"
    assert (await row(session, "suppliers", supplier))["name"] == "Webhallen Oktober"

  async def test_keeps_a_display_name_that_already_is_the_registry_name_spelling_aside(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, scb: Scb
  ) -> None:
    party = await insert_party(session, company, user.id, display_name="Visma Spcs AB", org_number="5562529155")
    supplier = await insert_supplier(session, company, user.id, name="Visma Spcs AB", party_id=party)
    scb.lookup_result = lookup("165562529155", [("legal_name", "VISMA SPCS AB")], "2026-09-05T10:00:00Z")
    res = await client.post(f"/parties/{party}/enrich")
    assert res.json()["data"]["renamedTo"] is None
    stored = await row(session, "parties", party)
    assert (stored["display_name"], stored["legal_name"]) == ("Visma Spcs AB", "VISMA SPCS AB")
    assert (await row(session, "suppliers", supplier))["name"] == "Visma Spcs AB"

  async def test_replaces_a_document_sourced_legal_name_with_the_registry_name_but_never_one_a_person_entered(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, scb: Scb
  ) -> None:
    party = await insert_party(session, company, user.id, display_name="Beijer Bygg", org_number="5560125790", legal_name="Beijer Bygg")
    await session.execute(
      text("INSERT INTO party_facts (party_id, company_id, user_id, field, value, source) VALUES (:p, :c, :u, 'legal_name', '\"Beijer Bygg\"'::jsonb, 'user')"),
      {"p": party, "c": company, "u": user.id},
    )
    scb.lookup_result = lookup("165560125790", [("legal_name", "AKTIEBOLAGET VOLVO")])
    res = await client.post(f"/parties/{party}/enrich")
    assert res.status_code == 200
    stored = await row(session, "parties", party)
    assert (stored["display_name"], stored["legal_name"]) == ("Beijer Bygg", "Beijer Bygg")


def search(query: str, mode: str = "starts_with", total: int = 0, candidates: list[ScbCandidate] | None = None) -> ScbSearchResult:
  return ScbSearchResult(query=query, mode=mode, total=total, truncated=False, candidates=candidates or [])  # type: ignore[arg-type]


@dataclass
class Ai:
  available: bool = False
  capability: bool = True
  reading: Any = None
  calls: list[list[str]] = field(default_factory=list)


@pytest.fixture
def ai(monkeypatch: pytest.MonkeyPatch) -> Ai:
  state = Ai()

  async def read(texts: list[str]) -> Any:
    state.calls.append(texts)
    return state.reading

  async def capability(_s: Any, _c: Any, _cap: str) -> bool:
    return state.capability

  monkeypatch.setattr(ai_name, "ai_name_available", lambda: state.available)
  monkeypatch.setattr(ai_name, "read_counterpart_name", read)
  from api.companies import capabilities

  monkeypatch.setattr(capabilities, "has_capability", capability)
  return state


async def voucher_text(session: AsyncSession, party: UUID, company: UUID, user: User, texts: list[str]) -> None:
  import json

  await session.execute(
    text("INSERT INTO party_facts (party_id, company_id, user_id, field, value, source) VALUES (:p, :c, :u, 'voucher_text', CAST(:v AS jsonb), 'ledger')"),
    {"p": party, "c": company, "u": user.id, "v": json.dumps(texts)},
  )


class TestEnrichCandidates:
  async def test_returns_503_when_scb_is_not_configured_and_404_for_a_foreign_party(self, client: httpx.AsyncClient, company: UUID, scb: Scb, ai: Ai) -> None:
    scb.configured = False
    assert (await client.get(f"/parties/{PARTY}/enrich/candidates")).status_code == 503
    scb.configured = True
    assert (await client.get(f"/parties/{PARTY}/enrich/candidates")).status_code == 404
    assert scb.searches == []

  async def test_searches_on_the_party_name_by_default_and_on_q_when_given(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, scb: Scb, ai: Ai
  ) -> None:
    party = await insert_party(session, company, user.id, display_name="Adobe Systems Software")
    result = search("Adobe Systems Software", total=2)
    scb.search_results = [result]
    res = await client.get(f"/parties/{party}/enrich/candidates")
    assert res.status_code == 200
    assert res.json()["data"] == {**result.to_dict(), "queries": ["Adobe Systems Software"], "foreign": None, "aiRead": None}
    assert scb.searches[-1] == "Adobe Systems Software"
    await client.get(f"/parties/{party}/enrich/candidates", params={"q": "Adobe Nordic"})
    assert scb.searches[-1] == "Adobe Nordic"

  async def test_reads_the_legal_person_out_of_the_voucher_text_and_stops_at_the_first_query_with_a_hit(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, scb: Scb, ai: Ai
  ) -> None:
    party = await insert_party(session, company, user.id, display_name="TIC identity")
    await voucher_text(
      session,
      party,
      company,
      user,
      ["TIC identity     BG 0000005786439 Bg-bet. via internet · Faktura 20250746, The Intelligence Company AB (publ). TIC Identity-abonnemang."],
    )
    hit = ScbCandidate(org_number="5567890123", name="TIC Identity AB", city=None, legal_form_code=None, active=True)
    scb.search_results = [search("The Intelligence Company", "contains"), search("TIC identity", total=1, candidates=[hit])]
    res = await client.get(f"/parties/{party}/enrich/candidates")
    assert res.status_code == 200
    assert scb.searches == ["The Intelligence Company", "TIC identity"]
    data = res.json()["data"]
    assert data["queries"] == ["The Intelligence Company", "TIC identity"]
    assert len(data["candidates"]) == 1

  async def test_lets_the_model_read_a_bank_memo_once_keeps_the_reading_as_a_fact_and_searches_on_it(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, scb: Scb, ai: Ai
  ) -> None:
    ai.available = True
    ai.reading = ai_name.AiNameReading(name="Booking.com", country="NL", vat_number=None, confidence="high", model="m")
    party = await insert_party(session, company, user.id, display_name="Hotel at Booking.com")
    await voucher_text(session, party, company, user, ["Hotel at Booking.com K3667 Kortköp/uttag · Hotell, svenskt boende, 12% moms"])
    res = await client.get(f"/parties/{party}/enrich/candidates")
    assert res.status_code == 200
    assert ai.calls == [["Hotel at Booking.com", "Hotel at Booking.com K3667 Kortköp/uttag · Hotell, svenskt boende, 12% moms"]]
    # A Dutch reading: no SCB call, the picker explains, the reading is shown.
    assert scb.searches == []
    data = res.json()["data"]
    assert data["foreign"] == {"name": "Booking.com", "country": "NL"}
    assert data["aiRead"] == {"name": "Booking.com", "country": "NL"}
    model_facts = [f for f in await facts(session, party) if f["source"] == "model"]
    assert [f["field"] for f in model_facts] == ["ai_name"]

    # Cached: no second model call, and a Swedish reading is searched for.
    ai.calls.clear()
    uber = await insert_party(session, company, user.id, display_name="UBER *TRIP HELP.UBER.COM")
    await session.execute(
      text("""
        INSERT INTO party_facts (party_id, company_id, user_id, field, value, source)
        VALUES (:p, :c, :u, 'ai_name', '{"name": "Uber Sweden AB", "country": "SE", "vatNumber": null, "confidence": "high", "model": "m"}'::jsonb, 'model')
      """),
      {"p": uber, "c": company, "u": user.id},
    )
    hit = ScbCandidate(org_number="5567890123", name="Uber Sweden AB", city=None, legal_form_code=None, active=True)
    scb.search_results = [search("Uber Sweden", total=1, candidates=[hit])]
    second = await client.get(f"/parties/{uber}/enrich/candidates")
    assert ai.calls == []
    assert scb.searches[-1] == "Uber Sweden"
    assert second.json()["data"]["aiRead"] == {"name": "Uber Sweden AB", "country": "SE"}

  async def test_does_not_call_the_model_when_the_rules_already_anchored_a_name_when_the_company_lacks_the_ai_capability_or_when_no_model_is_configured(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, scb: Scb, ai: Ai
  ) -> None:
    ai.available = True
    scb.search_results = [search("Visma Spcs", total=1)]
    visma = await insert_party(session, company, user.id, display_name="Visma Spcs AB")
    await client.get(f"/parties/{visma}/enrich/candidates")
    assert ai.calls == []
    booking = await insert_party(session, company, user.id, display_name="Hotel at Booking.com")
    ai.capability = False
    await client.get(f"/parties/{booking}/enrich/candidates")
    assert ai.calls == []
    ai.capability = True
    ai.available = False
    await client.get(f"/parties/{booking}/enrich/candidates")
    assert ai.calls == []

  async def test_never_asks_scb_about_a_foreign_company_and_says_which_one_it_read(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, scb: Scb, ai: Ai
  ) -> None:
    party = await insert_party(session, company, user.id, display_name="Framer B.V.")
    await voucher_text(session, party, company, user, ["Utlägg Framer · Framer B.V. (NL), webbdesignverktyg."])
    res = await client.get(f"/parties/{party}/enrich/candidates")
    assert res.status_code == 200
    assert scb.searches == []
    data = res.json()["data"]
    assert (data["queries"], data["candidates"]) == ([], [])
    assert data["foreign"] == {"name": "Framer B.V.", "legalForm": "B.V.", "country": "NL"}

  async def test_maps_an_scb_failure_to_502(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, scb: Scb, ai: Ai) -> None:
    party = await insert_party(session, company, user.id, display_name="Adobe")
    scb.search_results = [RuntimeError("boom")]
    res = await client.get(f"/parties/{party}/enrich/candidates")
    assert res.status_code == 502
    assert res.json()["error"]["code"] == "SCB_LOOKUP_FAILED"


class TestEnrichWithAPickedOrgNumber:
  async def test_rejects_a_malformed_number_a_sole_trader_and_a_party_that_already_has_one(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, scb: Scb
  ) -> None:
    party = await insert_party(session, company, user.id)
    assert (await client.post(f"/parties/{party}/enrich", json={"orgNumber": "12"})).status_code == 400
    assert (await client.post(f"/parties/{party}/enrich", json={"orgNumber": "8001011234"})).status_code == 400
    numbered = await insert_party(session, company, user.id, display_name="Adobe", org_number="5564300142")
    res = await client.post(f"/parties/{numbered}/enrich", json={"orgNumber": "5564082161"})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "CONFLICT"
    assert scb.lookups == []

  async def test_refuses_a_number_another_live_party_already_holds_naming_it(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, scb: Scb
  ) -> None:
    party = await insert_party(session, company, user.id)
    await insert_party(session, company, user.id, display_name="Adobe Systems Nordic AB", org_number="5564082161")
    res = await client.post(f"/parties/{party}/enrich", json={"orgNumber": "5564082161"})
    assert res.status_code == 409
    details = res.json()["error"]["details"]
    assert (details["reason"], details["displayName"]) == ("org_number_taken", "Adobe Systems Nordic AB")
    assert scb.lookups == []

  async def test_sets_the_number_as_a_user_fact_then_fetches_by_number(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, scb: Scb
  ) -> None:
    party = await insert_party(session, company, user.id, display_name="Adobe")
    scb.lookup_result = lookup("165564082161", [("legal_name", "Adobe Systems Nordic Aktiebolag")])
    res = await client.post(f"/parties/{party}/enrich", json={"orgNumber": "556408-2161"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["found"], data["orgNumber"]) == (True, "5564082161")
    user_facts = [f for f in await facts(session, party) if f["source"] == "user"]
    assert [(f["field"], f["value"], f["reference"]) for f in user_facts] == [("org_number", "5564082161", {"picked_from": "scb_search"})]
    assert scb.lookups == ["5564082161"]
    assert (await row(session, "parties", party))["org_number"] == "5564082161"
