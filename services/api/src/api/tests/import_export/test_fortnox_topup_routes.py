"""Port of src/extensions/general/arcim-migration/lib/__tests__/fortnox-topup-routes.test.ts (10 cases): PUT
/fortnox-topup, the nightly top-up's switch on a Fortnox connection. The years it could add to are faked, as there; the
connection's row is real, and the dispatcher's own answers go through it at the end."""

import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.migration_providers import fortnox_topup_routes as routes
from api.migration_providers.extension import arcim_migration_extension
from api.migration_providers.fortnox_topup import FORTNOX_TOPUP_KEY, FORTNOX_TOPUP_RUN_KEY, read_fortnox_topup
from api.models.user import User
from api.sie.append import SIEAppendYear
from api.tests.import_export.arcim import Fake, Fakes, context, insert_consent, insert_sie_import, json_of, make_request
from api.tests.parties.conftest import anonymous, as_viewer
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/extensions/ext/arcim-migration/fortnox-topup"
CONSENT = "11111111-1111-4111-8111-111111111111"
CHANGED_AT = "2026-11-20T10:00:00.000Z"
YEAR = SIEAppendYear(fiscal_period_id="p-2026", name="2026", start="2026-01-01", end="2026-12-31", base_import_id="base-2026", source_year=None)


@pytest.fixture(autouse=True)
def years(monkeypatch: pytest.MonkeyPatch) -> Fake:
  return Fakes(monkeypatch).patch(routes, "appendable_sie_years", [YEAR])


class Switch:
  def __init__(self, session: AsyncSession, user: User, company: UUID) -> None:
    self.session, self.user, self.company = session, user, company
    self.ctx = context(session, user_id=user.id, company_id=company)
    self.stored: dict[str, Any] = self.ctx.settings.stored

  async def put(self, body: Any) -> tuple[int, Any]:
    response = await routes.switch(make_request(f"https://app.example{URL}", method="PUT", body=body), self.ctx)
    return response.status_code, json_of(response)

  async def view(self) -> Any:
    return await read_fortnox_topup(self.ctx.settings, self.session, str(self.company))


@pytest.fixture
def switch(session: AsyncSession, user: User, company: UUID) -> Switch:
  return Switch(session, user, company)


async def test_declares_the_write_gate_whoever_may_import_through_the_connection_may_turn_it_on() -> None:
  [route] = [route for route in arcim_migration_extension.api_routes if (route.method, route.path) == ("PUT", "/fortnox-topup")]
  assert route.require_write is True
  assert route.handler is routes.switch


@pytest.mark.parametrize(
  "body",
  [
    {},
    {"consentId": CONSENT},
    {"consentId": "not-a-uuid", "enabled": True},
    {"consentId": CONSENT, "enabled": "yes"},
    {"consentId": CONSENT, "enabled": True, "companyId": "other"},
    "not json",
  ],
)
async def test_refuses_invalid_input(switch: Switch, body: Any) -> None:
  assert (await switch.put(body))[0] == 400
  assert switch.stored == {}


async def test_answers_404_for_a_connection_the_company_does_not_have_or_one_not_accepted(switch: Switch) -> None:
  other = await make_company(switch.session, switch.user, active=False)
  for consent_id in (
    str(uuid4()),
    await insert_consent(switch.session, other),
    await insert_consent(switch.session, switch.company, status=0),
  ):
    status, body = await switch.put({"consentId": consent_id, "enabled": True})
    assert (status, body["error"]["code"]) == (404, "PROVIDER_CONSENT_NOT_FOUND")
    assert switch.stored == {}


async def test_answers_400_for_a_connection_to_another_system(switch: Switch) -> None:
  consent_id = await insert_consent(switch.session, switch.company, provider="visma")
  status, body = await switch.put({"consentId": consent_id, "enabled": True})
  assert (status, body["error"]["code"]) == (400, "VALIDATION_ERROR")
  assert body["error"]["message"] == "Nattlig hämtning av nya verifikationer finns bara för en Fortnox-anslutning."
  assert body["error"]["message_en"] == "The nightly fetch of new vouchers is only available for a Fortnox connection."
  assert switch.stored == {}


async def test_refuses_to_turn_it_on_with_no_open_year_imported_from_fortnox(switch: Switch, years: Fake) -> None:
  """So it never only stops at night."""
  years.answer = []
  consent_id = await insert_consent(switch.session, switch.company)
  status, body = await switch.put({"consentId": consent_id, "enabled": True})
  assert (status, body["error"]["code"]) == (409, "PROVIDER_TOPUP_NO_OPEN_YEAR")
  assert years.args == [(str(switch.company), "Fortnox")]
  assert switch.stored == {}


async def test_turns_it_on_for_the_member_who_asked_and_answers_with_what_the_connection_shows(switch: Switch) -> None:
  consent_id = await insert_consent(switch.session, switch.company)
  status, body = await switch.put({"consentId": consent_id, "enabled": True})
  assert status == 200
  setting = switch.stored[FORTNOX_TOPUP_KEY]
  assert datetime.fromisoformat(setting.pop("changedAt")) <= datetime.now(UTC)
  assert setting == {"enabled": True, "consentId": consent_id, "changedBy": str(switch.user.id)}
  assert body["data"] == {"consentId": consent_id, "enabled": True, "lastRun": None}


def the_setting(**overrides: Any) -> dict[str, Any]:
  return {"enabled": True, "consentId": CONSENT, "changedBy": "user-1", "changedAt": CHANGED_AT, **overrides}


def the_run(**overrides: Any) -> dict[str, Any]:
  return {
    "settingChangedAt": CHANGED_AT,
    "startedAt": "2026-11-25T01:30:00.000Z",
    "finishedAt": "2026-11-25T01:31:00.000Z",
    "outcome": "added",
    "added": 2,
    "skippedDuplicates": 0,
    "skippedReversed": 0,
    "failures": 0,
    "reason": None,
    **overrides,
  }


