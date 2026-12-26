"""Port of src/extensions/general/skatteverket/__tests__/api-client-connector.test.ts: a self-host with a connector key and no
Skatteverket credentials of its own goes through the hosted proxy."""

from datetime import timedelta

import pytest
import pytest_asyncio
from api.skatteverket.api_client import SYSTEM_AUTH, SkvAuth, get_skatteverket_environment
from api.skatteverket.token_store import mark_needs_reconsent
from api.tests.skatteverket.transport import Line

pytestmark = pytest.mark.asyncio

PROXY = "https://app.hosted.example/api/connect/skv/api"
AGD = "https://api.test.skatteverket.se/arbetsgivardeklaration"
NOT_OWNED = {"error": "Unknown Skatteverket connection for this key", "code": "CONNECTOR_NOT_OWNED"}


@pytest_asyncio.fixture(autouse=True)
async def connector(line: Line) -> Line:
  line.world.configure(
    SKATTEVERKET_APIGW_CLIENT_ID="",
    SKATTEVERKET_APIGW_CLIENT_SECRET="",
    SKATTEVERKET_OAUTH2_CLIENT_ID="",
    SKATTEVERKET_API_BASE_URL="",
    SKATTEVERKET_AGD_INLAMNING_API_BASE_URL="",
    SKATTEVERKET_SKATTEKONTO_API_BASE_URL="",
    CONNECTOR_KEY="gnubok_ck_test",
    CONNECT_URL="https://app.hosted.example",
  )
  await line.store("user-skv-token", "user-skv-refresh")
  return line


def own_credentials(line: Line) -> None:
  line.world.configure(
    SKATTEVERKET_APIGW_CLIENT_ID="gw-id", SKATTEVERKET_APIGW_CLIENT_SECRET="gw-secret", SKATTEVERKET_API_BASE_URL="https://api.test.example/moms"
  )


class TestThroughTheProxy:
  async def test_remaps_the_headers_and_sends_no_gateway_credentials(self, line: Line) -> None:
    line.answers(200, {"ok": True})
    assert (await line.request(path="/deklarationer")).status_code == 200

    # The unset moms base names the moms segment; the proxy resolves the real upstream.
    assert line.sent[0][0] == f"{PROXY}/moms/deklarationer"
    assert line.headers["Authorization"] == "Bearer gnubok_ck_test"
    assert line.headers["X-Connector-Upstream-Authorization"] == "Bearer user-skv-token"
    assert not {"Client_Id", "Client_Secret"} & line.headers.keys()

  async def test_maps_a_services_base_url_to_its_segment(self, line: Line) -> None:
    line.answers(200, {})
    await line.request(path="/kvittenser", base_url=f"{AGD}/hanteraredovisningsperiod/v1")
    assert line.sent[0][0] == f"{PROXY}/agd-period/kvittenser"

  async def test_mirrors_the_content_type_of_a_bodied_request(self, line: Line) -> None:
    line.answers(200, {})
    await line.request(None, "POST", "/underlag", "<xml/>", base_url=f"{AGD}/inlamning/v1", content_type="application/xml")
    url, init = line.sent[0]
    assert url == f"{PROXY}/agd-inlamning/underlag"
    assert line.headers["Content-Type"] == line.headers["X-Connector-Upstream-Content-Type"] == "application/xml"
    assert init["body"] == "<xml/>"

  async def test_a_refused_connector_key_is_access_denied_and_names_the_key(self, line: Line) -> None:
    line.answers(401, {"error": "Invalid connector key", "code": "CONNECTOR_KEY_INVALID"})
    refused = await line.refusal()
    assert refused.code == "ACCESS_DENIED"
    assert "FORTKNOX_CONNECTOR_KEY" in refused.message
    assert "SKATTEVERKET_APIGW_CLIENT_ID" not in refused.message
    assert "Utvecklarportalen" not in refused.message

  async def test_a_token_the_ledger_no_longer_vouches_for_is_session_expired(self, line: Line) -> None:
    line.answers(404, NOT_OWNED)
    refused = await line.refusal()
    assert refused.code == "SESSION_EXPIRED"
    assert "BankID" in refused.message

  async def test_names_the_token_the_call_went_out_with_so_the_flag_spares_the_one_stored_meanwhile(self, line: Line) -> None:
    # B read R1 just before the refresh margin; A refreshed and stored R2 while B's call carried R1's token.
    r1 = await line.store("r1-access", "r1-refresh", expires_in=timedelta(minutes=6), refresh_count=3, stored_ago=timedelta(minutes=54))
    line.answers(404, NOT_OWNED)
    refused = await line.refusal()
    assert refused.code == "SESSION_EXPIRED"
    assert refused.token_row is not None and refused.token_row.version is not None
    assert (refused.token_row.user_id, refused.token_row.version.row_id, refused.token_row.version.refresh_count) == (line.user_id, r1, 3)

    await line.store("r2-access", "r2-refresh", refresh_count=4)
    await mark_needs_reconsent(line.session, line.user_id, line.company_id, refused.code, refused.token_row.version)
    row = await line.world.token_row(line.company_id)
    assert row is not None and row["status"] == "active"

  async def test_a_busy_connector_is_rate_limited(self, line: Line) -> None:
    line.answers(429, {"error": "busy", "code": "CONNECTOR_RATE_LIMITED"})
    refused = await line.refusal()
    assert (refused.code, "connectorn" in refused.message) == ("RATE_LIMITED", True)


