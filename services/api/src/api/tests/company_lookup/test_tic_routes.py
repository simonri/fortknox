"""POST /lookup, GET /search and the services core reads (the route halves of src/extensions/general/tic/__tests__/lookup.test.ts and
search.test.ts). The lookups themselves are spies: their cases are in the tests of lookup.py."""

from typing import Any

import pytest
from api.common import logger
from api.company_lookup.tic import extension
from api.company_lookup.tic import lookup as lookup_module
from api.company_lookup.tic.tic_types import TICAPIError
from api.integrations.loader import FIRST_PARTY_ENTRY_POINTS
from api.parties.scb.client import ScbLookupResult
from api.parties.scb.map import facts_from_scb_company
from api.signing.bankid_provider import SERVICE_KEYS
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.banking.enable_banking_harness import body_of
from api.tests.company_lookup.bankid_harness import BankIdHarness, route
from api.web_shell.dashboard import ADDABLE_BANKID_ENGAGEMENTS_SERVICE, BANKID_ENGAGEMENTS_EXTENSION_ID
from httpx import AsyncClient
from sqlalchemy import text
from starlette.responses import Response
from structlog.testing import capture_logs

AB = "5560360793"
SCB_ROW = {
  "OrgNr": "8022334455",
  "Företagsnamn": "SEGELSÄLLSKAPET GAMBIT",
  "Juridisk form": "Ideell förening",
  "Juridisk form, kod": "61",
  "PostAdress": "Hamnvägen 3",
  "PostNr": "76140",
  "PostOrt": "Norrtälje",
  "Företagsstatus, kod": "1",
}
FAILURES = [
  (TICAPIError("no key", None, "NOT_CONFIGURED"), 503, "TIC is not configured"),
  (TICAPIError("slow down", 429, "RATE_LIMIT_EXCEEDED"), 429, "Rate limit exceeded, try again later"),
  (TICAPIError("Request timeout", None, "TIMEOUT"), 504, "TIC service did not respond in time"),
  (TICAPIError("bad number", 422), 400, "Invalid request to TIC (upstream rejected)"),
  (TICAPIError("bad gateway", 500), 502, "TIC service is temporarily unavailable"),
  (TICAPIError("network"), 502, "TIC service is temporarily unavailable"),
]


@pytest.fixture
def lookups(monkeypatch: pytest.MonkeyPatch) -> AsyncSpy:
  spy = AsyncSpy()
  monkeypatch.setattr(lookup_module, "lookup_company_by_org_number", spy)
  return spy


@pytest.fixture
def searches(monkeypatch: pytest.MonkeyPatch) -> AsyncSpy:
  spy = AsyncSpy([])
  monkeypatch.setattr(lookup_module, "search_companies_for_lookup", spy)
  return spy


async def lookup(bankid: BankIdHarness, body: Any) -> Response:
  return await bankid.call("/lookup", body)


