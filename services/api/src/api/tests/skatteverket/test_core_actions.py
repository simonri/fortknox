"""Port of src/extensions/general/skatteverket/__tests__/core-actions.test.ts: the services behind the AGI pre-validation and the
skattekonto sync, called as v1 and MCP call them. The TS mocked the AGI client, the audit writer, the capability and the auth; here only
Skatteverket is faked."""

from decimal import Decimal
from typing import Any

import pytest
from api.skatteverket import core_actions
from api.skatteverket.agi_client import AgiError
from api.skatteverket.api_client import SkvAuth
from api.skatteverket.core_actions import preview_skattekonto_sync, sync_skattekonto_now, validate_agi_uppgift
from api.skatteverket.skattekonto_client import SkatteverketSkattekontoError
from api.skatteverket.skattekonto_sync import SkattekontoSyncResult
from api.tests.fixtures.pg import insert_company_member, insert_user
from api.tests.skatteverket.doors import Doors
from api.tests.skatteverket.world import answer
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

HU = {"agRegistreradId": "165560000167", "redovisningsPeriod": "202609", "summaSkatteavdr": 8200}


async def validate(doors: Doors, payload: Any = HU, uppgift: str = "huvuduppgift") -> dict[str, Any]:
  return await validate_agi_uppgift(doors.session, doors.user_id, doors.company_id, {"uppgift": uppgift, "payload": payload})


def shape(result: dict[str, Any]) -> tuple[Any, Any, Any]:
  return result["ok"], result["code"], result["http_status"]


async def set_token_status(doors: Doors, status: str) -> None:
  await doors.session.execute(text("UPDATE skatteverket_tokens SET status = :s WHERE company_id = :c"), {"s": status, "c": doors.company_id})


class TestValidateAgiUppgift:
  async def test_answers_extension_disabled_while_the_integration_is_off(self, doors: Doors) -> None:
    doors.world.configure(SKATTEVERKET_ENABLED="")
    assert shape(await validate(doors)) == (False, "EXTENSION_DISABLED", 503)
    assert doors.skv.calls == []

  async def test_answers_capability_blocked_without_the_paid_capability(self, doors: Doors) -> None:
    await doors.session.execute(text("DELETE FROM capability_grants WHERE company_id = :c"), {"c": doors.company_id})
    assert shape(await validate(doors)) == (False, "SKATTEVERKET_CAPABILITY_BLOCKED", 403)
    assert doors.skv.calls == []

  async def test_checks_the_payload_against_the_schema_before_sending(self, doors: Doors) -> None:
    result = await validate(doors, {**HU, "extra": 1})
    assert shape(result) == (False, "VALIDATION_ERROR", 400)
    assert "§7" in result["error"]
    assert result["details"]["issues"]
    assert doors.skv.calls == []

  async def test_answers_the_kontrollsvar_and_the_call_has_one_audit_row(self, doors: Doors) -> None:
    doors.skv.on("/huvuduppgift/kontrollera", answer({"status": "OK", "fel": []}))
    assert await validate(doors) == {"ok": True, "data": {"status": "OK", "fel": []}}
    [call] = doors.skv.calls
    assert call.body is not None
    assert '"summaSkatteavdr":8200' in call.body
    assert await doors.endpoints() == [("agi.kontrollera.hu", "ok")]

  async def test_maps_a_403_to_access_denied_with_skatteverkets_status_and_felkod(self, doors: Doors, monkeypatch: pytest.MonkeyPatch) -> None:
    async def refused(*_: Any) -> AgiError:
      return AgiError(403, "Behörighet saknas", {"kod": "E403"})

    monkeypatch.setattr(core_actions, "agi_kontrollera_hu", refused)
    result = await validate(doors)
    assert shape(result) == (False, "SKATTEVERKET_ACCESS_DENIED", 403)
    assert (result["error"], result["details"]) == ("Behörighet saknas", {"skv_status": 403, "skv_kod": "E403"})
    assert await doors.endpoints() == []

  async def test_no_connection_is_not_connected(self, doors: Doors) -> None:
    await doors.session.execute(text("DELETE FROM skatteverket_tokens WHERE company_id = :c"), {"c": doors.company_id})
    result = await validate(doors)
    assert (result["ok"], result["code"], result["details"]) == (False, "SKATTEVERKET_NOT_CONNECTED", {"skv_code": "NOT_CONNECTED"})
    assert doors.skv.calls == []


