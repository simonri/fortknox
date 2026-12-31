"""The Lens client (port of src/extensions/general/tic/__tests__/tic-client.test.ts, tic-client-budget.test.ts and tic-client-search.test.ts)."""

from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from api.common.abort import timeout_error
from api.company_lookup.tic import lookup, profile, tic_client
from api.company_lookup.tic.tic_types import TICAPIError
from api.company_lookup.tic_budget import budget, cache
from api.company_lookup.tic_budget.budget import TicReservation
from api.company_lookup.tic_budget.cache import TicCacheHit
from api.settings import settings
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.company_lookup.tic_harness import PROXY_URL, Lens, sessions_of
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

AB = "5560360793"
SEARCH = f"/search-public/companies?q={AB}&query_by=registrationNumber"


def found(*documents: dict[str, Any]) -> dict[str, Any]:
  return {"found": len(documents), "hits": [{"document": d} for d in documents], "facet_counts": []}


def firm(registration_number: str, **overrides: Any) -> dict[str, Any]:
  return {
    "companyId": 1,
    "registrationNumber": registration_number,
    "names": [{"nameOrIdentifier": "Firm", "companyNamingType": "legalName"}],
    "legalEntityType": "Enskild näringsidkare",
    "registrationDate": 0,
    "isCeased": False,
    **overrides,
  }


class TestTicApiFetch:
  async def test_builds_the_proxy_url_with_an_encoded_endpoint(self, lens: Lens) -> None:
    lens.answer(200, {"data": "test"})
    assert await tic_client.tic_api_fetch(SEARCH) == {"data": "test"}
    ((url, init),) = lens.calls
    assert url == f"{PROXY_URL}?endpoint=%2Fsearch-public%2Fcompanies%3Fq%3D5560360793%26query_by%3DregistrationNumber"
    assert init["headers"] == {"Accept": "application/json"}
    assert init["signal"] is not None

  async def test_answers_none_on_404(self, lens: Lens) -> None:
    lens.answer(404, "Not found")
    assert await tic_client.tic_api_fetch("/test") is None

  @pytest.mark.parametrize(
    ("status", "reason", "code", "message"),
    [(429, None, "RATE_LIMIT_EXCEEDED", "Rate limit exceeded"), (500, "Internal Server Error", None, "TIC API error: Internal Server Error")],
  )
  async def test_raises_on_429_and_500(self, lens: Lens, status: int, reason: str | None, code: str | None, message: str) -> None:
    lens.answer(status, "no", reason=reason)
    with pytest.raises(TICAPIError) as raised:
      await tic_client.tic_api_fetch("/test")
    assert (raised.value.status_code, raised.value.code, raised.value.message) == (status, code, message)

  async def test_raises_not_configured_without_the_proxy_url(self, lens: Lens, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "TIC_API_PROXY_URL", "")
    with pytest.raises(TICAPIError) as raised:
      await tic_client.tic_api_fetch("/test")
    assert (raised.value.code, lens.calls) == ("NOT_CONFIGURED", [])

  @pytest.mark.parametrize(
    ("error", "code", "message"),
    [(RuntimeError("network failure"), None, "Failed to fetch from TIC: network failure"), (timeout_error(), "TIMEOUT", "Request timeout")],
  )
  async def test_wraps_what_fetch_raises(self, lens: Lens, error: Exception, code: str | None, message: str) -> None:
    lens.fail(error)
    with pytest.raises(TICAPIError) as raised:
      await tic_client.tic_api_fetch("/test")
    assert (raised.value.status_code, raised.value.code, raised.value.message) == (None, code, message)

  async def test_an_answer_that_is_not_json_is_a_failed_fetch(self, lens: Lens) -> None:
    lens.answer(200, "<html>")
    with pytest.raises(TICAPIError, match="Failed to fetch from TIC"):
      await tic_client.tic_api_fetch("/test")


