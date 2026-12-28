"""Ports of src/extensions/general/skatteverket/__tests__/authorize-connector.test.ts and status-route.test.ts, plus /disconnect.
The flow each /authorize records is read back from oauth_flows."""

import json
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from api.auth.oauth_flows import peek_oauth_flow_state
from api.skatteverket import connect_routes, route_support
from api.skatteverket.skattekonto_sync import SKATTEKONTO_UNAVAILABLE_KEY
from api.tests.banking.ingest_world import failing_statement
from api.tests.fixtures.pg import insert_user
from api.tests.skatteverket.doors import REDOVISARE, Doors
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

APP = "https://instans.example.se"
CALLBACK = "/extensions/ext/skatteverket/callback"
CONNECTOR = {"baseUrl": "https://app.hosted.example/connect/skv", "key": "gnubok_ck_test"}
BROKER = {
  "authorizeUrl": "https://peroauth2.test.skatteverket.se/oauth2/v1/per/authorize?broker=1",
  "redirectUri": f"https://app.hosted.example{CALLBACK}",
  "connectorState": "signed-cs",
}


@pytest.fixture(autouse=True)
def app_origin(doors: Doors) -> None:
  doors.world.configure(FRONTEND_BASE_URL=APP, SKV_OAUTH_BASE_URL="", CREDENTIALS_ENCRYPTION_KEY="test-credentials-key")


async def flows(doors: Doors) -> list[dict[str, Any]]:
  rows = await doors.session.execute(text("SELECT * FROM oauth_flows WHERE kind = 'skatteverket'"))
  return [dict(row) for row in rows.mappings()]


async def authorize(doors: Doors, query: dict[str, str] | None = None) -> tuple[int, str]:
  response = await doors.response("GET", "/authorize", query=query)
  return response.status_code, response.headers.get("location", "")