class TestSkattekontoSyncServices:
  @pytest.fixture(autouse=True)
  def syncs(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, Any, Any]]:
    """The syncs run, each (company, auth, audited user); `outcome` is what they answer or raise."""
    ran: list[tuple[Any, Any, Any]] = []
    self.outcome: Any = SkattekontoSyncResult(1, 0, 0, Decimal(0), Decimal(0), "now")

    async def sync(ctx: Any, auth: Any = None, *, audit_user_id: str | None = None) -> SkattekontoSyncResult:
      ran.append((ctx.company_id, auth, audit_user_id))
      if isinstance(self.outcome, Exception):
        raise self.outcome
      return self.outcome  # type: ignore[no-any-return]

    monkeypatch.setattr(core_actions, "sync_skattekonto", sync)
    return ran

  async def test_the_preview_resolves_the_connection_and_never_syncs(self, doors: Doors, syncs: list[Any]) -> None:
    doors.world.system_auth("on")
    await doors.world.connection(doors.company_id, "165560000001")
    await doors.world.put_extension_value(doors.company_id, "skattekonto_last_synced_at", "2026-09-26T07:00:00.000Z")
    result = await preview_skattekonto_sync(doors.session, doors.user_id, doors.company_id)
    assert result == {"ok": True, "data": {"auth_source": "system", "last_synced_at": "2026-09-26T07:00:00.000Z"}}
    assert (syncs, doors.skv.calls) == ([], [])

  async def test_an_expired_connection_answers_session_expired_without_a_sync(self, doors: Doors, syncs: list[Any]) -> None:
    await set_token_status(doors, "needs_reconsent")
    result = await sync_skattekonto_now(doors.session, doors.user_id, doors.company_id)
    assert shape(result) == (False, "SKATTEVERKET_NOT_CONNECTED", 401)
    assert result["details"] == {"skv_code": "SESSION_EXPIRED"}
    assert syncs == []

  async def test_no_skattekonto_answers_its_own_status_and_sentence_not_a_500(self, doors: Doors) -> None:
    # A company too new to have a skattekonto (B07).
    self.outcome = SkatteverketSkattekontoError("Inget skattekonto är registrerat hos Skatteverket.", None, 404)
    assert await sync_skattekonto_now(doors.session, doors.user_id, doors.company_id) == {
      "ok": False,
      "code": "SKATTEVERKET_API_ERROR",
      "http_status": 502,
      "error": "Inget skattekonto är registrerat hos Skatteverket.",
      "details": {"skv_status": 404},
    }

  async def test_any_other_skattekonto_failure_still_raises(self, doors: Doors) -> None:
    self.outcome = SkatteverketSkattekontoError("Internt fel hos Skatteverket.", 4, 500)
    with pytest.raises(SkatteverketSkattekontoError) as raised:
      await sync_skattekonto_now(doors.session, doors.user_id, doors.company_id)
    assert raised.value is self.outcome

  async def test_syncs_on_the_company_auth_and_audits_the_member_who_asked(self, doors: Doors, syncs: list[Any]) -> None:
    asker = await insert_user(doors.session)
    await insert_company_member(doors.session, doors.company_id, asker, "member")  # type: ignore[arg-type]
    result = await sync_skattekonto_now(doors.session, str(asker), doors.company_id)
    assert (result["ok"], result["data"]["booked"]) == (True, 1)
    assert syncs == [(doors.company_id, SkvAuth("user", doors.user_id, doors.company_id), str(asker))]