@pytest.mark.asyncio
class TestLookupRoute:
  async def test_is_a_post_that_needs_a_session_but_no_company(self) -> None:
    """The org number stays out of the URL (#95)."""
    assert route("POST", "/lookup").skip_company_context is True
    assert [r.method for r in extension.tic_extension.api_routes or [] if r.path == "/lookup"] == ["POST"]

  @pytest.mark.parametrize("body", [{}, None, {"org_number": "  "}, {"org_number": 5560360793}, ["5560360793"]])
  async def test_answers_400_without_an_org_number(self, bankid: BankIdHarness, lookups: AsyncSpy, body: Any) -> None:
    response = await lookup(bankid, body)
    assert (response.status_code, body_of(response)) == (400, {"error": "org_number is required in the request body"})
    assert lookups.calls == []

  async def test_answers_the_company_charged_to_onboarding(self, bankid: BankIdHarness, lookups: AsyncSpy) -> None:
    lookups.answer = {"companyName": "Test AB"}
    response = await lookup(bankid, {"org_number": "556036-0793"})
    assert (response.status_code, body_of(response)) == (200, {"data": {"companyName": "Test AB"}})
    assert lookups.calls == [(("556036-0793",), {"purpose": "onboarding_lookup"})]

  async def test_answers_404_for_a_miss(self, bankid: BankIdHarness, lookups: AsyncSpy) -> None:
    response = await lookup(bankid, {"org_number": AB})
    assert (response.status_code, body_of(response)) == (404, {"error": "Company not found"})

  @pytest.mark.parametrize(("error", "status", "message"), [*FAILURES, (RuntimeError("boom"), 500, "Failed to look up company")])
  async def test_maps_failures(self, bankid: BankIdHarness, lookups: AsyncSpy, error: Exception, status: int, message: str) -> None:
    lookups.answer = error
    response = await lookup(bankid, {"org_number": AB})
    assert (response.status_code, body_of(response)) == (status, {"error": message})

  async def test_a_failure_never_logs_the_number(self, bankid: BankIdHarness, lookups: AsyncSpy, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(logger, "_should_log", lambda _level: True)
    lookups.answer = TICAPIError("bad gateway", 500)
    with capture_logs() as logs:
      await lookup(bankid, {"org_number": "820102-2343"})
    assert "upstream failure" in repr(logs)
    assert "8201022343" not in repr(logs)

  @pytest.mark.usefixtures("tic_registered")
  async def test_through_the_dispatcher_without_a_company(self, bankid: BankIdHarness, lookups: AsyncSpy, client: AsyncClient) -> None:
    lookups.answer = {"companyName": "Test AB"}
    response = await client.post("/extensions/ext/tic/lookup", json={"org_number": AB})
    assert (response.status_code, response.json()) == (200, {"data": {"companyName": "Test AB"}})


class Scb:
  def __init__(self) -> None:
    self.answer: ScbLookupResult | Exception = RuntimeError("SCB must not be asked")
    self.asked: list[str] = []

  async def lookup_by_org_number(self, org_number: str) -> ScbLookupResult:
    self.asked.append(org_number)
    if isinstance(self.answer, Exception):
      raise self.answer
    return self.answer


@pytest.fixture
def scb(monkeypatch: pytest.MonkeyPatch) -> Scb:
  scb = Scb()
  monkeypatch.setattr(extension, "is_scb_configured", lambda: True)
  monkeypatch.setattr(extension, "scb_config_from_env", lambda: None)
  monkeypatch.setattr(extension, "create_scb_client", lambda _config, **_kwargs: scb)
  return scb


@pytest.mark.asyncio
class TestScbAfterAMiss:
  NOT_FOUND = (404, {"error": "Company not found"})

  async def test_adds_the_registry_hint_when_scb_knows_the_number(self, bankid: BankIdHarness, lookups: AsyncSpy, scb: Scb) -> None:
    scb.answer = ScbLookupResult(found=True, facts=facts_from_scb_company(SCB_ROW), fetched_at="2026-09-18T08:00:00.000Z")
    response = await lookup(bankid, {"org_number": "802233-4455"})
    assert (response.status_code, body_of(response)) == (
      404,
      {
        "error": "Company not found",
        "registry": {
          "source": "scb",
          "companyName": "Segelsällskapet Gambit",
          "legalEntityType": "Ideell förening",
          "address": {"street": "Hamnvägen 3", "postalCode": "76140", "city": "Norrtälje"},
          "registration": {"fTax": None, "vat": None},
        },
      },
    )
    assert scb.asked == ["8022334455"]

  async def test_stays_a_plain_miss_when_scb_is_not_configured(
    self, bankid: BankIdHarness, lookups: AsyncSpy, scb: Scb, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(extension, "is_scb_configured", lambda: False)
    response = await lookup(bankid, {"org_number": "802233-4455"})
    assert (response.status_code, body_of(response)) == self.NOT_FOUND
    assert scb.asked == []

  async def test_never_asks_scb_about_a_personnummer(self, bankid: BankIdHarness, lookups: AsyncSpy, scb: Scb) -> None:
    response = await lookup(bankid, {"org_number": "820102-2343"})
    assert (response.status_code, body_of(response)) == self.NOT_FOUND
    assert scb.asked == []

  @pytest.mark.parametrize("answer", [ScbLookupResult(found=False, facts=[], fetched_at="2026-10-01T00:00:00Z"), RuntimeError("scb down")])
  async def test_stays_a_plain_miss_when_scb_has_no_row_or_fails(self, bankid: BankIdHarness, lookups: AsyncSpy, scb: Scb, answer: Any) -> None:
    scb.answer = answer
    response = await lookup(bankid, {"org_number": "802233-4455"})
    assert (response.status_code, body_of(response)) == self.NOT_FOUND
    assert scb.asked == ["8022334455"]


def hit(org_number: str, legal_entity_type: str) -> dict[str, Any]:
  return {"orgNumber": org_number, "result": {"companyName": "Anna Andersson", "legalEntityType": legal_entity_type}}


async def search(bankid: BankIdHarness, query: str) -> Response:
  return await bankid.call("/search", method="GET", query=query)


@pytest.mark.asyncio
class TestSearchRoute:
  async def test_answers_401_and_never_searches_when_signed_out(self, bankid: BankIdHarness, searches: AsyncSpy) -> None:
    assert (await search(bankid, "q=volvo")).status_code == 401
    assert searches.calls == []

  async def test_needs_no_company(self) -> None:
    assert route("GET", "/search").skip_company_context is True

  @pytest.mark.parametrize("query", ["", "q=ab", "q=%20%20ab%20%20"])
  async def test_answers_400_for_fewer_than_three_characters(self, bankid: BankIdHarness, searches: AsyncSpy, query: str) -> None:
    bankid.sign_in(await bankid.account(link=None))
    response = await search(bankid, query)
    assert (response.status_code, body_of(response)) == (400, {"error": "q must be at least 3 characters"})
    assert searches.calls == []

  async def test_answers_404_when_nothing_matched(self, bankid: BankIdHarness, searches: AsyncSpy) -> None:
    bankid.sign_in(await bankid.account(link=None))
    response = await search(bankid, "q=volvo")
    assert (response.status_code, body_of(response)) == (404, {"error": "Company not found"})

  async def test_answers_the_hits(self, bankid: BankIdHarness, searches: AsyncSpy) -> None:
    bankid.sign_in(await bankid.account(link=None))
    searches.answer = [hit(AB, "AB")]
    response = await search(bankid, "q=%20volvo%20")
    assert (response.status_code, body_of(response)) == (200, {"data": [hit(AB, "AB")]})
    assert searches.calls == [(("volvo",), {"purpose": "onboarding_lookup"})]

  @pytest.mark.parametrize(("link", "offered"), [("verified", ["8201022343", AB]), ("pending", [AB]), (None, [AB])])
  async def test_offers_a_sole_trader_only_to_its_owner(self, bankid: BankIdHarness, searches: AsyncSpy, link: Any, offered: list[str]) -> None:
    """crm#1456: three sole traders share a name."""
    bankid.sign_in(await bankid.account(link=link, personal_number="198201022343"))
    searches.answer = [hit("8201011239", "EF"), hit("8201022343", "EF"), hit("0201011236", "EF"), hit(AB, "AB")]
    assert [h["orgNumber"] for h in body_of(await search(bankid, "q=anna"))["data"]] == offered

  async def test_answers_404_when_every_hit_is_someone_elses_firm(self, bankid: BankIdHarness, searches: AsyncSpy) -> None:
    bankid.sign_in(await bankid.account(personal_number="198201022343"))
    searches.answer = [hit("8201011239", "EF")]
    assert (await search(bankid, "q=anna")).status_code == 404

  @pytest.mark.parametrize(("error", "status", "message"), [*FAILURES, (RuntimeError("boom"), 500, "Failed to search companies")])
  async def test_maps_failures(self, bankid: BankIdHarness, searches: AsyncSpy, error: Exception, status: int, message: str) -> None:
    bankid.sign_in(await bankid.account(link=None))
    searches.answer = error
    response = await search(bankid, "q=volvo")
    assert (response.status_code, body_of(response)) == (status, {"error": message})


@pytest.mark.asyncio
class TestServicesForCore:
  async def test_the_extension_is_loaded_and_serves_what_core_looks_up(self) -> None:
    assert FIRST_PARTY_ENTRY_POINTS[BANKID_ENGAGEMENTS_EXTENSION_ID] == "api.company_lookup.tic.extension:tic_extension"
    assert set(extension.tic_extension.services or {}) == {"fetchCompanyProfile", "lookupCompanyByOrgNumber", ADDABLE_BANKID_ENGAGEMENTS_SERVICE, *SERVICE_KEYS}

  async def test_the_lookup_is_charged_as_core_asked(self, monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = AsyncSpy({"status": "not_found"})
    monkeypatch.setattr(lookup_module, "lookup_company_outcome", outcome)
    assert await extension.lookup_company(AB, {"purpose": "api_lookup"}) == {"status": "not_found"}
    assert outcome.calls == [((AB, {"purpose": "api_lookup"}), {})]

  async def test_the_addable_engagements_are_the_stored_roles_not_joined_yet(self, bankid: BankIdHarness) -> None:
    user = await bankid.account()
    assert await extension.addable_bankid_engagements(bankid.session, user.id, []) == []
    await bankid.session.execute(
      text(
        """INSERT INTO bankid_enrichment (user_id, company_roles) VALUES (:u, '[
          {"companyRegistrationNumber": "5560360793", "positionEnd": null, "companyStatus": "Active"},
          {"companyRegistrationNumber": "5566778899", "positionEnd": null, "companyStatus": "Active"}]')"""
      ),
      {"u": user.id},
    )
    addable = await extension.addable_bankid_engagements(bankid.session, user.id, ["556677-8899", None])
    assert [role["companyRegistrationNumber"] for role in addable] == [AB]

  async def test_a_failed_read_of_the_roles_raises(self, bankid: BankIdHarness) -> None:
    user = await bankid.account()
    await bankid.session.execute(text("ALTER TABLE bankid_enrichment RENAME COLUMN company_roles TO gone"))
    with pytest.raises(Exception, match="company_roles"):
      await extension.addable_bankid_engagements(bankid.session, user.id, [])
