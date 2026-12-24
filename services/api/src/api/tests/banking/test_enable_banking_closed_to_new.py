"""Port of src/extensions/general/enable-banking/__tests__/closed-to-new.test.ts (5 cases): once the switch campaign is on
(OPENPAYMENTS_SWITCH_DEADLINE), Enable Banking takes no new connection, renewal or shared session. Nothing may reach the
bank, the session RPC or the database before the refusal.
"""

from typing import Any
from uuid import UUID

import pytest
from api.cash_accounts import configuration
from api.models.user import User
from api.settings import settings
from api.tests.banking.enable_banking_harness import Gates, body_of, make_ctx, make_request, route
from api.tests.banking.enable_banking_harness import gates as gates
from api.tests.banking.test_enable_banking_connect_route import Harness, connections, insert_connection
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CONNECT = route("POST", "/connect")
ATTACH = route("POST", "/attach")


@pytest.fixture
def h(monkeypatch: pytest.MonkeyPatch, gates: Gates) -> Harness:
  monkeypatch.setattr(settings, "OPENPAYMENTS_SWITCH_DEADLINE", "2026-11-30")
  return Harness(monkeypatch)


async def connect(session: AsyncSession, company: UUID, user: User, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
  ctx, _, _ = make_ctx(session, company, user.id)
  res = await CONNECT(make_request("POST", "/connect", body), ctx)
  return res.status_code, body_of(res)


class TestEnableBankingTakesNoNewConnectionOnceTheSwitchCampaignIsOn:
  async def test_refuses_a_fresh_connect_to_a_bank_the_new_provider_reaches_pointing_at_kopplingar(
    self, h: Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    status, body = await connect(session, company, user, {"aspsp_name": "SEB", "aspsp_country": "SE"})
    assert status == 409
    assert body == {
      "code": "ENABLE_BANKING_CLOSED",
      "error": "Den gamla bankkopplingen tar inte emot nya kopplingar. Koppla SEB med BankID under Kopplingar i stället, "
      + "så hämtas transaktionerna genom den nya leverantören.",
    }
    assert (h.start_calls, h.method_calls) == ([], [])
    assert await connections(session, company) == []

  async def test_refuses_a_fresh_connect_to_a_bank_the_new_provider_does_not_reach_pointing_at_the_file_import(
    self, h: Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    status, body = await connect(session, company, user, {"aspsp_name": "Wise", "aspsp_country": "SE"})
    assert status == 409
    assert body["error"] == (
      "Den gamla bankkopplingen tar inte emot nya kopplingar. Wise nås inte av den nya leverantören: "
      + "importera kontoutdrag därifrån som fil under Importera, Bankfil."
    )

  async def test_refuses_a_renewal_of_an_existing_row_by_its_stored_bank_before_its_session_is_touched(
    self, h: Harness, session: AsyncSession, company: UUID, user: User
  ) -> None:
    row = await insert_connection(
      session, company, user, status="expired", bank_name="Handelsbanken", provider="handelsbanken-se", session_id="sess-1", psu_type="business"
    )
    before = await connections(session, company)
    status, body = await connect(session, company, user, {"connection_id": row})
    assert status == 409
    assert body["code"] == "ENABLE_BANKING_CLOSED"
    assert "Koppla Handelsbanken med BankID under Kopplingar" in body["error"]
    assert (h.start_calls, h.delete_calls) == ([], [])
    assert await connections(session, company) == before

  async def test_refuses_reusing_a_session_held_for_another_company(
    self, h: Harness, monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User
  ) -> None:
    attached: list[Any] = []

    async def attach(*args: Any) -> None:
      attached.append(args)

    monkeypatch.setattr(configuration, "attach_shared_bank_session", attach)
    ctx, _, _ = make_ctx(session, company, user.id)
    res = await ATTACH(make_request("POST", "/attach", {"connection_id": "11111111-1111-4111-8111-111111111111"}), ctx)
    assert res.status_code == 409
    assert body_of(res)["code"] == "ENABLE_BANKING_CLOSED"
    assert attached == []

  async def test_lets_a_connect_through_to_its_usual_checks_while_there_is_no_switch_campaign(
    self, h: Harness, monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User
  ) -> None:
    monkeypatch.setattr(settings, "OPENPAYMENTS_SWITCH_DEADLINE", "")
    await insert_connection(
      session, company, user, status="active", bank_name="SEB", aggregator="open_payments", provider="open_payments", bic="SWEDSESS", session_id="consent-1"
    )
    status, body = await connect(session, company, user, {"aspsp_name": "SEB", "aspsp_country": "SE"})
    # The next check after the closed door: the bank is already read through the new connection.
    assert (status, body["code"]) == (409, "OPEN_PAYMENTS_CONNECTION_EXISTS")
