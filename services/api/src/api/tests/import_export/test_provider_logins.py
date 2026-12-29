"""Ports of the suites of the provider logins and of the three clients only a submitted credential reaches so far:
src/lib/providers/{fortnox/__tests__/oauth,briox/__tests__/{client,oauth},bjornlunden/__tests__/client,wint/__tests__/{client,
oauth},__tests__/bjornlunden-client-errors}.test.ts, with the Visma and Björn Lundén token calls and the company
information of each provider, which have no TS suite of their own."""

import base64
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from api.auth import rate_limit_http
from api.common import fetch as fetch_module
from api.migration_providers import company_information, provider_oauth, provider_retry
from api.migration_providers.bjornlunden_client import BjornLundenApiError, BjornLundenClient, is_bjorn_lunden_scope_error
from api.migration_providers.briox_client import BrioxApiError, BrioxClient
from api.migration_providers.provider_errors import FortnoxOAuthError
from api.migration_providers.provider_oauth import (
  FORTNOX_ASSET_SCOPES,
  FORTNOX_DOCUMENT_SCOPES,
  OAuthConfig,
  WintLoginRejectedError,
  build_fortnox_auth_url,
  build_visma_auth_url,
  exchange_briox_code,
  exchange_fortnox_code,
  exchange_visma_code,
  fortnox_consent_scopes,
  fortnox_document_scopes_approved,
  fortnox_scope_flag,
  jwt_expires_in_seconds,
  login_wint,
  refresh_bjorn_lunden_token,
  refresh_briox_token,
  refresh_fortnox_token,
  refresh_visma_token,
  refresh_wint_token,
)
from api.migration_providers.wint_client import WintApiError, WintClient
from api.settings import settings

CONFIG = OAuthConfig("client-id", "client-secret", "https://accounted.example.test/callback")
USER_KEY = "69f15a2d-0000-0000-0000-000000000000"


class Wire:
  """The network: queued answers and the requests they answered."""

  def __init__(self) -> None:
    self.answers: list[httpx.Response] = []
    self.requests: list[httpx.Request] = []

  def answer(self, *bodies: Any) -> None:
    self.answers += [httpx.Response(200, json=body) for body in bodies]

  def refuse(self, status: int, text: str = "") -> None:
    self.answers.append(httpx.Response(status, text=text))

  def __call__(self, request: httpx.Request) -> httpx.Response:
    self.requests.append(request)
    return self.answers.pop(0)

  def query(self, index: int = -1) -> dict[str, str]:
    return {key: value for key, [value] in parse_qs(self.requests[index].url.query.decode()).items()}

  def form(self) -> dict[str, str]:
    return {key: value for key, [value] in parse_qs(self.requests[-1].content.decode()).items()}


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Wire:
  wire = Wire()
  monkeypatch.setattr(rate_limit_http, "get_redis", lambda: None)
  monkeypatch.setattr(fetch_module, "_client", httpx.AsyncClient(transport=httpx.MockTransport(wire), timeout=None))

  async def no_wait(_ms: float) -> None:
    return None

  monkeypatch.setattr(provider_retry, "wait_in_execution_budget", no_wait)
  return wire


@pytest.fixture(autouse=True)
def scope_flags(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "FORTNOX_DOCUMENT_SCOPES_APPROVED", "")
  monkeypatch.setattr(settings, "FORTNOX_ASSET_SCOPES_APPROVED", "")


def query_of(url: str) -> dict[str, str]:
  return {key: value for key, [value] in parse_qs(urlsplit(url).query).items()}


def scopes_of(url: str) -> set[str]:
  return set(query_of(url)["scope"].split(" "))


