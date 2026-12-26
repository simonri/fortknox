"""Port of the 17 cases of src/app/api/settings/collections/__tests__/routes.test.ts that drive the collections library through the
routes: the real connection service and the fake adapter over the migrated database. The 401 case and the gate order of the member's 403
are tests/tenancy/test_collections_settings_routes.py."""

from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
import pytest_asyncio
from api.companies import capabilities
from api.invoices import collections_connection_service
from api.invoices.collections_adapters.fake import FakeCollectionsAdapter, FakeCollectionsStore
from api.models.user import User
from api.onboarding import service as onboarding_service
from api.settings import settings
from api.tests.invoicing.conftest import set_role
from api.tests.invoicing.test_collections_connection_service import World, new_world
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ACTIONS = ("consent", "onboarding", "terms", "signature", "refresh", "cancel", "disconnect")
CONSENT_BODY = {"termsVersion": "fake-2026-10", "dpaVersion": None, "acceptTerms": True, "acceptDataSharing": True}
SIGN_BODY = {"sendToSigner": False, "signerEmail": None, "language": "sv"}
TERMS_BODY = {"termsVersion": "v", "accept": True}

type Flag = Callable[[str, str | None], None]


@pytest.fixture
def flag(monkeypatch: pytest.MonkeyPatch) -> Flag:
  """Sets COLLECTIONS_<name>; every one is unset to begin with."""

  def put(name: str, value: str | None) -> None:
    monkeypatch.setattr(settings, f"COLLECTIONS_{name}", value)

  for name in ("ENABLED", "PILOT_COMPANIES", "LADDER_ENABLED", "DELIVERY_ENABLED", "FAKE_ADAPTER"):
    put(name, None)
  return put


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
  """Whether the company has the paid capability, and whether it is a sandbox."""
  said = {"capability": True, "sandbox": False}

  async def has_capability(*_: Any, **__: Any) -> bool:
    return said["capability"]

  async def is_sandbox_company(*_: Any, **__: Any) -> bool:
    return said["sandbox"]

  monkeypatch.setattr(capabilities, "has_capability", has_capability)
  monkeypatch.setattr(onboarding_service, "is_sandbox_company", is_sandbox_company)
  return said


class Routes:
  def __init__(self, client: httpx.AsyncClient, world: World, flag: Flag) -> None:
    self.client, self.world, self.flag = client, world, flag

  def switch_on(self) -> None:
    self.flag("ENABLED", "1")
    self.flag("PILOT_COMPANIES", str(self.world.company))
    self.flag("FAKE_ADAPTER", "1")

  async def get(self) -> httpx.Response:
    return await self.client.get("/settings/collections")

  async def patch(self, **body: Any) -> httpx.Response:
    return await self.client.patch("/settings/collections", json=body)

  async def post(self, action: str, body: Any = None) -> httpx.Response:
    return await self.client.post(f"/settings/collections/{action}", json=body)

  def onboarding_body(self) -> dict[str, Any]:
    return self.world.body(rules={"minimumAmount": 100, "reminderFeeTermsSince": None})

  async def activate(self) -> None:
    self.switch_on()
    for action, body in (("consent", CONSENT_BODY), ("onboarding", self.onboarding_body()), ("signature", SIGN_BODY)):
      assert (await self.post(action, body)).status_code == 200, action

  async def become_member(self) -> None:
    await set_role(self.world.session, self.world.company, self.world.user, "member")

  async def row(self) -> dict[str, Any]:
    self.world.session.expire_all()
    [row] = await self.world.connections()
    return row


@pytest_asyncio.fixture
async def routes(session: AsyncSession, user: User, client: httpx.AsyncClient, flag: Flag, answers: dict[str, bool], monkeypatch: pytest.MonkeyPatch) -> Routes:
  adapter = FakeCollectionsAdapter(store=FakeCollectionsStore())
  monkeypatch.setattr(collections_connection_service, "collections_adapter_for", lambda _route: adapter)
  return Routes(client, await new_world(session, user), flag)


async def answer(call: Awaitable[httpx.Response], status: int = 200) -> Any:
  response = await call
  assert response.status_code == status, response.text
  return response.json()


async def refused(call: Awaitable[httpx.Response], status: int, code: str) -> None:
  assert (await answer(call, status))["error"]["code"] == code


def some(values: dict[str, Any], *keys: str) -> tuple[Any, ...]:
  return tuple(values[key] for key in keys)


class TestRoles:
  async def test_lets_a_member_read_the_status_but_change_nothing_403(self, routes: Routes) -> None:
    routes.switch_on()
    await routes.become_member()
    assert some((await answer(routes.get()))["data"], "canManage", "activation") == (False, None)
    for action in ACTIONS:
      assert (await routes.post(action, {})).status_code == 403, action
    assert (await routes.patch(minimumAmount=1)).status_code == 403