class TestSearchCompanyByOrgNumber:
  async def test_answers_the_matching_document_and_strips_separators(self, lens: Lens) -> None:
    document = firm(AB)
    lens.answer(200, found(document))
    assert await tic_client.search_company_by_org_number("556036-0793") == document
    assert lens.endpoints == [SEARCH]

  @pytest.mark.parametrize(("asked", "queried"), [("860101-1235", "198601011235"), ("5566990023", "5566990023")])
  async def test_expands_a_personnummer_but_not_an_organisationsnummer(self, lens: Lens, asked: str, queried: str) -> None:
    lens.answer(200, found())
    await tic_client.search_company_by_org_number(asked)
    assert lens.endpoints == [f"/search-public/companies?q={queried}&query_by=registrationNumber"]

  async def test_prefers_the_active_registration(self, lens: Lens) -> None:
    closed = firm("1982010112390002", registrationDate=1_239_667_200, isCeased=True)
    current = firm("1982010112390003", companyId=2, registrationDate=1_770_000_000)
    lens.answer(200, found(closed, current))
    assert await tic_client.search_company_by_org_number("820101-1239") == current

  async def test_prefers_an_active_registration_over_a_newer_ceased_one_despite_a_stale_flag(self, lens: Lens) -> None:
    restarted = firm("1982010112390001", registrationDate=936_748_800, isCeased=True, activityStatus="isActive")
    closed = firm("1982010112390002", registrationDate=1_239_667_200, isCeased=True, activityStatus="isNoLongerActive")
    lens.answer(200, found(closed, restarted))
    assert await tic_client.search_company_by_org_number("820101-1239") == restarted

  async def test_falls_back_to_the_most_recent_registration_when_all_are_ceased(self, lens: Lens) -> None:
    older = firm("1982010112390001", registrationDate=986_774_400, isCeased=True)
    newer = firm("1982010112390002", registrationDate=1_239_667_200, isCeased=True)
    lens.answer(200, found(older, newer))
    assert await tic_client.search_company_by_org_number("820101-1239") == newer

  async def test_the_first_hit_wins_a_tie(self, lens: Lens) -> None:
    lens.answer(200, found(firm("1982010112390001", companyId=7), firm("1982010112390002", companyId=8)))
    document = await tic_client.search_company_by_org_number("820101-1239")
    assert document is not None and document["companyId"] == 7

  async def test_answers_none_without_hits(self, lens: Lens) -> None:
    lens.answer(200, found())
    assert await tic_client.search_company_by_org_number("000000-0000") is None

  async def test_rejects_a_fuzzy_near_miss(self, lens: Lens) -> None:
    """An unindexed number comes back as the closest lookalike: a stranger's company."""
    lens.answer(200, found(firm("8024245618", legalEntityType="Annan stiftelse")))
    assert await tic_client.search_company_by_org_number("8601011235") is None

  async def test_a_fragment_never_matches(self, lens: Lens) -> None:
    lens.answer(200, found(firm(AB)))
    assert await tic_client.search_company_by_org_number("556036") is None

  async def test_accepts_a_sole_traders_number_that_embeds_the_personnummer(self, lens: Lens) -> None:
    document = firm("2002010112360001")
    lens.answer(200, found(document))
    assert await tic_client.search_company_by_org_number("0201011236") == document

  async def test_accepts_an_exact_match_that_is_not_ranked_first(self, lens: Lens) -> None:
    exact = firm(AB, companyId=2)
    lens.answer(200, found(firm("5560360799"), exact))
    assert await tic_client.search_company_by_org_number("556036-0793") == exact


class TestDetailCalls:
  @pytest.mark.parametrize(
    ("call", "path", "body"),
    [
      (tic_client.get_company_documents, "documents", [{"id": "FRF_1"}]),
      (tic_client.get_fiscal_years, "fiscal-years", [{"startMonthDay": "01-01", "endMonthDay": "12-31"}]),
      (tic_client.get_payrolls, "payrolls", {"payroll2": [], "payrolls": []}),
      (tic_client.get_representatives, "representatives", {"representativeInformation": [], "representatives": []}),
      (tic_client.get_company_status, "status", []),
      (tic_client.get_beneficial_owners, "beneficial-owners", []),
    ],
  )
  async def test_reads_its_path(self, lens: Lens, call: Callable[[int], Awaitable[Any]], path: str, body: Any) -> None:
    lens.answer(200, body)
    assert await call(123) == body
    assert lens.endpoints == [f"/companies/123/{path}"]