class TestFortnoxScopes:
  def test_does_not_ask_for_the_document_scopes_on_an_ordinary_connect(self) -> None:
    scopes = scopes_of(build_fortnox_auth_url(CONFIG))
    assert "bookkeeping" in scopes
    assert scopes.isdisjoint(FORTNOX_DOCUMENT_SCOPES)

  def test_has_the_document_scopes_approved_and_names_both(self) -> None:
    assert fortnox_document_scopes_approved()
    assert FORTNOX_DOCUMENT_SCOPES == ("archive", "connectfile")

  def test_puts_the_attachment_scopes_in_the_document_consent_only(self) -> None:
    assert set(FORTNOX_DOCUMENT_SCOPES) <= set(fortnox_consent_scopes(documents=True))
    assert set(FORTNOX_DOCUMENT_SCOPES).isdisjoint(fortnox_consent_scopes())

  @pytest.mark.parametrize(
    ("value", "hosted", "answer"),
    [
      (None, True, True),
      (None, False, False),
      ("", True, True),
      ("true", False, True),
      (" true ", False, True),
      ("false", True, False),
      ("yes", True, False),
    ],
  )
  def test_lets_the_setting_override_the_hosted_default(self, value: str | None, hosted: bool, answer: bool) -> None:
    assert fortnox_scope_flag(value, hosted) is answer

  def test_keeps_the_asset_scope_out_until_the_portal_approves_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
    assert FORTNOX_ASSET_SCOPES == ("assets",)
    assert "assets" not in fortnox_consent_scopes()
    assert "assets" not in fortnox_consent_scopes(documents=True)
    monkeypatch.setattr(settings, "FORTNOX_ASSET_SCOPES_APPROVED", "true")
    assert "assets" in fortnox_consent_scopes()
    assert "assets" in fortnox_consent_scopes(documents=True)

  def test_leaves_the_document_scopes_out_when_the_registration_lacks_them(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "FORTNOX_DOCUMENT_SCOPES_APPROVED", "false")
    assert fortnox_consent_scopes(documents=True) == fortnox_consent_scopes()

  def test_keeps_a_document_consent_a_superset_of_an_ordinary_one(self) -> None:
    assert set(fortnox_consent_scopes()) <= set(fortnox_consent_scopes(documents=True))

  def test_asks_for_the_scopes_passed_in(self) -> None:
    assert scopes_of(build_fortnox_auth_url(CONFIG, scopes=["bookkeeping", *FORTNOX_DOCUMENT_SCOPES])) == {"bookkeeping", "archive", "connectfile"}

  def test_builds_the_url_byte_for_byte(self) -> None:
    assert build_fortnox_auth_url(CONFIG, scopes=["a", "b"], state="s~*t") == (
      "https://apps.fortnox.se/oauth-v1/auth?client_id=client-id&redirect_uri=https%3A%2F%2Faccounted.example.test%2Fcallback"
      + "&response_type=code&access_type=offline&scope=a+b&state=s%7E*t"
    )


@pytest.mark.asyncio
class TestFortnoxAndVismaTokens:
  @pytest.mark.parametrize(
    ("call", "url"),
    [(exchange_fortnox_code, "https://apps.fortnox.se/oauth-v1/token"), (exchange_visma_code, "https://identity.vismaonline.com/connect/token")],
  )
  async def test_exchanges_a_code_with_the_apps_credentials(self, wire: Wire, call: Callable[..., Awaitable[Any]], url: str) -> None:
    wire.answer({"access_token": "a", "refresh_token": "r", "expires_in": 3600})
    assert (await call(CONFIG, "the code"))["access_token"] == "a"
    [request] = wire.requests
    assert (request.method, str(request.url)) == ("POST", url)
    assert request.headers["Authorization"] == f"Basic {base64.b64encode(b'client-id:client-secret').decode()}"
    assert request.headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert wire.form() == {"grant_type": "authorization_code", "code": "the code", "redirect_uri": CONFIG.redirect_uri}

  @pytest.mark.parametrize("call", [refresh_fortnox_token, refresh_visma_token])
  async def test_refreshes(self, wire: Wire, call: Callable[..., Awaitable[Any]]) -> None:
    wire.answer({"access_token": "a2", "refresh_token": "r2", "expires_in": 3600})
    assert (await call(CONFIG, "r1"))["refresh_token"] == "r2"
    assert wire.form() == {"grant_type": "refresh_token", "refresh_token": "r1"}

  async def test_keeps_fortnoxs_error_code_and_visma_s_body(self, wire: Wire) -> None:
    wire.refuse(400, '{"error":"invalid_grant"}')
    with pytest.raises(FortnoxOAuthError) as fortnox:
      await exchange_fortnox_code(CONFIG, "c")
    assert (fortnox.value.operation, fortnox.value.status, fortnox.value.provider_code) == ("exchange", 400, "invalid_grant")
    wire.refuse(400, "invalid_grant")
    with pytest.raises(RuntimeError, match=r"^Visma token refresh failed: 400 invalid_grant$"):
      await refresh_visma_token(CONFIG, "r")

  async def test_never_refreshes_fortnox_without_the_apps_credentials(self, wire: Wire) -> None:
    with pytest.raises(FortnoxOAuthError) as refused:
      await refresh_fortnox_token(OAuthConfig("client-id", " "), "r")
    assert (refused.value.status, refused.value.provider_code) == (0, "invalid_client")
    assert wire.requests == []

  async def test_asks_visma_for_eaccounting_and_an_account_to_pick(self) -> None:
    query = query_of(build_visma_auth_url(CONFIG, state="s", prompt="nonsense"))
    assert query["prompt"] == "select_account"
    assert query["acr_values"] == "service:44643EB1-3F76-4C1C-A672-402AE8085934"
    assert query["scope"] == "ea:api offline_access ea:sales ea:accounting ea:purchase"
    assert query["state"] == "s"


