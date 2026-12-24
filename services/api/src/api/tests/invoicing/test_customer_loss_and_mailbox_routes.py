"""Ports of src/app/api/invoices/[id]/customer-loss/__tests__/route.test.ts (9) and digital-mailbox/send/__tests__/route.test.ts
(6): the routes over their services, patched as the TS patched them (invoicing.api.20 and .23 port the services)."""

from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.bookkeeping.service import AccountsNotInChartError
from api.common.dates import today_iso_stockholm
from api.invoices import customer_loss, customer_loss_doubtful, digital_mailbox_send
from api.models.user import User
from api.settings import settings
from api.tests.invoicing.conftest import set_role
from api.tests.invoicing.test_collections_routes import Recorded, code
from api.tests.invoicing.test_collections_routes import stand_in as stand_in
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("company")]

ID = "11111111-1111-4111-8111-111111111111"
LOSS = f"/invoices/{ID}/customer-loss"
OK = {"ok": True, "writeOffId": "wo-1", "journalEntryId": "je-1", "invoiceStatus": "written_off", "amount": Decimal("1250.50")}


class Losses:
  def __init__(self, stand_in: Any) -> None:
    self.doubtful: Recorded = stand_in(customer_loss_doubtful, "record_doubtful_loss", OK)
    self.confirmed: Recorded = stand_in(customer_loss, "record_confirmed_loss", OK)
    self.recovered: Recorded = stand_in(customer_loss, "record_recovered_loss", OK)
    self.state: Recorded = stand_in(customer_loss, "load_customer_loss_state", "state")

  @property
  def recorded(self) -> int:
    return len(self.doubtful.calls) + len(self.confirmed.calls) + len(self.recovered.calls)


@pytest.fixture
def losses(stand_in: Any, monkeypatch: pytest.MonkeyPatch) -> Losses:
  monkeypatch.setattr(settings, "CUSTOMER_LOSS_ENABLED", "1")
  monkeypatch.setattr(customer_loss, "build_customer_loss_view", lambda state, **kwargs: {"state": state, **kwargs})
  return Losses(stand_in)