class TestInProcessCache:
  @pytest.mark.parametrize(("status", "body"), [(200, {"found": 1}), (404, None)])
  async def test_an_answer_and_a_404_are_asked_for_once(self, lens: Lens, status: int, body: Any) -> None:
    lens.answer(status, body)
    assert [await tic_client.tic_api_fetch(SEARCH), await tic_client.tic_api_fetch(SEARCH)] == [body, body]
    assert len(lens.calls) == 1

  async def test_a_429_is_not_cached(self, lens: Lens) -> None:
    lens.answer(429, "Rate limit")
    lens.answer(200, {"found": 0})
    with pytest.raises(TICAPIError):
      await tic_client.tic_api_fetch(SEARCH)
    assert await tic_client.tic_api_fetch(SEARCH) == {"found": 0}

  async def test_endpoints_have_entries_of_their_own(self, lens: Lens) -> None:
    lens.answer(200, {"found": 1})
    lens.answer(200, [{"accountNumber": "123"}])
    assert await tic_client.tic_api_fetch("/a") == {"found": 1}
    assert await tic_client.tic_api_fetch("/b") == [{"accountNumber": "123"}]

  async def test_an_entry_expires_after_five_minutes(self, lens: Lens, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(tic_client, "time", SimpleNamespace(monotonic=lambda: clock.now))
    lens.answer(200, {"found": 1})
    await tic_client.tic_api_fetch(SEARCH)
    clock.now += 300
    await tic_client.tic_api_fetch(SEARCH)
    assert len(lens.calls) == 1
    clock.now += 1
    await tic_client.tic_api_fetch(SEARCH)
    assert len(lens.calls) == 2

  async def test_a_full_cache_drops_its_oldest_tenth(self, lens: Lens) -> None:
    lens.answer(200, {"found": 1})
    for index in range(501):
      await tic_client.tic_api_fetch(f"/{index}")
    kept = list(tic_client._proxy_cache)
    assert (len(kept), kept[0], kept[-1]) == (451, "/50", "/500")


class Budget:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.reserve = AsyncSpy(TicReservation(ok=True))
    self.read = AsyncSpy()
    self.write = AsyncSpy()
    monkeypatch.setattr(tic_client, "reserve_tic_call", self.reserve)
    monkeypatch.setattr(tic_client, "read_tic_response_cache", self.read)
    monkeypatch.setattr(tic_client, "write_tic_response_cache", self.write)

  @property
  def charged(self) -> list[tuple[str | None, str | None]]:
    return [(kwargs["purpose"], kwargs["subject"]) for _, kwargs in self.reserve.calls]


@pytest.fixture
def spies(monkeypatch: pytest.MonkeyPatch) -> Budget:
  return Budget(monkeypatch)


class TestBudgetAndSharedCache:
  async def test_reserves_under_the_callers_purpose_then_fetches_and_shares(self, lens: Lens, spies: Budget) -> None:
    lens.answer(200, {"ok": 1})
    assert await tic_client.tic_api_fetch("/companies/1/status", purpose="refresh") == {"ok": 1}
    assert spies.charged == [("refresh", None)]
    assert spies.write.calls == [(("/companies/1/status", {"ok": 1}), {})]

  async def test_an_unnamed_caller_names_no_purpose(self, lens: Lens, spies: Budget) -> None:
    lens.answer(200, {"ok": 1})
    await tic_client.tic_api_fetch("/companies/1/status")
    assert spies.charged == [(None, None)]

  async def test_a_shared_hit_costs_nothing_and_is_kept_in_process(self, lens: Lens, spies: Budget) -> None:
    spies.read.answer = TicCacheHit({"cached": True})
    for _ in range(2):
      assert await tic_client.tic_api_fetch("/companies/1/status", purpose="composer") == {"cached": True}
    assert (spies.reserve.calls, lens.calls, len(spies.read.calls)) == ([], [], 1)

  async def test_a_spent_budget_is_tics_own_rate_limit(self, lens: Lens, spies: Budget) -> None:
    spies.reserve.answer = TicReservation(ok=False, scope="purpose")
    with pytest.raises(TICAPIError) as raised:
      await tic_client.tic_api_fetch("/companies/1/status", purpose="composer")
    assert (raised.value.status_code, raised.value.code) == (429, "RATE_LIMIT_EXCEEDED")
    assert raised.value.message == "TIC call budget exhausted (purpose)"
    assert lens.calls == []

  async def test_still_calls_when_the_budget_failed_open(self, lens: Lens, spies: Budget) -> None:
    spies.reserve.answer = TicReservation(ok=True, failed_open=True)
    lens.answer(200, {"ok": 1})
    assert await tic_client.tic_api_fetch("/x") == {"ok": 1}

  async def test_never_shares_a_404_a_rate_limit_or_an_upstream_error(self, lens: Lens, spies: Budget) -> None:
    lens.answer(404, "no")
    lens.answer(429, "slow down")
    lens.answer(500, "boom")
    assert await tic_client.tic_api_fetch("/a") is None
    for path in ("/b", "/c"):
      with pytest.raises(TICAPIError):
        await tic_client.tic_api_fetch(path)
    assert spies.write.calls == []

  async def test_sends_the_proxy_secret_when_it_is_set(self, lens: Lens, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "TIC_API_PROXY_SECRET", " shared-secret ")
    lens.answer(200, {})
    await tic_client.tic_api_fetch("/x")
    assert lens.calls[0][1]["headers"] == {"Accept": "application/json", "x-proxy-secret": "shared-secret"}

  async def test_threads_the_charge_through_the_search_and_the_lookup(self, lens: Lens, spies: Budget) -> None:
    lens.answer(200, found(firm(AB)))
    await tic_client.search_company_by_org_number(AB, purpose="onboarding_lookup")
    tic_client._proxy_cache.clear()
    await lookup.lookup_company_by_org_number(AB, purpose="mcp_lookup", subject="key-1")
    tic_client._proxy_cache.clear()
    await lookup.search_companies_for_lookup("Firm", purpose="onboarding_lookup")
    assert spies.charged == [("onboarding_lookup", None), ("mcp_lookup", "key-1"), ("onboarding_lookup", None)]

  @pytest.mark.parametrize(("purpose", "charged"), [("composer", "composer"), (None, "profile")])
  async def test_charges_all_seven_calls_of_a_profile(self, lens: Lens, spies: Budget, purpose: str | None, charged: str) -> None:
    lens.answer(200, found(firm(AB, companyId=42)))
    lens.answer(200, [])
    await profile.build_company_profile(AB, purpose=purpose)
    assert spies.charged == [(charged, None)] * 7

  async def test_two_processes_pay_for_an_answer_once(self, lens: Lens, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    for module in (budget, cache):
      monkeypatch.setattr(module, "tic_budget_sessions", lambda: sessions_of(session))
    lens.answer(200, found(firm(AB)))
    first = await tic_client.tic_api_fetch(SEARCH, purpose="onboarding_lookup")
    tic_client._proxy_cache.clear()
    assert await tic_client.tic_api_fetch(SEARCH, purpose="onboarding_lookup") == first
    assert len(lens.calls) == 1
    rows = await session.execute(text("SELECT purpose, calls FROM external_call_budget WHERE provider = 'tic'"))
    assert {tuple(row) for row in rows} == {("_total", 1), ("onboarding_lookup", 1)}


class TestSearchCompaniesByName:
  async def test_queries_the_name_field_with_an_encoded_trimmed_query_and_a_cap(self, lens: Lens) -> None:
    lens.answer(200, found(firm(AB)))
    documents = await tic_client.search_companies_by_name("  Testbrand Bygg & Co  ", 5)
    assert [d["registrationNumber"] for d in documents] == [AB]
    assert lens.endpoints == ["/search-public/companies?q=Testbrand%20Bygg%20%26%20Co&query_by=names.nameOrIdentifier&per_page=5"]

  async def test_a_blank_query_asks_nothing(self, lens: Lens) -> None:
    assert await tic_client.search_companies_by_name("   ") == []
    assert lens.calls == []

  @pytest.mark.parametrize(("status", "body"), [(200, found()), (404, "")])
  async def test_answers_nothing_for_no_hits_and_a_404(self, lens: Lens, status: int, body: Any) -> None:
    lens.answer(status, body)
    assert await tic_client.search_companies_by_name("Nothing") == []

  async def test_drops_documents_without_a_number_and_caps_at_the_limit(self, lens: Lens) -> None:
    lens.answer(200, found(firm("1111111111"), firm(""), firm("2222222222"), firm("3333333333")))
    documents = await tic_client.search_companies_by_name("Testbrand", 2)
    assert [d["registrationNumber"] for d in documents] == ["1111111111", "2222222222"]

  async def test_a_repeated_query_is_one_call(self, lens: Lens) -> None:
    lens.answer(200, found(firm(AB)))
    for _ in range(2):
      await tic_client.search_companies_by_name("Testbrand")
    assert len(lens.calls) == 1