@pytest.mark.asyncio
class TestBjornLunden:
  async def test_fetches_the_apps_own_token(self, wire: Wire, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "BJORN_LUNDEN_CLIENT_ID", "bl-id")
    monkeypatch.setattr(settings, "BJORN_LUNDEN_CLIENT_SECRET", "")
    with pytest.raises(RuntimeError, match="must be set"):
      await refresh_bjorn_lunden_token()
    monkeypatch.setattr(settings, "BJORN_LUNDEN_CLIENT_SECRET", "bl-secret")
    wire.answer({"access_token": "app"})
    assert await refresh_bjorn_lunden_token() == {"access_token": "app", "refresh_token": "", "token_type": "Bearer", "expires_in": 3600}
    assert wire.form() == {"grant_type": "client_credentials", "client_id": "bl-id", "client_secret": "bl-secret"}

  async def test_sends_the_bearer_token_and_the_user_key(self, wire: Wire) -> None:
    wire.answer({"name": "Arcim TEST"})
    await BjornLundenClient().get("access-token", USER_KEY, "/details")
    [request] = wire.requests
    assert str(request.url) == "https://apigateway.blinfo.se/bla-api/v1/sp/details"
    assert (request.headers["Authorization"], request.headers["User-Key"], request.headers["Accept"]) == ("Bearer access-token", USER_KEY, "application/json")

  async def test_sends_the_same_headers_for_bytes(self, wire: Wire) -> None:
    wire.answers = [httpx.Response(200, content=b"\x23\x46")]
    assert await BjornLundenClient().get_bytes("access-token", USER_KEY, "/sie/export/2025-01-01/2025-12-31") == b"\x23\x46"
    assert (wire.requests[0].headers["Authorization"], wire.requests[0].headers["User-Key"]) == ("Bearer access-token", USER_KEY)

  async def test_pages_with_page_and_rows(self, wire: Wire) -> None:
    wire.answer({"pageRequested": 2, "totalPages": 5, "totalRows": 230, "data": [{"id": 1}]})
    page = await BjornLundenClient().get_page("t", USER_KEY, "/customerinvoice/batch", page=2, page_size=50)
    assert wire.query() == {"page": "2", "rows": "50"}
    assert (page.items, page.page, page.total_pages, page.total_count) == ([{"id": 1}], 2, 5, 230)

  async def test_tolerates_a_missing_data_array(self, wire: Wire) -> None:
    wire.answer({"pageRequested": 99, "totalPages": 5, "totalRows": 230})
    assert (await BjornLundenClient().get_page("t", USER_KEY, "/customerinvoice/batch", page=99)).items == []

  async def test_asks_for_1000_rows_unless_told_otherwise(self, wire: Wire) -> None:
    wire.answer({"pageRequested": 1, "totalPages": 10, "totalRows": 9415, "data": []})
    await BjornLundenClient().get_page("t", USER_KEY, "/customerinvoice/batch")
    assert wire.query() == {"page": "1", "rows": "1000"}

  async def test_reads_a_bare_array_as_the_one_and_only_page(self, wire: Wire) -> None:
    """Read as an envelope without `data` it was an empty page: every BL migration imported no customers or suppliers."""
    wire.answer([{"id": 1}, {"id": 2}, {"id": 3}])
    page = await BjornLundenClient().get_page("t", USER_KEY, "/customer")
    assert (page.items, page.total_pages, page.total_count) == ([{"id": 1}, {"id": 2}, {"id": 3}], 1, 3)

  async def test_get_all_reads_an_array_or_an_envelope(self, wire: Wire) -> None:
    wire.answer([{"id": "1000"}, {"id": "1001"}], {"pageRequested": 1, "totalPages": 1, "totalRows": 1, "data": [{"id": "x"}]})
    assert len(await BjornLundenClient().get_all("t", USER_KEY, "/customer")) == 2
    assert await BjornLundenClient().get_all("t", USER_KEY, "/whatever") == [{"id": "x"}]

  async def test_lists_the_financial_years(self, wire: Wire) -> None:
    year = {"entityId": 9, "id": "202501", "fromDate": "2025-01-01", "toDate": "2025-12-31", "open": True}
    wire.answer([year])
    assert await BjornLundenClient().list_financial_years("t", USER_KEY) == [year]
    assert wire.requests[0].url.path.endswith("/financialyear")

  async def test_retries_a_429(self, wire: Wire) -> None:
    wire.refuse(429, "slow down")
    wire.answer({"ok": True})
    assert await BjornLundenClient().get("t", USER_KEY, "/details") == {"ok": True}

  @pytest.mark.parametrize("status", [401, 404])
  async def test_does_not_retry_a_refusal(self, wire: Wire, status: int) -> None:
    wire.refuse(status)
    with pytest.raises(BjornLundenApiError) as refused:
      await BjornLundenClient().get("t", USER_KEY, "/details")
    assert (refused.value.status_code, len(wire.requests)) == (status, 1)

  async def test_exposes_the_status_and_body_after_every_retry_of_a_500(self, wire: Wire) -> None:
    for _ in range(3):
      wire.refuse(500, '{"status":"INTERNAL_SERVER_ERROR"}')
    with pytest.raises(BjornLundenApiError) as refused:
      await BjornLundenClient().get("t", USER_KEY, "/details")
    assert (refused.value.status_code, refused.value.body, len(wire.requests)) == (500, '{"status":"INTERNAL_SERVER_ERROR"}', 3)

  async def test_a_probe_fails_on_the_first_500(self, wire: Wire) -> None:
    wire.refuse(500)
    with pytest.raises(BjornLundenApiError):
      await BjornLundenClient().get("t", USER_KEY, "/details", retry=False)
    assert len(wire.requests) == 1


