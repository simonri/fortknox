"""Ports of src/app/api/supplier-invoices/[id]/payee (8), payee-alerts (2) and bank-held-payments (5) route tests, against
real rows: banking's payee_alerts.py and order_signed_payment.py run for real."""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.conftest import refuse
from api.tests.ledger.conftest import anonymous
from api.tests.purchasing.conftest import set_role
from api.tests.purchasing.si_fakes import insert_payment_order, insert_si, insert_supplier, rows
from api.transactions.payments import order_signed_payment
from fastapi import FastAPI
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ALERTS = "/supplier-invoices/payee-alerts"
HELD = "/supplier-invoices/bank-held-payments"


@pytest_asyncio.fixture
async def changed(session: AsyncSession, company: UUID, user: User) -> str:
  """An unpaid invoice that states another bankgiro than the supplier card."""
  supplier = await insert_supplier(session, company, user.id, name="Derome Bygg AB", bankgiro="5050-1055")
  return await insert_si(session, company, user.id, supplier_id=supplier, payee_bankgiro="9020-0007")


async def decisions(session: AsyncSession) -> list[dict[str, Any]]:
  return await rows(session, "SELECT payee_key, decision, note FROM supplier_payee_confirmations")


async def card(session: AsyncSession) -> str | None:
  [row] = await rows(session, "SELECT bankgiro FROM suppliers")
  return row["bankgiro"]


class TestReadPayee:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, changed: str) -> None:
    assert (await anonymous(app, "GET", f"/supplier-invoices/{changed}/payee")).status_code == 401

  async def test_returns_404_for_an_unknown_invoice_and_for_an_id_that_is_no_uuid(self, client: httpx.AsyncClient, company: UUID) -> None:
    for invoice_id in (uuid4(), "not-a-uuid"):
      res = await client.get(f"/supplier-invoices/{invoice_id}/payee")
      assert (res.status_code, res.json()["error"]["code"]) == (404, "SI_NOT_FOUND")

  async def test_answers_the_view_for_the_active_company(self, client: httpx.AsyncClient, changed: str) -> None:
    res = await client.get(f"/supplier-invoices/{changed}/payee")
    assert res.status_code == 200, res.text
    view = res.json()["data"]
    assert view.pop("supplier_id")
    assert view == {
      "supplier_invoice_id": changed,
      "supplier_name": "Derome Bygg AB",
      "kind": "changed",
      "alert": "changed",
      "decision": None,
      "hold": "payee_unconfirmed",
      "old_payee": "BG 5050-1055",
      "new_payee": "BG 9020-0007",
      "new_payee_key": "bankgiro:90200007",
      "last_decision": None,
      "payable": True,
    }


class TestDecidePayee:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, session: AsyncSession, changed: str) -> None:
    assert (await anonymous(app, "POST", f"/supplier-invoices/{changed}/payee", json={"decision": "confirmed"})).status_code == 401
    assert await decisions(session) == []

  async def test_returns_400_for_a_decision_it_does_not_know(self, client: httpx.AsyncClient, session: AsyncSession, changed: str) -> None:
    for body in ({"decision": "maybe"}, {"decision": "confirmed", "update_supplier_card": "yes"}, {"decision": "confirmed", "note": "x" * 501}):
      assert (await client.post(f"/supplier-invoices/{changed}/payee", json=body)).status_code == 400, body
    assert await decisions(session) == []

  async def test_returns_404_for_an_unknown_invoice_and_409_when_there_is_nothing_to_decide(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    for invoice_id in (uuid4(), "not-a-uuid"):
      res = await client.post(f"/supplier-invoices/{invoice_id}/payee", json={"decision": "confirmed"})
      assert (res.status_code, res.json()["error"]["code"]) == (404, "SI_NOT_FOUND")
    plain = await insert_si(session, company, user.id)
    res = await client.post(f"/supplier-invoices/{plain}/payee", json={"decision": "rejected"})
    assert (res.status_code, res.json()["error"]["code"]) == (409, "SUPPLIER_PAYEE_NOTHING_TO_DECIDE")

  async def test_refuses_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, changed: str) -> None:
    await set_role(session, company, user.id, "viewer")
    assert (await client.post(f"/supplier-invoices/{changed}/payee", json={"decision": "confirmed"})).status_code == 403
    assert await decisions(session) == []

  async def test_records_the_persons_decision(self, client: httpx.AsyncClient, session: AsyncSession, changed: str) -> None:
    body = {"decision": "confirmed", "update_supplier_card": False, "note": "  ringde "}
    res = await client.post(f"/supplier-invoices/{changed}/payee", json=body)
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert (data["supplier_invoice_id"], data["decision"], data["payee"], data["supplier_card_updated"]) == (changed, "confirmed", "BG 9020-0007", False)
    assert await decisions(session) == [{"payee_key": "bankgiro:90200007", "decision": "confirmed", "note": "ringde"}]
    assert await card(session) == "5050-1055"

  async def test_a_confirm_puts_the_account_on_the_card_by_default(self, client: httpx.AsyncClient, session: AsyncSession, changed: str) -> None:
    res = await client.post(f"/supplier-invoices/{changed}/payee", json={"decision": "confirmed"})
    assert res.json()["data"]["supplier_card_updated"] is True
    assert (await card(session) or "").replace("-", "") == "90200007"