class TestConnectorMode:
  @pytest.fixture
  def broker(self, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    started: list[dict[str, Any]] = []

    async def start(connector: Any, **request: Any) -> Any:
      started.append({"connector": connector, **request})
      return BROKER

    monkeypatch.setattr(connect_routes, "skatteverket_connector_mode", lambda: CONNECTOR)
    monkeypatch.setattr(connect_routes, "start_connector_authorization", start)
    return started

  async def test_starts_through_the_broker_and_records_its_redirect_uri_and_state(self, doors: Doors, broker: list[dict[str, Any]]) -> None:
    assert await authorize(doors) == (307, BROKER["authorizeUrl"])
    [flow] = await flows(doors)
    [started] = broker
    assert started == {
      "connector": CONNECTOR,
      "company_ref": doors.company_id,
      # The instance's own callback, where the hosted one bounces the browser back to.
      "return_url": f"{APP}{CALLBACK}",
      "state": flow["id"],
      "code_challenge": started["code_challenge"],
    }
    # What Skatteverket saw is what the exchange must repeat.
    assert (flow["redirect_uri"], flow["connector_state"], flow["return_to"]) == (BROKER["redirectUri"], "signed-cs", None)
    assert (str(flow["company_id"]), str(flow["user_id"]), flow["origin"]) == (doors.company_id, doors.user_id, APP)

  async def test_answers_502_with_operator_guidance_when_the_broker_refuses(self, doors: Doors, monkeypatch: pytest.MonkeyPatch, broker: Any) -> None:
    async def refused(*_: Any, **__: Any) -> Any:
      raise RuntimeError("Connector authorize-url failed (403): quota")

    monkeypatch.setattr(connect_routes, "start_connector_authorization", refused)
    status, body = await doors.call("GET", "/authorize")
    assert status == 502
    assert "FORTKNOX_CONNECTOR_KEY" in body["error"]
    assert await flows(doors) == []


class TestDirectMode:
  async def test_always_requires_the_providers_consent(self, doors: Doors) -> None:
    before = await doors.world.token_row(doors.company_id)
    status, location = await authorize(doors)
    assert status == 307
    assert urlsplit(location).hostname == "peroauth2.test.skatteverket.se"
    assert len(await flows(doors)) == 1
    assert await doors.world.token_row(doors.company_id) == before

  async def test_records_the_origin_the_return_path_and_the_verifier(self, doors: Doors) -> None:
    doors.world.configure(SKV_OAUTH_BASE_URL="https://oauth.example")
    _, location = await authorize(doors, {"return_to": "/settings/tax"})
    sent = {key: value[0] for key, value in parse_qs(urlsplit(location).query).items()}
    [flow] = await flows(doors)
    assert (sent["state"], sent["redirect_uri"]) == (flow["id"], f"https://oauth.example{CALLBACK}")
    assert sent["code_challenge"]
    assert (flow["origin"], flow["redirect_uri"], flow["connector_state"], flow["return_to"]) == (
      APP,
      f"https://oauth.example{CALLBACK}",
      None,
      "/settings/tax",
    )
    # Stored encrypted.
    assert flow["code_verifier"]
    assert await peek_oauth_flow_state(doors.session, flow["id"], "skatteverket") is not None

  async def test_the_web_apps_call_reads_the_page_as_json_and_a_brand_page_is_the_origin(self, doors: Doors) -> None:
    doors.world.brand("brand.example")
    response = await doors.response("GET", "/authorize", headers={"accept": "application/json", "origin": "https://brand.example"})
    assert response.status_code == 200
    assert urlsplit(json.loads(bytes(response.body))["redirect"]).hostname == "peroauth2.test.skatteverket.se"
    assert [flow["origin"] for flow in await flows(doors)] == ["https://brand.example"]

  async def test_expired_flows_are_swept_on_the_way_in(self, doors: Doors) -> None:
    await authorize(doors)
    await doors.session.execute(text("UPDATE oauth_flows SET expires_at = now() - interval '2 hours'"))
    old = (await flows(doors))[0]["id"]
    await authorize(doors)
    assert old not in {flow["id"] for flow in await flows(doors)}

  async def test_drops_a_return_to_that_is_not_an_in_app_path(self, doors: Doors) -> None:
    await authorize(doors, {"return_to": "//evil.example"})
    assert [flow["return_to"] for flow in await flows(doors)] == [None]

  async def test_still_starts_the_flow_when_the_purge_fails(self, doors: Doors) -> None:
    async with failing_statement(doors.session, "DELETE FROM oauth_flows"):
      assert (await authorize(doors))[0] == 307
    assert len(await flows(doors)) == 1


class TestALinkThatNamesTheCompany:
  async def named(self, doors: Doors, role: str | None) -> str:
    owner = await insert_user(doors.session)
    company_id = await make_company(doors.session, owner, name="Annat AB", active=False)
    if role:
      await doors.session.execute(
        text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, :r)"), {"c": company_id, "u": UUID(doors.user_id), "r": role}
      )
    return str(company_id)

  async def test_binds_the_flow_to_the_named_company_and_tags_the_landing_page(self, doors: Doors, monkeypatch: pytest.MonkeyPatch) -> None:
    other = await self.named(doors, "admin")
    asked: list[str] = []

    async def capability(_session: Any, company_id: Any, _key: str) -> None:
      asked.append(str(company_id))

    monkeypatch.setattr(route_support, "require_capability", capability)
    status, _ = await authorize(doors, {"return_to": "/settings/skatteverket", "company_id": other})
    assert status == 307
    assert asked == [other]
    [flow] = await flows(doors)
    assert (str(flow["company_id"]), str(flow["user_id"]), flow["return_to"]) == (other, doors.user_id, f"/settings/skatteverket?skv_company={other}")

  async def test_lands_on_the_settings_page_when_the_link_names_no_return_path(self, doors: Doors) -> None:
    other = await self.named(doors, "member")
    await authorize(doors, {"company_id": other})
    [flow] = await flows(doors)
    assert (str(flow["company_id"]), flow["return_to"]) == (other, f"/settings/skatteverket?skv_company={other}")

  async def test_the_active_company_named_needs_no_membership_read(self, doors: Doors) -> None:
    async with failing_statement(doors.session, "FROM company_members"):
      status, _ = await authorize(doors, {"company_id": doors.company_id})
    assert status == 307
    assert [flow["return_to"] for flow in await flows(doors)] == [f"/settings/skatteverket?skv_company={doors.company_id}"]

  async def test_keeps_the_active_company_when_the_link_names_none(self, doors: Doors) -> None:
    await authorize(doors, {"return_to": "/"})
    assert [(str(flow["company_id"]), flow["return_to"]) for flow in await flows(doors)] == [(doors.company_id, "/")]

  @pytest.mark.parametrize("role", [None, "invoicer"])
  async def test_refuses_a_stranger_and_the_invoicing_only_role_with_the_reason(self, doors: Doors, role: str | None) -> None:
    other = await self.named(doors, role)
    status, location = await authorize(doors, {"return_to": "/settings/skatteverket", "company_id": other})
    url = urlsplit(location)
    assert (status, f"{url.scheme}://{url.netloc}", url.path) == (307, APP, "/settings/skatteverket")
    assert "inloggad med" in parse_qs(url.query)["skv_error"][0]
    assert await flows(doors) == []

  async def test_refuses_a_membership_the_seat_gate_has_frozen(self, doors: Doors, monkeypatch: pytest.MonkeyPatch) -> None:
    other = await self.named(doors, "member")
    asked: list[tuple[str, str]] = []

    async def frozen(_session: Any, company_id: str, role: str) -> bool:
      asked.append((company_id, role))
      return False

    monkeypatch.setattr(connect_routes, "is_membership_active", frozen)
    assert (await doors.call("GET", "/authorize", query={"company_id": other}))[0] == 403
    assert asked == [(other, "member")]
    assert await flows(doors) == []

  async def test_answers_400_for_a_company_id_that_is_not_a_uuid(self, doors: Doors) -> None:
    async with failing_statement(doors.session, "FROM company_members"):
      assert (await doors.call("GET", "/authorize", query={"company_id": "x'or'1"}))[0] == 400
    assert await flows(doors) == []

  async def test_answers_500_when_the_membership_cannot_be_read(self, doors: Doors) -> None:
    other = await self.named(doors, "owner")
    async with failing_statement(doors.session, "SELECT role FROM company_members"):
      assert await doors.call("GET", "/authorize", query={"company_id": other}) == (500, {"error": "Behörighetskontroll misslyckades."})
    assert await flows(doors) == []