SCOPE_BODY = (
  '{"headers":{},"body":{"status":"FORBIDDEN","timestamp":"2026-09-05 03:48:38","message":"Calls to details:READ is out of allowed scope for service '
  + 'provider Arcim "},"statusCode":"FORBIDDEN","statusCodeValue":403}'
)
"""What apigateway.blinfo.se answered on 2026-09-05 for a company that never activated the integration."""


class TestBjornLundenScopeError:
  def test_recognises_the_live_body(self) -> None:
    assert is_bjorn_lunden_scope_error(BjornLundenApiError("Björn Lunden API error: 403 Forbidden", 403, SCOPE_BODY))

  @pytest.mark.parametrize(
    "error",
    [
      BjornLundenApiError("403", 403, '{"message":"Forbidden"}'),
      BjornLundenApiError("403", 403),
      BjornLundenApiError("500", 500, SCOPE_BODY),
      RuntimeError("out of allowed scope"),
    ],
  )
  def test_is_false_for_anything_else(self, error: Exception) -> None:
    assert not is_bjorn_lunden_scope_error(error)


@pytest.mark.asyncio
class TestBrioxClient:
  async def test_sends_the_raw_access_token(self, wire: Wire) -> None:
    wire.answer({"data": {}})
    await BrioxClient().get("raw-token-123", "/account")
    assert wire.requests[0].headers["Authorization"] == "raw-token-123"

  async def test_reads_every_page(self, wire: Wire) -> None:
    def page(number: int, items: list[Any]) -> dict[str, Any]:
      return {"data": {"invoices": items, "metainformation": {"total_pages": 2, "current_page": number, "total_count": 3}}}

    wire.answer(page(1, [{"id": 1}, {"id": 2}]), page(2, [{"id": 3}]))
    assert await BrioxClient().get_paginated("t", "/customerinvoice", "invoices") == [{"id": 1}, {"id": 2}, {"id": 3}]
    assert [str(request.url).rsplit("/", 1)[1] for request in wire.requests] == ["customerinvoice?page=1", "customerinvoice?page=2"]

  async def test_forwards_the_limit_and_the_modified_date(self, wire: Wire) -> None:
    wire.answer({"data": {"customers": [], "metainformation": {"total_pages": 1, "current_page": 1, "total_count": 0}}})
    await BrioxClient().get_page("t", "/customer", "customers", page=2, page_size=50, from_modified_date="2026-01-01")
    assert wire.query() == {"page": "2", "limit": "50", "frommodifieddate": "2026-01-01"}

  async def test_tolerates_a_missing_metainformation_block(self, wire: Wire) -> None:
    wire.answer({"data": {"customers": [{"id": 1}]}})
    page = await BrioxClient().get_page("t", "/customer", "customers")
    assert (page.items, page.total_pages) == ([{"id": 1}], 1)

  @pytest.mark.parametrize("status", [500, 429])
  async def test_retries_what_passes(self, wire: Wire, status: int) -> None:
    wire.refuse(status)
    wire.answer({"data": {"ok": True}})
    assert await BrioxClient().get("t", "/account") == {"data": {"ok": True}}
    assert len(wire.requests) == 2

  @pytest.mark.parametrize("status", [401, 404])
  async def test_does_not_retry_a_refusal(self, wire: Wire, status: int) -> None:
    wire.refuse(status)
    with pytest.raises(BrioxApiError) as refused:
      await BrioxClient().get("t", "/account")
    assert (refused.value.status_code, len(wire.requests)) == (status, 1)

  async def test_returns_raw_bytes_or_raises_with_the_status(self, wire: Wire) -> None:
    wire.answers = [httpx.Response(200, content=b"#FLAGGA", headers={"Content-Type": "application/octet-stream"})]
    assert await BrioxClient().get_bytes("raw-token-123", "/sie/10/4") == b"#FLAGGA"
    assert wire.requests[0].url.path.endswith("/sie/10/4")
    assert wire.requests[0].headers["Authorization"] == "raw-token-123"
    wire.refuse(404, "nope")
    with pytest.raises(BrioxApiError) as refused:
      await BrioxClient().get_bytes("t", "/sie/99/4")
    assert refused.value.status_code == 404

  async def test_lists_the_years_and_picks_the_last_completed_one(self, wire: Wire) -> None:
    years = [{"id": str(9 + i), "fromdate": f"{year}-01-01", "todate": f"{year}-12-31"} for i, year in enumerate((2024, 2025, 2099))]
    wire.answer(*[{"data": {"financialyears": years}}] * 2, {"data": {"financialyears": years[2:]}}, {"data": {}})
    client = BrioxClient()
    assert await client.list_financial_years("t") == years
    assert await client.get_current_financial_year("t") == "10"
    assert await client.get_current_financial_year("t") == "11"
    with pytest.raises(BrioxApiError, match="No financial years found in Briox"):
      await client.get_current_financial_year("t")