class TestGet:
  async def test_shows_nothing_on_a_dark_installation_and_reads_no_provider(self, routes: Routes) -> None:
    data = (await answer(routes.get()))["data"]
    assert data["availability"]["start"] == "hidden"
    assert some(data, "connection", "provider", "activation") == (None, None, None)

  async def test_gives_an_admin_the_providers_terms_and_the_form_prefilled_from_the_company(self, routes: Routes) -> None:
    routes.switch_on()
    data = (await answer(routes.get()))["data"]
    assert data["availability"]["start"] == "activate"
    assert some(data["provider"]["profile"], "displayName", "termsVersion") == ("Acme Inkasso", "fake-2026-10")
    assert some(data["activation"]["company"], "orgNumber", "soleTrader") == ("5560125790", False)
    assert [option["number"] for option in data["activation"]["payoutOptions"]] == ["1234567", "8327-9123456789"]
    assert data["activation"]["defaultPayoutCashAccountId"] == routes.world.cash_account

  async def test_never_returns_the_providers_handle(self, routes: Routes) -> None:
    await routes.activate()
    handle = (await routes.row())["connection_handle"]
    assert handle
    body = (await routes.get()).text
    assert '"state":"active"' in body
    assert "connection_handle" not in body
    assert handle not in body


class TestStartGates:
  async def test_answers_503_collections_disabled_with_the_kill_switch_off(self, routes: Routes) -> None:
    bodies = {"consent": CONSENT_BODY, "onboarding": routes.onboarding_body(), "terms": TERMS_BODY, "signature": SIGN_BODY}
    for action, body in bodies.items():
      await refused(routes.post(action, body), 503, "COLLECTIONS_DISABLED")

  async def test_answers_the_paywall_403_without_the_paid_capability(self, routes: Routes, answers: dict[str, bool]) -> None:
    routes.switch_on()
    answers["capability"] = False
    body = await answer(routes.post("consent", CONSENT_BODY), 403)
    # The paywall's own envelope, so the page shows its UpgradeNote.
    assert some(body, "capability_blocked", "capability") == (True, "collections")

  async def test_lets_a_sandbox_company_activate_on_the_fake_never_without_the_kill_switch(self, routes: Routes, answers: dict[str, bool]) -> None:
    """Without the paid capability or the pilot list."""
    answers.update(sandbox=True, capability=False)
    assert (await routes.post("consent", CONSENT_BODY)).status_code == 503
    routes.flag("ENABLED", "1")
    await answer(routes.post("consent", CONSENT_BODY))
    assert some(await routes.row(), "route", "state") == ("fake", "connecting")
    availability = (await answer(routes.get()))["data"]["availability"]
    assert some(availability, "start", "capability", "sandbox") == ("activate", False, True)


class TestActivation:
  async def test_consents_applies_signs_and_reaches_active(self, routes: Routes) -> None:
    routes.switch_on()
    keys = ("state", "subStatus", "onboarded")
    consent = await answer(routes.post("consent", CONSENT_BODY))
    assert some(consent["data"]["connection"], *keys) == ("connecting", "not_started", False)
    applied = await answer(routes.post("onboarding", routes.onboarding_body()))
    assert some(applied["data"]["connection"], *keys) == ("connecting", "awaiting_signature", True)
    signed = await answer(routes.post("signature", {"sendToSigner": True, "signerEmail": "vd@test.se"}))
    assert signed["data"]["signUrl"] is None
    assert signed["data"]["connection"]["state"] == "active"
    assert (await answer(routes.post("refresh")))["data"]["connection"]["state"] == "active"

  async def test_answers_400_on_a_malformed_body_and_on_field_errors(self, routes: Routes) -> None:
    routes.switch_on()
    await answer(routes.post("consent", {"termsVersion": "fake-2026-10", "acceptTerms": False}), 400)
    await answer(routes.post("consent", CONSENT_BODY))
    await answer(routes.post("onboarding", {"company": {}}), 400)
    form = routes.onboarding_body()
    body = await answer(routes.post("onboarding", {**form, "company": {**form["company"], "postalCode": "12"}}), 400)
    assert body["type"] == "validation_error"
    assert body["errors"] == [{"field": "company.postalCode", "message": "invalid_postal_code", "code": "custom"}]
    await answer(routes.post("signature", {"sendToSigner": True, "signerEmail": None}), 400)
    await answer(routes.patch(), 400)

  async def test_answers_404_without_a_connection(self, routes: Routes) -> None:
    routes.switch_on()
    bodies = {"onboarding": routes.onboarding_body(), "terms": TERMS_BODY, "signature": SIGN_BODY, "refresh": None, "cancel": None, "disconnect": None}
    for action, body in bodies.items():
      await refused(routes.post(action, body), 404, "COLLECTIONS_CONNECTION_NOT_FOUND")
    await answer(routes.patch(minimumAmount=50), 404)

  async def test_answers_409_for_a_second_consent_and_for_a_step_out_of_order(self, routes: Routes) -> None:
    routes.switch_on()
    await answer(routes.post("consent", CONSENT_BODY))
    await answer(routes.post("consent", CONSENT_BODY), 409)
    await refused(routes.post("terms", {"termsVersion": "fake-2026-10", "accept": True}), 409, "COLLECTIONS_CONNECTION_STEP")