async def status_of(doors: Doors) -> dict[str, Any]:
  status, body = await doors.call("GET", "/status")
  assert status == 200
  return dict(body)


class TestStatusCanRefresh:
  async def test_not_connected_without_a_token_row(self, doors: Doors) -> None:
    await doors.call("POST", "/disconnect")
    assert await status_of(doors) == {"connected": False, "ombud": False, "environment": "test", "disabled": False}

  @pytest.mark.parametrize(
    ("expires_in_min", "refreshes", "expired", "can_refresh"),
    [
      pytest.param(-180, 0, True, False, id="expired hours ago with its dead refresh token still stored"),
      pytest.param(-3, 2, True, True, id="three minutes past expiry"),
      pytest.param(30, 10, False, False, id="live at the refresh cap"),
    ],
  )
  async def test_follows_the_65_minute_life(self, doors: Doors, expires_in_min: int, refreshes: int, expired: bool, can_refresh: bool) -> None:
    await doors.world.token(doors.company_id, expires_in_ms=expires_in_min * 60_000, refresh_count=refreshes)
    body = await status_of(doors)
    assert (body["connected"], body["expired"], body["canRefresh"], body["needsReconsent"]) == (True, expired, can_refresh, False)
    assert datetime.fromisoformat(body["expiresAt"]).tzinfo == UTC

  async def test_reports_a_connection_the_crons_flagged(self, doors: Doors) -> None:
    await doors.world.token(doors.company_id, status="needs_reconsent")
    assert (await status_of(doors))["needsReconsent"] is True


class TestStatusOmbud:
  async def test_a_dead_session_without_a_grant_is_not_ombud(self, doors: Doors) -> None:
    await doors.world.token(doors.company_id, expires_in_ms=-3 * 3_600_000)
    body = await status_of(doors)
    assert (body["connected"], body["ombud"], body["canRefresh"]) == (True, False, False)

  async def test_reads_on_the_grant_say_ombud_beside_the_dead_session(self, doors: Doors) -> None:
    doors.world.system_auth("on")
    await doors.world.connection(doors.company_id, REDOVISARE)
    await doors.world.token(doors.company_id, expires_in_ms=-3 * 3_600_000)
    body = await status_of(doors)
    assert (body["connected"], body["ombud"], body["expired"]) == (True, True, True)

  async def test_reports_ombud_for_a_company_with_no_bankid_connection(self, doors: Doors) -> None:
    doors.world.system_auth("on")
    await doors.world.connection(doors.company_id, REDOVISARE)
    await doors.call("POST", "/disconnect")
    body = await status_of(doors)
    assert (body["connected"], body["ombud"]) == (False, True)

  async def test_a_failed_lookup_reads_as_no_ombud(self, doors: Doors, monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(*_: Any) -> bool:
      raise RuntimeError("db down")

    monkeypatch.setattr(connect_routes, "has_ombud_read_access", down)
    assert (await status_of(doors))["ombud"] is False


class TestStatusSkattekontoUnavailable:
  async def test_reports_skatteverkets_last_answer(self, doors: Doors) -> None:
    state = {"reason": "no_account", "since": "2026-08-30T10:00:00.000Z", "checkedAt": "2026-09-01T11:00:00.000Z"}
    await doors.world.put_extension_value(doors.company_id, SKATTEKONTO_UNAVAILABLE_KEY, state)
    assert (await status_of(doors))["skattekontoUnavailable"] == state

  async def test_null_when_the_last_sync_went_through(self, doors: Doors) -> None:
    assert (await status_of(doors))["skattekontoUnavailable"] is None


class TestDisconnect:
  async def test_deletes_the_callers_own_token_only(self, doors: Doors) -> None:
    colleague = await insert_user(doors.session)
    await doors.world.token(doors.company_id, user_id=colleague)
    assert await doors.call("POST", "/disconnect") == (200, {"success": True})
    row = await doors.world.token_row(doors.company_id)
    assert row is not None
    assert row["user_id"] == colleague