def briox_tokens(**over: Any) -> dict[str, Any]:
  stamp = str(int(time.time()) + 7200)
  return {"data": {"client_id": "35649125", "access_token": "access-1", "refresh_token": "refresh-1", "expire_timestamp": stamp, **over}}


@pytest.mark.asyncio
class TestBrioxTokens:
  async def test_exchanges_the_account_id_and_the_application_token(self, wire: Wire) -> None:
    wire.answer(briox_tokens())
    tokens = await exchange_briox_code("35649125", "app-token-åäö")
    [request] = wire.requests
    assert (request.method, str(request.url)) == ("POST", "https://api-se.briox.services/v2/token?clientid=35649125&token=app-token-%C3%A5%C3%A4%C3%B6")
    assert (tokens["access_token"], tokens["refresh_token"]) == ("access-1", "refresh-1")

  async def test_refreshes_with_both_tokens_and_surfaces_the_rotated_pair(self, wire: Wire) -> None:
    wire.answer(briox_tokens(access_token="access-2", refresh_token="refresh-2"))
    tokens = await refresh_briox_token("refresh-1", "expired-access-1")
    assert str(wire.requests[0].url) == "https://api-se.briox.services/v2/tokenrefresh?refreshtoken=refresh-1&token=expired-access-1"
    assert (tokens["access_token"], tokens["refresh_token"]) == ("access-2", "refresh-2")

  async def test_derives_the_lifetime_from_a_string_timestamp(self, wire: Wire) -> None:
    wire.answer(briox_tokens(expire_timestamp=str(int(time.time()) + 1800)))
    assert 1700 < (await exchange_briox_code("1", "t"))["expires_in"] <= 1800

  @pytest.mark.parametrize("stamp", ["1700000000", "not-a-number"])
  async def test_falls_back_to_an_hour(self, wire: Wire, stamp: str) -> None:
    wire.answer(briox_tokens(expire_timestamp=stamp))
    assert (await exchange_briox_code("1", "t"))["expires_in"] == 3600

  @pytest.mark.parametrize(("call", "status"), [(exchange_briox_code, 401), (refresh_briox_token, 400)])
  async def test_carries_the_status_of_a_refusal(self, wire: Wire, call: Callable[..., Awaitable[Any]], status: int) -> None:
    wire.refuse(status, "Unauthorized")
    with pytest.raises(BrioxApiError) as refused:
      await call("1", "wrong-token")
    assert refused.value.status_code == status


