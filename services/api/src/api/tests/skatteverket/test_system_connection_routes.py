"""Ports of src/extensions/general/skatteverket/__tests__/system-connection-route.test.ts and deeplink-route.test.ts, and
ombud-announcement.test.ts. The TS mocked the register client, the probe and the connection store: here Skatteverket's
Ombudshantering is faked at the transport, and the claims, the opt-in row and the checks are the real ones."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from api.common.dates import today_iso_stockholm
from api.common.route_context import request_user
from api.companies.capabilities import CAPABILITY, capability_blocked_response
from api.integrations.registry import extension_registry
from api.skatteverket import connection_store, jobs, route_support, system_connection_routes
from api.skatteverket.extension import skatteverket_extension
from api.tests.banking.ingest_world import failing_statement
from api.tests.skatteverket.doors import ORG, REDOVISARE, Doors, no_answers
from api.tests.skatteverket.world import World, answer
from fastapi import FastAPI
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

REGISTER = "/ombud/autentisieratOmbud"
DEEP_LINK = "/djuplank/utseombud"
LINK = "https://sso.skatteverket.se/ombud?x=1"
ROLES = {"lasombud": "skol", "moms_ombud": "momsdeklaration_ombud"}
DEEPLINK_PATH = "/system-connection/deeplink"
VERIFY_PATH = "/system-connection/verify"


def today() -> str:
  return today_iso_stockholm()


def grants(*keys: str, signed: str | None = None) -> httpx.Response:
  return answer([{"huvudman": REDOVISARE, "roll": ROLES[key], "giltigFrom": signed or "2099-01-01"} for key in keys])


@pytest.fixture
def ombud(doors: Doors) -> Doors:
  """System auth on, the register with nothing on file for the company, and the deep link handed out."""
  doors.world.system_auth("on")
  doors.skv.on(REGISTER, answer([]))
  doors.skv.on(DEEP_LINK, answer({"djuplank": LINK}))
  return doors


def register(ombud: Doors, listed: httpx.Response) -> None:
  ombud.skv.on(REGISTER, listed)
  # Under the register's own path, and the latest match answers.
  ombud.skv.on(DEEP_LINK, answer({"djuplank": LINK}))


def asked(ombud: Doors) -> int:
  return len([call for call in ombud.skv.to(REGISTER) if call.method == "GET"])


def links(ombud: Doors) -> int:
  return len(ombud.skv.to(DEEP_LINK))


async def row(ombud: Doors) -> dict[str, Any] | None:
  result = await ombud.session.execute(text("SELECT * FROM skatteverket_company_connections WHERE company_id = :c"), {"c": ombud.company_id})
  found = result.mappings().first()
  return dict(found) if found else None


async def stored(ombud: Doors, *, checked_ago: float, minted_ago: float | None = None, org: str = REDOVISARE, status: str = "verified") -> None:
  now = datetime.now(UTC)
  state = "granted" if status == "verified" else "denied"
  await ombud.world.connection(ombud.company_id, org, lasombud=state, moms=state, status=status)
  await ombud.session.execute(
    text("UPDATE skatteverket_company_connections SET lasombud_checked_at = :checked, last_probe_at = :probed WHERE company_id = :c"),
    {
      "checked": now - timedelta(seconds=checked_ago),
      "probed": now - timedelta(seconds=checked_ago if minted_ago is None else minted_ago),
      "c": ombud.company_id,
    },
  )


async def rival(ombud: Doors) -> str:
  """Another live company claiming the same number."""
  company_id = await ombud.world.company(ORG, name="Annat AB")
  await ombud.world.connection(company_id, REDOVISARE, status="pending", lasombud="denied", moms="denied")
  return company_id


def lapse(monkeypatch: pytest.MonkeyPatch) -> None:
  async def lapsed(*_: Any) -> Any:
    return capability_blocked_response(CAPABILITY.skatteverket)

  monkeypatch.setattr(route_support, "require_capability", lapsed)


class TestStatus:
  async def test_without_the_feature_it_hears_not_available_not_a_refusal(self, ombud: Doors, monkeypatch: pytest.MonkeyPatch) -> None:
    lapse(monkeypatch)
    assert await ombud.call("GET", "/system-connection") == (200, {"available": False, "mode": "on"})

  async def test_reports_unavailable_while_system_auth_is_off(self, doors: Doors) -> None:
    doors.world.system_auth("off")
    assert await doors.call("GET", "/system-connection") == (200, {"available": False, "mode": "off"})

  async def test_links_to_the_guide_for_a_company_not_a_private_person(self, ombud: Doors) -> None:
    status, body = await ombud.call("GET", "/system-connection")
    assert (status, body["available"]) == (200, True)
    url = urlsplit(body["grant_url"])
    assert (url.scheme, url.hostname) == ("https", "www.skatteverket.se")
    assert url.path.startswith("/foretag/")
    assert "/utseombudforettforetag." in url.path
    assert [b["key"] for b in body["behorigheter"]] == ["lasombud", "moms_ombud"]


NOT_LISTED_YET = {"status": "denied", "detail": "OMBUD_GRANT_MISSING (ombudsregister otillgängligt: OBR_HTTP_ERROR: 404)"}


class TestAppointment:
  async def connection(self, ombud: Doors, *, status: str, lasombud: str, detail: dict[str, Any]) -> Any:
    await ombud.world.connection(ombud.company_id, REDOVISARE, lasombud=lasombud, moms="denied", status=status)
    await ombud.session.execute(
      text("UPDATE skatteverket_company_connections SET last_probe_detail = CAST(:d AS jsonb) WHERE company_id = :c"),
      {"d": json.dumps(detail), "c": ombud.company_id},
    )
    return (await ombud.call("GET", "/system-connection"))[1]

  async def test_no_row_is_not_appointed_yet(self, ombud: Doors) -> None:
    _, body = await ombud.call("GET", "/system-connection")
    assert body["connection"] is None
    assert body["appointment"] == {"state": "none", "predatesOptIn": False}

  async def test_signed_but_not_registered_yet_is_waiting(self, ombud: Doors) -> None:
    body = await self.connection(ombud, status="pending", lasombud="denied", detail={"lasombud": NOT_LISTED_YET, "moms_ombud": NOT_LISTED_YET})
    assert body["appointment"] == {"state": "waiting", "predatesOptIn": False}
    # The raw row is still there for anyone who reads it.
    assert body["connection"]["lasombud_status"] == "denied"

  async def test_one_granted_the_other_never_is_appointed(self, ombud: Doors) -> None:
    detail = {"lasombud": {"status": "granted", "detail": "ombudsregister: lasombud aktiv 2026-11-07"}, "moms_ombud": NOT_LISTED_YET}
    body = await self.connection(ombud, status="partial", lasombud="granted", detail=detail)
    assert body["appointment"] == {
      "state": "appointed",
      "roles": {"lasombud": "granted", "moms_ombud": "not_included"},
      "predatesOptIn": False,
    }

  async def test_a_withdrawn_grant_is_withdrawn(self, ombud: Doors) -> None:
    withdrawn = {"status": "denied", "detail": "ombudsregister 2026-11-09: huvudman saknas", "reason": "withdrawn"}
    body = await self.connection(ombud, status="pending", lasombud="denied", detail={"lasombud": withdrawn, "moms_ombud": withdrawn})
    assert body["appointment"] == {
      "state": "withdrawn",
      "roles": {"lasombud": "withdrawn", "moms_ombud": "withdrawn"},
      "predatesOptIn": False,
    }


class TestThroughTheDispatcher:
  @pytest.fixture(autouse=True)
  def registered(self, ombud: Doors, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(extension_registry, "get", lambda ext_id: skatteverket_extension if ext_id == "skatteverket" else None)

  @pytest.mark.parametrize(("method", "path"), [("GET", "/system-connection"), ("POST", DEEPLINK_PATH)])
  async def test_401_without_a_session_and_nothing_is_asked(self, app: FastAPI, ombud: Doors, method: str, path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # The suite signs every request in; the case is about a request that is not.
    monkeypatch.setitem(app.dependency_overrides, request_user, lambda: None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anonymous:
      response = await anonymous.request(method, f"/extensions/ext/skatteverket{path}")
    assert response.status_code == 401
    assert ombud.skv.calls == []


class TestDeepLink:
  async def test_refuses_when_the_capability_gate_blocks(self, ombud: Doors, monkeypatch: pytest.MonkeyPatch) -> None:
    lapse(monkeypatch)
    assert (await ombud.call("POST", DEEPLINK_PATH))[0] == 403
    assert ombud.skv.calls == []

  async def test_refuses_a_viewer(self, ombud: Doors) -> None:
    await ombud.set_role("viewer")
    assert (await ombud.call("POST", DEEPLINK_PATH))[0] == 403
    assert ombud.skv.calls == []

  async def test_503_while_system_auth_is_off(self, doors: Doors) -> None:
    doors.world.system_auth("off")
    assert (await doors.call("POST", DEEPLINK_PATH))[0] == 503

  async def test_400_when_the_company_has_no_org_number(self, ombud: Doors) -> None:
    await ombud.session.execute(text("UPDATE company_settings SET org_number = NULL WHERE company_id = :c"), {"c": ombud.company_id})
    assert (await ombud.call("POST", DEEPLINK_PATH))[0] == 400
    assert ombud.skv.calls == []

  async def test_422_with_the_way_out_when_the_number_does_not_fit_the_form(self, world: World, ombud: Doors) -> None:
    ombud.company_id = await world.company("198003740118")
    status, body = await ombud.call("POST", DEEPLINK_PATH)
    assert (status, body["code"]) == (422, "FILING_IDENTITY_REFUSED")
    assert "kontakta supporten" in body["error"]
    assert ombud.skv.calls == []
    assert await row(ombud) is None

  async def test_mints_the_link_for_the_companys_own_number_and_records_the_opt_in(self, ombud: Doors) -> None:
    status, body = await ombud.call("POST", DEEPLINK_PATH)
    assert status == 200
    assert (body["data"]["djuplank"], body["data"]["roller"]) == (LINK, ROLES)
    assert body["data"]["expires_on"] > today()
    [call] = ombud.skv.to(DEEP_LINK)
    assert f"/huvudman/{REDOVISARE}/" in call.path
    assert json.loads(call.body or "") == {"ombudsroller": list(ROLES.values())}
    opt_in = await row(ombud)
    assert opt_in is not None
    assert (opt_in["org_number"], opt_in["status"], str(opt_in["created_by"])) == (REDOVISARE, "pending", ombud.user_id)
    # One audit row, the transport's, against the caller.
    audited = [r for r in await ombud.world.audit(ombud.company_id) if r["endpoint"] == "system-connection/deeplink"]
    assert [str(r["user_id"]) for r in audited] == [ombud.user_id]

  async def test_a_new_link_awaits_a_withdrawn_grant_again(self, ombud: Doors) -> None:
    await stored(ombud, checked_ago=3600)
    assert (await ombud.call("POST", VERIFY_PATH))[0] == 200
    assert (await ombud.call("GET", "/system-connection"))[1]["appointment"]["state"] == "withdrawn"
    assert (await ombud.call("POST", DEEPLINK_PATH))[0] == 200
    assert (await ombud.call("GET", "/system-connection"))[1]["appointment"]["state"] == "waiting"

  async def test_409_contested_when_another_company_claims_the_number(self, ombud: Doors) -> None:
    await rival(ombud)
    status, body = await ombud.call("POST", DEEPLINK_PATH)
    assert (status, body["error"]["code"]) == (409, "ORG_NUMBER_CONTESTED")
    assert "Anslut det här företaget till Skatteverket med BankID" in body["error"]["message"]
    assert "ontakta support" not in body["error"]["message"]
    assert "Connect this company to Skatteverket with BankID" in body["error"]["message_en"]
    # The register is never asked on a number the company has not proven.
    assert ombud.skv.calls == []
    assert await row(ombud) is None

  async def test_409_proven_twice_when_another_claimant_is_proven_too(self, ombud: Doors) -> None:
    other = await rival(ombud)
    for company_id in (ombud.company_id, other):
      await ombud.world.token(company_id)
      await ombud.world.own_read(company_id, REDOVISARE)
    status, body = await ombud.call("POST", DEEPLINK_PATH)
    assert (status, body["error"]["code"]) == (409, "ORG_NUMBER_PROVEN_TWICE")
    assert "Arkivera de andra företagen" in body["error"]["message"]
    assert ombud.skv.calls == []
    assert await row(ombud) is None

  async def test_a_failed_proof_read_hands_out_no_link(self, ombud: Doors, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failed(*_: Any) -> Any:
      raise RuntimeError("ownership proof read failed: timeout")

    monkeypatch.setattr(connection_store, "get_ombud_claim_standing", failed)
    assert (await ombud.call("POST", DEEPLINK_PATH))[0] >= 500
    assert ombud.skv.calls == []
    assert await row(ombud) is None

  async def test_500_when_the_opt_in_cannot_be_stored(self, ombud: Doors) -> None:
    async with failing_statement(ombud.session, "INSERT INTO skatteverket_company_connections"):
      assert await ombud.call("POST", DEEPLINK_PATH) == (500, {"error": "Anslutningen kunde inte sparas. Försök igen."})
    assert links(ombud) == 1

  @pytest.mark.parametrize("status", [400, 500])
  async def test_502_with_the_code_when_the_register_refuses(self, ombud: Doors, status: int) -> None:
    ombud.skv.on(DEEP_LINK, answer({"message": "nej"}, status))
    answered, body = await ombud.call("POST", DEEPLINK_PATH)
    assert (answered, body["code"]) == (502, "OBR_HTTP_ERROR")

  async def test_ombudshantering_down_says_so_and_hides_the_upstream_text(self, ombud: Doors) -> None:
    ombud.skv.on(DEEP_LINK, answer({"message": "Service Unavailable"}, 503))
    before = await row(ombud)
    status, body = await ombud.call("POST", DEEPLINK_PATH)
    assert (status, body["error"]["code"]) == (503, "SKATTEVERKET_OMBUD_UNAVAILABLE")
    assert body["error"]["message"] == "Skatteverkets ombudstjänst är inte tillgänglig just nu. Försök igen om en stund."
    assert body["error"]["message_en"] == "Skatteverket's ombud service is unavailable right now. Try again in a while."
    assert "Service Unavailable" not in str(body)
    assert before is None

  @pytest.mark.parametrize("failure", [answer({}, 502), answer({}, 504), *no_answers()])
  async def test_every_way_of_being_down_reads_the_same(self, ombud: Doors, failure: Any) -> None:
    ombud.skv.on(DEEP_LINK, failure)
    status, body = await ombud.call("POST", DEEPLINK_PATH)
    assert (status, body["error"]["code"]) == (503, "SKATTEVERKET_OMBUD_UNAVAILABLE")


class TestTheRegisterIsAskedFirst:
  async def test_already_appointed_with_both_roles_is_klart_without_a_link(self, ombud: Doors) -> None:
    register(ombud, grants(*ROLES, signed=today()))
    status, body = await ombud.call("POST", DEEPLINK_PATH)
    assert (status, body["data"]["already_appointed"], body["data"]["connection"]["status"]) == (200, True, "verified")
    assert ombud.skv.to(REGISTER)[0].query == {"huvudman": REDOVISARE}
    assert links(ombud) == 0

  async def test_nothing_granted_hands_out_the_link(self, ombud: Doors) -> None:
    _, body = await ombud.call("POST", DEEPLINK_PATH)
    assert body["data"]["djuplank"] == LINK
    assert "already_appointed" not in body["data"]
    assert (asked(ombud), links(ombud)) == (1, 1)

  async def test_one_role_granted_hands_out_the_link_for_both(self, ombud: Doors) -> None:
    register(ombud, grants("lasombud", signed=today()))
    _, body = await ombud.call("POST", DEEPLINK_PATH)
    assert (body["data"]["djuplank"], body["data"]["roller"]) == (LINK, ROLES)

  async def test_probed_within_the_minute_the_stored_answer_decides(self, ombud: Doors) -> None:
    await stored(ombud, checked_ago=20)
    _, body = await ombud.call("POST", DEEPLINK_PATH)
    assert body["data"]["already_appointed"] is True
    assert ombud.skv.calls == []

  async def test_a_stored_answer_for_another_number_is_never_reused(self, ombud: Doors) -> None:
    await stored(ombud, checked_ago=20, org="165599999999")
    _, body = await ombud.call("POST", DEEPLINK_PATH)
    assert body["data"]["djuplank"] == LINK
    assert asked(ombud) == 1

  async def test_a_grant_signed_before_the_opt_in_is_not_accepted(self, ombud: Doors) -> None:
    register(ombud, grants(*ROLES, signed="2020-01-01"))
    status, body = await ombud.call("POST", DEEPLINK_PATH)
    assert (status, body["data"]["djuplank"]) == (200, LINK)
    assert "already_appointed" not in body["data"]
    assert (await ombud.call("GET", "/system-connection"))[1]["appointment"] == {"state": "none", "predatesOptIn": True}
    assert links(ombud) == 1

  async def test_a_check_that_fails_hands_out_the_link(self, ombud: Doors, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failed(*_: Any) -> Any:
      raise RuntimeError("skatteverket_company_connections read failed: timeout")

    monkeypatch.setattr(system_connection_routes.grant_probe, "probe_company_grants", failed)
    status, body = await ombud.call("POST", DEEPLINK_PATH)
    assert (status, body["data"]["djuplank"]) == (200, LINK)


class TestVerify:
  async def test_409_contested_never_asks_the_register(self, ombud: Doors) -> None:
    await rival(ombud)
    status, body = await ombud.call("POST", VERIFY_PATH)
    assert (status, body["error"]["code"]) == (409, "ORG_NUMBER_CONTESTED")
    assert ombud.skv.calls == []

  async def test_409_when_two_claimants_are_proven(self, ombud: Doors) -> None:
    other = await rival(ombud)
    for company_id in (ombud.company_id, other):
      await ombud.world.token(company_id)
      await ombud.world.own_read(company_id, REDOVISARE)
    status, body = await ombud.call("POST", VERIFY_PATH)
    assert (status, body["error"]["code"]) == (409, "ORG_NUMBER_PROVEN_TWICE")
    assert ombud.skv.calls == []

  async def test_a_clear_claim_is_probed(self, ombud: Doors) -> None:
    register(ombud, grants("lasombud", signed=today()))
    status, body = await ombud.call("POST", VERIFY_PATH)
    assert status == 200
    assert (body["data"]["lasombud"]["status"], body["data"]["moms_ombud"]["status"]) == ("granted", "denied")
    assert body["data"]["connection"]["status"] == "partial"
    assert ombud.skv.to(REGISTER)[0].query == {"huvudman": REDOVISARE}


class TestOneCheckAMinute:
  async def test_429_names_the_wait_left_of_the_minute(self, ombud: Doors) -> None:
    await stored(ombud, checked_ago=20)
    response = await ombud.response("POST", VERIFY_PATH)
    body = json.loads(bytes(response.body))
    assert response.status_code == 429
    assert body["retry_after_seconds"] in (39, 40)
    assert response.headers["Retry-After"] == str(body["retry_after_seconds"])
    assert body["connection"]["status"] == "verified"
    assert ombud.skv.calls == []

  async def test_a_check_older_than_the_minute_does_not_hold_the_next(self, ombud: Doors) -> None:
    await stored(ombud, checked_ago=61)
    assert (await ombud.call("POST", VERIFY_PATH))[0] == 200

  async def test_back_from_signing_within_the_minute_the_check_runs(self, ombud: Doors) -> None:
    await stored(ombud, checked_ago=20, minted_ago=19.9)
    assert (await ombud.call("POST", VERIFY_PATH))[0] == 200
    assert asked(ombud) == 1


class TestRevoke:
  async def test_marks_the_row_revoked_and_the_card_shows_none(self, ombud: Doors) -> None:
    await ombud.world.connection(ombud.company_id, REDOVISARE)
    assert await ombud.call("DELETE", "/system-connection") == (200, {"success": True})
    _, body = await ombud.call("GET", "/system-connection")
    assert (body["connection"]["status"], body["appointment"]["state"]) == ("revoked", "none")


class TestServices:
  async def test_core_reads_the_ombud_state_through_the_registry(self, ombud: Doors) -> None:
    services = skatteverket_extension.services or {}
    assert await services["isOmbudEnabled"]() is True
    assert await services["hasOmbudReadAccess"](ombud.session, ombud.company_id) is False
    assert (await services["getOmbudAppointment"](ombud.session, ombud.company_id))["state"] == "none"
    await ombud.world.connection(ombud.company_id, REDOVISARE)
    assert await services["hasOmbudReadAccess"](ombud.session, ombud.company_id) is True
    assert (await services["getOmbudAppointment"](ombud.session, ombud.company_id))["state"] == "appointed"


class TestNoAnnouncementMail:
  """The operator announces features himself: nothing may mail customers about the ombud again."""

  async def test_has_no_sender_module(self) -> None:
    package = Path(jobs.__file__).parent
    assert [path.name for path in package.rglob("*announce*")] == []

  async def test_is_not_scheduled(self) -> None:
    assert "announce" not in Path(jobs.__file__).read_text()