async def test_turns_it_off_without_asking_for_a_year_and_the_last_run_no_longer_shows(switch: Switch, years: Fake) -> None:
  switch.stored.update({FORTNOX_TOPUP_KEY: the_setting(), FORTNOX_TOPUP_RUN_KEY: the_run()})
  assert (await switch.view())["lastRun"] == the_run()
  status, body = await switch.put({"consentId": CONSENT, "enabled": False})
  assert (status, body["data"]) == (200, {"consentId": CONSENT, "enabled": False, "lastRun": None})
  assert years.calls == []


async def test_turns_it_off_also_when_the_connection_is_gone(switch: Switch) -> None:
  assert (await switch.put({"consentId": CONSENT, "enabled": False}))[0] == 200
  setting = switch.stored[FORTNOX_TOPUP_KEY]
  assert (setting["enabled"], setting["consentId"], setting["changedBy"]) == (False, CONSENT, str(switch.user.id))


async def test_a_failed_switch_is_a_500_with_its_log_line(switch: Switch, years: Fake) -> None:
  years.answer = failure = RuntimeError("database unavailable")
  consent_id = await insert_consent(switch.session, switch.company)
  status, body = await switch.put({"consentId": consent_id, "enabled": True})
  assert (status, body["error"]["code"]) == (500, "INTERNAL_ERROR")
  assert switch.ctx.log.of("error") == [("fortnox top-up switch failed", failure, {"enabled": True})]


class TestWhatTheConnectionShows:
  """readFortnoxTopup, ported early for this route. The full suite of fortnox-topup.ts comes with the night's run."""

  @pytest.mark.parametrize(
    ("run", "shown"),
    [
      ({"outcome": "stopped"}, {"outcome": "stopped"}),
      # Ended from outside before it finished: a failed night, and on the third in a row a stop.
      ({"outcome": "running", "finishedAt": None}, {"outcome": "failed", "failures": 1}),
      ({"outcome": "running", "finishedAt": None, "failures": 2}, {"outcome": "stopped", "failures": 3}),
    ],
  )
  async def test_a_stopped_run_turns_the_switch_off(self, switch: Switch, run: dict[str, Any], shown: dict[str, Any]) -> None:
    switch.stored.update({FORTNOX_TOPUP_KEY: the_setting(), FORTNOX_TOPUP_RUN_KEY: the_run(**run)})
    view = await switch.view()
    assert {key: view["lastRun"][key] for key in shown} == shown
    assert view["enabled"] is (shown["outcome"] != "stopped")

  async def test_a_run_going_on_or_under_an_earlier_choice(self, switch: Switch) -> None:
    now = datetime.now(UTC).isoformat()
    going = the_run(outcome="running", startedAt=now, finishedAt=None)
    switch.stored.update({FORTNOX_TOPUP_KEY: the_setting(), FORTNOX_TOPUP_RUN_KEY: going})
    assert await switch.view() == {"consentId": CONSENT, "enabled": True, "lastRun": going}
    switch.stored[FORTNOX_TOPUP_KEY] = the_setting(changedAt=now)
    assert await switch.view() == {"consentId": CONSENT, "enabled": True, "lastRun": None}
    switch.stored.clear()
    assert await switch.view() is None

  @pytest.mark.parametrize(
    ("job_state", "job_result", "shown"),
    [
      (
        "completed",
        {"details": {"append": {"added": 3, "possibleDuplicatesSkipped": 1}}},
        {"outcome": "added", "added": 5, "skippedDuplicates": 1, "failures": 0},
      ),
      ("completed", {"journalEntriesCreated": 4}, {"outcome": "added", "added": 6, "skippedDuplicates": 0, "failures": 0}),
      ("failed", {}, {"outcome": "failed", "added": 2, "failures": 2}),
    ],
  )
  async def test_an_import_left_going_reads_as_what_it_came_to(self, switch: Switch, job_state: str, job_result: dict[str, Any], shown: dict[str, Any]) -> None:
    job = {"status": job_state, "job_state": job_state, "job_phase": "finalize", "job_result": json.dumps(job_result)}
    import_id = await insert_sie_import(switch.session, switch.company, switch.user.id, **job)
    switch.stored.update({FORTNOX_TOPUP_KEY: the_setting(), FORTNOX_TOPUP_RUN_KEY: the_run(outcome="running", failures=1, importId=import_id)})
    last_run = (await switch.view())["lastRun"]
    assert {key: last_run[key] for key in shown} == shown

  async def test_an_unreadable_import_leaves_the_run_going_and_the_transaction_usable(self, switch: Switch) -> None:
    going = the_run(outcome="running", importId="not-an-import")
    switch.stored.update({FORTNOX_TOPUP_KEY: the_setting(), FORTNOX_TOPUP_RUN_KEY: going})
    assert (await switch.view())["lastRun"] == going
    await insert_consent(switch.session, switch.company)


@pytest.mark.usefixtures("arcim_registered")
class TestThroughTheDispatcher:
  BODY = {"consentId": CONSENT, "enabled": True}

  async def test_answers_401_without_a_session_and_never_reaches_the_switch(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "PUT", URL, json=self.BODY)).status_code == 401

  async def test_answers_403_to_a_viewer_and_the_owner_reaches_it(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    body = {"consentId": await insert_consent(session, company), "enabled": True}
    assert (await client.put(URL, json=body)).json() == {"data": {**body, "lastRun": None}}
    await as_viewer(session, company, user)
    assert (await client.put(URL, json={**body, "enabled": False})).status_code == 403