class TestCustomerLoss:
  async def test_answers_401_without_a_session(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", LOSS)).status_code == 401
    assert (await anonymous(app, "POST", LOSS, json={"kind": "doubtful", "reason": "x"})).status_code == 401

  async def test_refuses_a_viewer_the_decision(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, losses: Losses) -> None:
    await set_role(session, company, user.id, "viewer")
    assert (await client.post(LOSS, json={"kind": "doubtful", "reason": "x"})).status_code == 403
    assert losses.recorded == 0

  async def test_answers_400_on_a_bad_id_or_body(self, client: httpx.AsyncClient, losses: Losses) -> None:
    assert (await client.get("/invoices/nope/customer-loss")).status_code == 400
    assert (await client.post("/invoices/nope/customer-loss", json={"kind": "doubtful", "reason": "x"})).status_code == 400
    for body in (
      {},
      {"kind": "other", "reason": "x"},
      {"kind": "doubtful", "reason": "  "},
      {"kind": "doubtful", "reason": "x", "entry_date": "1 nov"},
      {"kind": "confirmed", "reason": "x", "evidence_document_id": "nope"},
      {"kind": "recovered", "reason": "x"},
      {"kind": "recovered", "reason": "x", "amount": 0},
      {"kind": "recovered", "reason": "x", "amount": 1, "payment_account": "abc"},
    ):
      assert (await client.post(LOSS, json=body)).status_code == 400, body
    assert losses.recorded == 0

  async def test_answers_404_for_an_invoice_it_cannot_see(self, client: httpx.AsyncClient, losses: Losses) -> None:
    losses.state.answer = None
    res = await client.get(LOSS)
    assert (res.status_code, code(res)) == (404, "INVOICE_NOT_FOUND")

  async def test_refuses_every_new_decision_while_the_switch_is_off_and_still_shows_the_view(
    self, client: httpx.AsyncClient, company: UUID, losses: Losses, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    today = today_iso_stockholm()
    assert (await client.get(LOSS)).json() == {"data": {"state": "state", "enabled": True, "today": today}}
    monkeypatch.setattr(settings, "CUSTOMER_LOSS_ENABLED", "")
    res = await client.post(LOSS, json={"kind": "doubtful", "reason": "x"})
    assert (res.status_code, code(res), losses.recorded) == (503, "CUSTOMER_LOSS_DISABLED", 0)
    res = await client.get(LOSS)
    assert (res.status_code, res.headers["cache-control"]) == (200, "no-store")
    assert res.json() == {"data": {"state": "state", "enabled": False, "today": today}}
    assert losses.state.calls[0] == ((company, UUID(ID)), {})

  async def test_books_a_befarad_loss_for_the_person_on_the_chosen_date(self, client: httpx.AsyncClient, company: UUID, user: User, losses: Losses) -> None:
    res = await client.post(LOSS, json={"kind": "doubtful", "reason": " Svarar inte ", "entry_date": "2026-11-30"})
    assert (res.status_code, res.json()) == (
      200,
      {"data": {"write_off_id": "wo-1", "journal_entry_id": "je-1", "invoice_status": "written_off", "amount": 1250.5}},
    )
    params = {"invoiceId": ID, "entryDate": "2026-11-30", "reason": "Svarar inte", "decidedBy": user.id}
    assert losses.doubtful.calls == [((company, user.id, params), {})]
    assert losses.recorded == 1

  async def test_books_a_konstaterad_loss_with_its_evidence(self, client: httpx.AsyncClient, user: User, losses: Losses) -> None:
    await client.post(LOSS, json={"kind": "confirmed", "reason": "Konkurs", "evidence_document_id": ID})
    await client.post(LOSS, json={"kind": "confirmed", "reason": "Konkurs"})
    common = {"invoiceId": ID, "entryDate": today_iso_stockholm(), "reason": "Konkurs", "decidedBy": user.id}
    assert [args[2] for args, _ in losses.confirmed.calls] == [{**common, "evidenceDocumentId": ID}, {**common, "evidenceDocumentId": None}]
    assert losses.recorded == 2

  async def test_answers_a_refusal_with_its_registered_code(self, client: httpx.AsyncClient, losses: Losses) -> None:
    losses.confirmed.answer = {"ok": False, "code": "CUSTOMER_LOSS_EVIDENCE_REQUIRED"}
    res = await client.post(LOSS, json={"kind": "confirmed", "reason": "Konkurs"})
    assert (res.status_code, code(res)) == (400, "CUSTOMER_LOSS_EVIDENCE_REQUIRED")

  @pytest.mark.parametrize("account", [None, "1931"])
  async def test_books_a_recovery_on_the_account_it_names_or_leaves_it_to_the_service(
    self, client: httpx.AsyncClient, losses: Losses, account: str | None
  ) -> None:
    named = {"payment_account": account} if account else {}
    res = await client.post(LOSS, json={"kind": "recovered", "reason": "Utdelning", "amount": 125, **named})
    assert res.status_code == 200
    params = losses.recovered.calls[0][0][2]
    assert (params["amount"], params["paymentAccount"]) == (Decimal("125"), account)


MAILBOX = "/invoices/inv-1/digital-mailbox"


class TestDigitalMailbox:
  @pytest.fixture
  def send(self, stand_in: Any) -> Recorded:
    recorded: Recorded = stand_in(digital_mailbox_send, "send_invoice_to_digital_mailbox", None)
    return recorded

  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", MAILBOX)).status_code == 401
    assert (await anonymous(app, "POST", f"{MAILBOX}/send", json={"provider": "kivra"})).status_code == 401

  async def test_refuses_a_viewer_the_send(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, send: Recorded) -> None:
    await set_role(session, company, user.id, "viewer")
    assert (await client.post(f"{MAILBOX}/send", json={"provider": "kivra"})).status_code == 403
    assert send.calls == []

  async def test_answers_the_options_and_the_earlier_sends_uncached(self, client: httpx.AsyncClient, company: UUID, stand_in: Any) -> None:
    options = stand_in(digital_mailbox_send, "invoice_mailbox_options", [{"provider": "kivra"}])
    stand_in(digital_mailbox_send, "list_invoice_mailbox_dispatches", [{"id": "d-1"}])
    res = await client.get(MAILBOX)
    assert (res.status_code, res.headers["cache-control"]) == (200, "private, no-store")
    assert res.json() == {"data": {"options": [{"provider": "kivra"}], "dispatches": [{"id": "d-1"}]}}
    assert options.calls == [((company, "inv-1"), {})]
    options.answer = None
    res = await client.get(MAILBOX)
    assert (res.status_code, code(res)) == (404, "INVOICE_NOT_FOUND")

  @pytest.mark.parametrize("content", ["{}", '{"provider": "fax"}', "not json", ""])
  async def test_returns_400_for_a_missing_or_unknown_provider(self, client: httpx.AsyncClient, send: Recorded, content: str) -> None:
    res = await client.post(f"{MAILBOX}/send", content=content)
    assert (res.status_code, res.json()["error"]["details"]) == (400, {"field": "provider"})
    assert send.calls == []

  async def test_returns_404_for_an_invoice_outside_the_company(self, client: httpx.AsyncClient, send: Recorded) -> None:
    send.answer = {"ok": False, "code": "INVOICE_NOT_FOUND"}
    assert (await client.post(f"{MAILBOX}/send", json={"provider": "kivra"})).status_code == 404

  async def test_maps_an_unreachable_recipient_to_its_422_envelope(self, client: httpx.AsyncClient, send: Recorded) -> None:
    send.answer = {"ok": False, "code": "DIGITAL_MAILBOX_RECIPIENT_NOT_REACHABLE", "details": {"recipient_kind": "company"}}
    res = await client.post(f"{MAILBOX}/send", json={"provider": "billo"})
    assert (res.status_code, code(res)) == (422, "DIGITAL_MAILBOX_RECIPIENT_NOT_REACHABLE")
    assert res.json()["error"]["details"] == {"recipient_kind": "company"}

  async def test_answers_sending_that_waits_for_approval_with_that_states_sentence_in_both_languages_and_its_next_step(
    self, client: httpx.AsyncClient, send: Recorded
  ) -> None:
    send.answer = {
      "ok": False,
      "code": "DIGITAL_MAILBOX_SENDING_NOT_ACTIVE",
      "details": {"state": "pending"},
      "messageSv": "Utskick via Kivra är påslaget men väntar.",
      "messageEn": "Sending through Kivra is switched on and waits.",
      "remediation": {"description": "Nothing to do but wait."},
    }
    res = await client.post(f"{MAILBOX}/send", json={"provider": "kivra"})
    error = res.json()["error"]
    assert (res.status_code, error["code"], error["details"]) == (409, "DIGITAL_MAILBOX_SENDING_NOT_ACTIVE", {"state": "pending"})
    assert (error["message"], error["message_en"]) == (send.answer["messageSv"], send.answer["messageEn"])
    assert error["remediation"]["description"] == "Nothing to do but wait."

  async def test_answers_the_engines_own_refusal_as_it_is(self, client: httpx.AsyncClient, send: Recorded) -> None:
    send.answer = {"ok": False, "code": "DIGITAL_MAILBOX_SEND_FAILED", "bookingError": AccountsNotInChartError(["3041"])}
    res = await client.post(f"{MAILBOX}/send", json={"provider": "kivra"})
    assert (400 <= res.status_code < 500, code(res)) == (True, "ACCOUNTS_NOT_IN_CHART")

  async def test_sends_and_answers_the_dispatch(self, client: httpx.AsyncClient, company: UUID, user: User, send: Recorded) -> None:
    data = {"dispatch_id": "d-1", "provider": "kivra", "provider_ref": "c-1", "recipient_kind": "company", "issued": True, "journal_entry_id": "je-1"}
    send.answer = {"ok": True, "data": data}
    res = await client.post(f"{MAILBOX}/send", json={"provider": "kivra"})
    assert (res.status_code, res.json(), res.headers["cache-control"]) == (200, {"data": data}, "private, no-store")
    assert send.calls == [((company, user.id, "inv-1", "kivra"), {})]