def wint_list(items: list[Any], page: int, total: int, per_page: int = 200) -> dict[str, Any]:
  return {"Items": items, "Page": page, "NumPerPage": per_page, "TotalItems": total}


@pytest.mark.asyncio
class TestWintClient:
  async def test_sends_the_jwt_as_a_bearer_token(self, wire: Wire) -> None:
    wire.answer({})
    await WintClient().get("jwt-abc", "/api/Auth")
    assert wire.requests[0].headers["Authorization"] == "Bearer jwt-abc"

  async def test_walks_pages_until_total_items(self, wire: Wire) -> None:
    wire.answer(wint_list([{"Id": 1}, {"Id": 2}], 1, 3, 2), wint_list([{"Id": 3}], 2, 3, 2))
    assert await WintClient().get_paginated("t", "/api/Customer", page_size=2) == [{"Id": 1}, {"Id": 2}, {"Id": 3}]
    assert [wire.query(i) for i in (0, 1)] == [{"Page": "1", "NumPerPage": "2"}, {"Page": "2", "NumPerPage": "2"}]

  async def test_appends_to_a_query_the_path_already_has(self, wire: Wire) -> None:
    wire.answer(wint_list([], 1, 0))
    await WintClient().get_page("t", "/api/Voucher?IncludeTransactions=true", page=1)
    assert "/api/Voucher?IncludeTransactions=true&Page=1" in str(wire.requests[0].url)

  async def test_stops_after_a_short_page_even_when_the_total_overcounts(self, wire: Wire) -> None:
    wire.answer(wint_list([{"Id": 1}], 1, 99))
    assert len(await WintClient().get_paginated("t", "/api/Customer")) == 1

  async def test_raises_when_the_server_ignores_the_page(self, wire: Wire) -> None:
    full = wint_list([{"Id": i} for i in range(200)], 1, 400)
    wire.answer(full, full)
    with pytest.raises(WintApiError, match="did not honor Page=2"):
      await WintClient().get_paginated("t", "/api/Transaction")

  async def test_does_not_retry_a_401_and_keeps_only_the_start_of_the_body(self, wire: Wire) -> None:
    wire.refuse(401, "x" * 1000)
    with pytest.raises(WintApiError) as refused:
      await WintClient().get("t", "/api/Auth")
    assert (refused.value.status_code, refused.value.body, len(wire.requests)) == (401, "x" * 300, 1)