class TestPassedThroughAnswers:
  """No CONNECTOR_* code: Skatteverket itself answering, read by the normal rules."""

  async def test_the_companys_authorization(self, line: Line) -> None:
    line.answers(403, "Behörighet saknas för aktören")
    assert (await line.refusal()).code == "BEHORIGHET_SAKNAS"

  async def test_insufficient_scope_in_the_challenge_header(self, line: Line) -> None:
    line.answers(401, "", {"WWW-Authenticate": 'Bearer error="insufficient_scope", scope="agd"'})
    assert (await line.refusal()).code == "MISSING_SCOPE"

  @pytest.mark.parametrize(("status", "body"), [(401, ""), (403, {"error": "The required scopes are not authorized"})])
  async def test_the_gateways_refusal_points_at_the_connectors_operator(self, line: Line, status: int, body: object) -> None:
    line.answers(status, body)
    refused = await line.refusal()
    assert refused.code == "ACCESS_DENIED"
    assert "connectorn" in refused.message
    assert "operatör (app.hosted.example)" in refused.message
    for dead_end in ("supporten", "SKATTEVERKET_APIGW_CLIENT_ID", "Utvecklarportalen"):
      assert dead_end not in refused.message


class TestRefreshThroughTheBroker:
  @pytest.mark.parametrize(("status", "code"), [(401, "CONNECTOR_SKV_REFRESH_DEAD"), (404, "CONNECTOR_NOT_OWNED")])
  async def test_the_brokers_dead_token_dialects_are_session_expired(self, line: Line, status: int, code: str) -> None:
    await line.store("stale", "old-refresh", expires_in=timedelta(hours=-1), refresh_count=1, stored_ago=timedelta(hours=3))
    line.refresh_answers(status, f'{{"error":"no longer valid","code":"{code}"}}')
    refused = await line.refusal()
    assert refused.code == "SESSION_EXPIRED"
    assert "Sessionen har gått ut" in refused.message
    assert [url for url, _ in line.sent] == ["https://app.hosted.example/api/connect/skv/oauth/token"]

  async def test_the_brokers_502_stays_a_raw_error(self, line: Line) -> None:
    # An outage behind the broker must not tell the user to reconnect (#1155).
    await line.store("stale", "r", expires_in=timedelta(minutes=-1), refresh_count=1, stored_ago=timedelta(hours=1))
    line.refresh_answers(502, '{"error":"Skatteverket token exchange failed","code":"CONNECTOR_SKV_TOKEN_FAILED"}')
    with pytest.raises(RuntimeError, match="502"):
      await line.request()


class TestOwnCredentials:
  async def test_a_connector_key_does_not_reroute_an_instance_with_its_own(self, line: Line) -> None:
    own_credentials(line)
    line.answers(200, {"ok": True})
    await line.request(path="/deklarationer")
    assert line.sent[0][0] == "https://api.test.example/moms/deklarationer"
    assert line.headers.pop("skv_client_correlation_id")
    assert line.headers == {"Authorization": "Bearer user-skv-token", "Client_Id": "gw-id", "Client_Secret": "gw-secret"}

  async def test_a_canary_company_alone_goes_through_the_proxy(self, line: Line) -> None:
    own_credentials(line)
    line.world.configure(CONNECT_SKV_CANARY_COMPANIES=line.company_id)
    line.answers(200, {"ok": True})
    await line.request(path="/deklarationer")
    assert line.sent[0][0] == f"{PROXY}/moms/deklarationer"
    assert line.headers["Authorization"] == "Bearer gnubok_ck_test"
    assert line.headers["X-Connector-Upstream-Authorization"] == "Bearer user-skv-token"
    assert not {"Client_Id", "Client_Secret"} & line.headers.keys()

    other = await line.world.company("5560000002")
    await line.world.token(other)
    await line.request(SkvAuth("user", line.user_id, other), path="/deklarationer")
    assert len(line.sent) == 2
    assert line.sent[1][0] == "https://api.test.example/moms/deklarationer"
    assert line.headers["Client_Id"] == "gw-id"


class TestSystemMode:
  async def test_unconfigured_fails_before_any_call(self, line: Line) -> None:
    line.answers(200, {})
    assert (await line.system_refusal()).code == "SYSTEM_AUTH_FAILED"
    assert line.sent == []

  async def test_configured_goes_direct_past_the_connector(self, line: Line) -> None:
    line.world.system_auth("on")
    line.world.configure(SKATTEVERKET_SYSTEM_APIGW_CLIENT_ID="sys-gw-id", SKATTEVERKET_SYSTEM_APIGW_CLIENT_SECRET="sys-gw-secret")
    line.answers(200, {})
    await line.request(SYSTEM_AUTH)
    assert line.sent[0][0] == "https://api.test.skatteverket.se/momsdeklaration/v1/x"
    assert line.headers["Authorization"] == "Bearer stub-system-token"


class TestEnvironment:
  async def test_is_the_hosted_upstreams_in_connector_mode(self) -> None:
    assert get_skatteverket_environment() == "prod"

  async def test_follows_the_base_url_with_own_credentials(self, line: Line) -> None:
    line.world.configure(SKATTEVERKET_APIGW_CLIENT_ID="gw-id")
    assert get_skatteverket_environment() == "test"
    line.world.configure(SKATTEVERKET_API_BASE_URL="https://api.skatteverket.se/momsdeklaration/v1")
    assert get_skatteverket_environment() == "prod"