class TestObligationRoutesWithTheStartGatesClosed:
  async def test_refreshes_changes_rules_and_disconnects_after_the_kill_switch_went_off(self, routes: Routes) -> None:
    await routes.activate()
    routes.flag("ENABLED", None)
    await answer(routes.post("refresh"))
    await answer(routes.patch(minimumAmount=400, defaultStartStep="collection"))
    await answer(routes.post("disconnect"))
    assert some(await routes.row(), "state", "minimum_amount", "ended_by") == ("disconnected", 400, str(routes.world.user))

  async def test_cancels_an_activation_with_the_kill_switch_off(self, routes: Routes) -> None:
    routes.switch_on()
    await answer(routes.post("consent", CONSENT_BODY))
    routes.flag("ENABLED", None)
    assert (await answer(routes.post("cancel")))["data"]["connection"]["state"] == "disconnected"

  async def test_refuses_to_disconnect_with_open_work_409(self, routes: Routes) -> None:
    await routes.activate()
    await routes.world.insert_case()
    await refused(routes.post("disconnect"), 409, "COLLECTIONS_DISCONNECT_BLOCKED")
    assert (await routes.row())["state"] == "active"


class TestPatch:
  async def test_turns_delivery_on_only_behind_its_flag(self, routes: Routes) -> None:
    await routes.activate()
    await answer(routes.patch(distributionEnabled=True), 503)
    routes.flag("DELIVERY_ENABLED", "1")
    await answer(routes.patch(distributionEnabled=True))
    assert (await routes.row())["distribution_enabled"] is True
    # Turning it off again stops work: never gated.
    routes.flag("DELIVERY_ENABLED", None)
    await answer(routes.patch(distributionEnabled=False))

  async def test_changes_the_booking_accounts_and_the_automatic_booking_for_an_admin_behind_no_start_gate(self, routes: Routes) -> None:
    await routes.activate()
    routes.flag("ENABLED", None)
    wanted = {"clearingAccount": "1680", "payoutAccount": "1940", "autoBookCollectedPayments": True, "autoBookSettlements": True}
    changed = (await answer(routes.patch(**wanted)))["data"]["connection"]["settings"]
    assert {key: changed[key] for key in wanted} == wanted
    assert some(await routes.row(), "clearing_account", "payout_account", "user_id") == ("1680", "1940", str(routes.world.user))

  async def test_answers_field_errors_for_booking_accounts_that_do_not_fit_and_403_for_a_member_who_is_not_an_admin(self, routes: Routes) -> None:
    await routes.activate()
    body = await answer(routes.patch(clearingAccount="1930", payoutAccount="1689"), 400)
    assert {(e["field"], e["message"]) for e in body["errors"]} == {
      ("clearingAccount", "invalid_clearing_account"),
      ("payoutAccount", "invalid_payout_account"),
    }
    await routes.become_member()
    # A new connection books nothing on its own; a member who is not an admin cannot turn it on.
    await answer(routes.patch(autoBookSettlements=True), 403)
    assert some(await routes.row(), "clearing_account", "auto_book_settlements") == ("1689", False)

  async def test_chooses_the_daily_batch_and_its_days_only_behind_the_ladder_flag_turning_it_off_is_never_gated(self, routes: Routes) -> None:
    await routes.activate()
    await answer(routes.patch(ladderMode="staged"), 503)
    await answer(routes.patch(ladderDaysAfterDue=20), 503)
    routes.flag("LADDER_ENABLED", "1")
    await answer(routes.patch(ladderMode="staged", ladderDaysAfterDue=20))
    assert some(await routes.row(), "ladder_mode", "ladder_days_after_due") == ("staged", 20)
    await answer(routes.patch(ladderDaysAfterDue=0), 400)
    routes.flag("LADDER_ENABLED", None)
    await answer(routes.patch(ladderMode="off"))
    assert some(await routes.row(), "ladder_mode", "ladder_enabled_by") == ("off", None)