def jwt(**payload: Any) -> str:
  encoded = [base64.urlsafe_b64encode(json.dumps(part).encode()).decode().rstrip("=") for part in ({"alg": "HS256"}, payload)]
  return ".".join([*encoded, "signature"])


def wint_auth(**over: Any) -> dict[str, Any]:
  return {"State": "Success", "AuthTokens": {"AccessToken": jwt(exp=int(time.time()) + 900), "RefreshToken": "refresh-1"}, **over}


@pytest.mark.asyncio
class TestWintLogin:
  async def test_posts_the_login_and_returns_the_pair(self, wire: Wire) -> None:
    wire.answer(wint_auth())
    tokens = await login_wint("user@example.se", "hemligt")
    assert wire.requests[0].url.path == "/api/Auth/jwt"
    assert json.loads(wire.requests[0].content) == {"Mail": "user@example.se", "Password": "hemligt"}
    assert (tokens["refresh_token"], tokens["token_type"]) == ("refresh-1", "Bearer")
    assert tokens["expires_in"] > 800

  @pytest.mark.parametrize(
    ("sent", "state"),
    [
      ("WrongUsernameOrPassword", "WrongUsernameOrPassword"),
      (7, "ForceLoginWithBankId"),
      ("2", "AccountLocked"),
      (99, "Unknown(99)"),
      ("SomethingNewFromWint", "SomethingNewFromWint"),
      (None, "Unknown"),
      ("", "Unknown"),
    ],
  )
  async def test_rejects_any_state_but_success(self, wire: Wire, sent: Any, state: str) -> None:
    wire.answer(wint_auth(State=sent))
    with pytest.raises(WintLoginRejectedError) as refused:
      await login_wint("user@example.se", "fel")
    assert refused.value.state == state

  async def test_carries_the_status_of_an_auth_error(self, wire: Wire) -> None:
    wire.refuse(400, "bad request")
    with pytest.raises(WintApiError) as refused:
      await login_wint("user@example.se", "x")
    assert refused.value.status_code == 400

  @pytest.mark.parametrize("tokens", [{"AccessToken": None, "RefreshToken": None}, {"AccessToken": "jwt", "RefreshToken": None}])
  async def test_refuses_an_incomplete_pair(self, wire: Wire, tokens: dict[str, Any]) -> None:
    wire.answer(wint_auth(AuthTokens=tokens))
    with pytest.raises(WintApiError, match="incomplete token pair"):
      await login_wint("user@example.se", "x")

  async def test_refreshes_with_the_bare_token(self, wire: Wire) -> None:
    wire.answer(wint_auth(AuthTokens={"AccessToken": jwt(exp=int(time.time()) + 600), "RefreshToken": "refresh-2"}))
    assert (await refresh_wint_token("refresh-1"))["refresh_token"] == "refresh-2"
    assert wire.requests[0].url.path == "/api/Auth/refresh"
    assert wire.requests[0].content == b'"refresh-1"'


class TestJwtLifetime:
  def test_reads_exp(self) -> None:
    assert jwt_expires_in_seconds(jwt(exp=1_700_000_000 + 1200), 1_700_000_000_000) == 1200

  @pytest.mark.parametrize("token", ["not-a-jwt", "a.b.c", jwt(), jwt(exp="soon"), jwt(exp=1_700_000_000 - 60)])
  def test_falls_back_to_15_minutes(self, token: str) -> None:
    assert jwt_expires_in_seconds(token, 1_700_000_000_000) == 900


def test_get_oauth_config_refuses_an_unknown_provider() -> None:
  assert provider_oauth.get_oauth_config("bokio") == OAuthConfig()
  with pytest.raises(ValueError, match="Unknown provider: nope"):
    provider_oauth.get_oauth_config("nope")


def legal(name: str, number: str | None) -> dict[str, Any]:
  return {"registrationName": name, **({"companyId": number} if number else {}), "companyIdSchemeId": "SE:ORGNR"}