class TestPayeeAlerts:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, changed: str) -> None:
    assert (await anonymous(app, "GET", ALERTS)).status_code == 401

  async def test_answers_the_markers_only_invoice_alert_and_hold_never_the_accounts(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, changed: str
  ) -> None:
    await insert_si(session, company, user.id)
    res = await client.get(ALERTS)
    assert (res.status_code, res.json()["data"]) == (200, [{"supplier_invoice_id": changed, "alert": "changed", "hold": "payee_unconfirmed"}])


class TestBankHeldPayments:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", HELD, params={"ids": str(uuid4()), "via": "bank_row"})).status_code == 401

  @pytest.mark.parametrize(
    ("params", "field"),
    [
      ({"ids": "nope", "via": "bank_row"}, "ids"),
      ({"ids": "", "via": "bank_row"}, "ids"),
      ({"ids": str(uuid4())}, "via"),
      ({"ids": str(uuid4()), "via": "cash"}, "via"),
      ({"ids": ",".join([str(uuid4())] * 101), "via": "bank_row"}, "ids"),
    ],
  )
  async def test_returns_400_for_a_query_it_cannot_read_and_reads_nothing(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch, params: dict[str, str], field: str
  ) -> None:
    async def unread(*_args: Any) -> None:
      raise AssertionError("read")

    monkeypatch.setattr(order_signed_payment, "check_bank_held_payments", unread)
    res = await client.get(HELD, params=params)
    assert res.status_code == 400
    error = res.json()["error"]
    assert (error["code"], error["details"]["field"]) == ("VALIDATION_ERROR", field)
    assert error["details"]["message"]

  async def test_answers_a_warning_per_payment_the_bank_holds_naming_the_order_and_the_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    free, held = await insert_si(session, company, user.id), await insert_si(session, company, user.id, supplier_invoice_number="F-7731")
    order = await insert_payment_order(
      session, company, user, held, status="accepted", provider="open_payments", amount=12500, requested_execution_date="2026-12-10"
    )
    res = await client.get(HELD, params={"ids": f" {free}, {held},", "via": "bank_row"})
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert data["failed"] is False
    [warning] = data["warnings"]
    assert (warning["code"], warning["payment_order_id"], warning["supplier_invoice_id"]) == ("SI_SIGNED_BANK_PAYMENT", order, held)
    assert "F-7731" in warning["message_sv"]
    assert "med betalningsdag 2026-12-10" in warning["message_sv"]
    assert "välj en annan rad" in warning["message_sv"]

  async def test_says_a_signed_payment_the_way_another_way_of_paying_is_told_it(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    held = await insert_si(session, company, user.id)
    await insert_payment_order(session, company, user, held, status="awaiting_second_signer", provider="open_payments")
    [warning] = (await client.get(HELD, params={"ids": held, "via": "other"})).json()["data"]["warnings"]
    assert "avbryt den under Betalningar först" in warning["message_sv"]

  async def test_answers_no_warning_when_the_bank_holds_no_payment(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    res = await client.get(HELD, params={"ids": await insert_si(session, company, user.id), "via": "bank_row"})
    assert (res.status_code, res.json()["data"]) == (200, {"warnings": [], "failed": False})

  async def test_says_so_when_the_orders_could_not_be_read(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_args: Any) -> None:
      raise DBAPIError("SELECT", None, Exception("timeout"))

    monkeypatch.setattr(order_signed_payment, "find_bank_held_payments", broken)
    res = await client.get(HELD, params={"ids": str(uuid4()), "via": "bank_row"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["failed"], [w["code"] for w in data["warnings"]]) == (True, ["SI_BANK_PAYMENT_CHECK_FAILED"])


async def test_a_decision_the_database_refuses_answers_its_own_code(client: httpx.AsyncClient, session: AsyncSession, changed: str) -> None:
  async with refuse(session, "supplier_payee_confirmations", "INSERT"):
    res = await client.post(f"/supplier-invoices/{changed}/payee", json={"decision": "rejected"})
  assert res.json()["error"]["code"] == "SUPPLIER_PAYEE_DECISION_FAILED"