NUMBER = "556016-0680"
COMPANIES: dict[str, tuple[str, dict[str, Any], dict[str, Any]]] = {
  "fortnox": (
    "/3/companyinformation",
    {"CompanyName": "Bolaget AB", "OrganizationNumber": NUMBER, "Address": "Gatan 1", "City": "Umeå", "ZipCode": "901 01", "Phone1": "090", "WWW": None},
    {"address": {"streetName": "Gatan 1", "cityName": "Umeå", "postalZone": "901 01"}, "contact": {"telephone": "090", "website": None}},
  ),
  "visma": (
    "/v2/companysettings",
    {"Name": "Bolaget AB", "CorporateIdentityNumber": NUMBER, "Address1": "Gatan 1", "Email": "a@b.se", "CurrencyCode": "SEK"},
    {"address": {"streetName": "Gatan 1"}, "contact": {"email": "a@b.se"}, "baseCurrency": "SEK"},
  ),
  "briox": (
    "/v2/user/info",
    {
      "info": {
        "company_name": "Bolaget AB",
        "email": "user@b.se",
        "accounts": [{"organization_number": NUMBER, "address": {"addressline1": "Gatan 1", "country": "SE"}, "phone": "090"}],
      }
    },
    {"address": {"streetName": "Gatan 1", "countryCode": "SE"}, "contact": {"email": "user@b.se", "telephone": "090"}},
  ),
  "bokio": (
    "/v1/companies/bokio-1/company-information",
    {"name": "Bolaget AB", "organizationNumber": NUMBER, "address": {"line1": "Gatan 1", "country": "SE"}, "vatNumber": "SE1"},
    {"address": {"streetName": "Gatan 1", "countryCode": "SE"}, "vatNumber": "SE1"},
  ),
  "bjornlunden": (
    "/bla-api/v1/sp/details",
    {"name": "Bolaget AB", "orgNumber": NUMBER, "street": "Gatan 1", "zip": "901 01", "phone": "090"},
    {"address": {"streetName": "Gatan 1", "postalZone": "901 01"}, "contact": {"telephone": "090"}, "baseCurrency": "SEK"},
  ),
  "wint": (
    "/api/Auth",
    {"Name": "Bolaget AB", "Org": NUMBER, "Url": "https://b.se", "FinancialYears": [{"Start": "2025-01-01T00:00:00"}]},
    {"contact": {"website": "https://b.se"}, "fiscalYearStart": "2025-01-01", "baseCurrency": "SEK"},
  ),
}


@pytest.mark.asyncio
class TestFetchCompanyInfoDirect:
  @pytest.mark.parametrize("provider", COMPANIES)
  async def test_names_the_company_the_token_opens(self, wire: Wire, provider: str) -> None:
    path, raw, rest = COMPANIES[provider]
    wire.answer({"CompanyInformation": raw} if provider == "fortnox" else raw)
    info = await company_information.fetch_company_info_direct(provider, "token", "bokio-1")
    assert info == {"companyName": "Bolaget AB", "organizationNumber": NUMBER, "legalEntity": legal("Bolaget AB", NUMBER), **rest, "_raw": raw}
    assert wire.requests[0].url.path == path

  async def test_keeps_the_nulls_briox_states(self, wire: Wire) -> None:
    account = {"organization_number": NUMBER, "address": {"country": None}}
    wire.answer({"info": {"company_name": "Bolaget AB", "email": None, "phone": None, "accounts": [account]}})
    info = await company_information.fetch_company_info_direct("briox", "token")
    assert info is not None
    assert (info["address"], info["contact"]) == ({"countryCode": None}, {"email": None, "telephone": None})

  async def test_is_none_only_when_there_is_nothing_to_fetch(self, wire: Wire) -> None:
    for provider in ("bokio", "bjornlunden", "other"):
      assert await company_information.fetch_company_info_direct(provider, "token") is None
    assert wire.requests == []
    wire.answer({})
    assert await company_information.fetch_company_info_direct("fortnox", "token") is None
    wire.refuse(401)
    with pytest.raises(WintApiError):
      await company_information.fetch_company_info_direct("wint", "token")
