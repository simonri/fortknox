"""Ports of src/app/api/invoices/[id]/collection/{,forwards,possible-payments}/__tests__/route.test.ts. The TS ran them over an
in-memory database with the real collections library; here the routes run over it patched, on real
invoices. The cases whose expected values the library decides run over the real one (test_collections_case_actions.py TestTheRoutes),
or are still owed by its chunks (invoicing.api.17 and .18): docs/port/FOLLOWUPS.md
"route scenarios owed" names them."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.invoices import (
  case_endpoints,
  collection_forwarding,
  collections,
  collections_bank_sweep,
  collections_case,
  collections_case_actions,
  collections_case_routes,
  invoice_collection,
)
from api.models.user import User
from api.tests.invoicing.conftest import insert_customer, insert_invoice, set_role
from api.tests.invoicing.test_collections_routes import Recorded, code
from api.tests.invoicing.test_collections_routes import env as env
from api.tests.invoicing.test_collections_routes import stand_in as stand_in
from api.tests.ledger.conftest import anonymous
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

OPEN_BODY = {"start_step": "collection", "expected_remaining": 1250, "bank_attested": True}
FEATURES = {"startSteps": ["reminder", "collection"], "withdrawFreeDays": 14}
PROVIDER = {"portalUrl": "https://portal.test", "feeSummarySv": "Avgift", "features": FEATURES}
READY = {
  "start": "ready",
  "enabled": True,
  "pilot": True,
  "capability": True,
  "sandbox": False,
  "obligations": False,
  "displayName": "Acme Inkasso",
  "markUrl": None,
  "provider": PROVIDER,
  "connection": {"state": "active", "ladderMode": "off"},
}
HIDDEN = {**READY, "start": "hidden", "enabled": False, "displayName": None, "provider": None, "connection": None}
ROW = {"ladder_days_after_due": 10, "default_start_step": "reminder", "reminder_fee_terms_since": date(2026, 1, 1)}
CASE = {"id": "case-1", "isOpen": True, "stage": "registered", "openedAt": "2026-10-01T08:00:00.000Z"}


@pytest_asyncio.fixture
async def invoice_id(session: AsyncSession, company: UUID, user: User) -> str:
  customer = await insert_customer(session, company, user.id)
  invoice = await insert_invoice(session, company, user.id, customer_id=customer, status="overdue", invoice_number="1001", invoice_date=date(2026, 5, 1))
  return str(invoice)


class World:
  """The library behind the routes, patched."""

  def __init__(self, stand_in: Any) -> None:
    self.availability: Recorded = stand_in(collections, "get_collections_availability", READY)
    self.connection: Recorded = stand_in(collections, "load_live_connection", ROW)
    self.case: Recorded = stand_in(invoice_collection, "load_invoice_case", None)
    self.readiness: Recorded = stand_in(invoice_collection, "load_invoice_readiness", {"eligible": True})
    self.escalation: Recorded = stand_in(invoice_collection, "load_case_escalation_check", {"remaining": 1250})
    self.deps: Recorded = stand_in(collections_case_routes, "web_case_service_deps", "deps")
    self.open: Recorded = stand_in(collections_case_actions, "hand_over_invoice", {"ok": True, "case": {"id": "case-1"}, "registered": False})
    self.act: Recorded = stand_in(collections_case_actions, "run_case_action", {"ok": True, "case": {"id": "case-1"}})
    self.events: Recorded = stand_in(collections_case, "load_case_events", ["event"])
    self.forward: Recorded = stand_in(collection_forwarding, "act_on_forward_issue", {"ok": True})
    self.dismiss: Recorded = stand_in(collections_bank_sweep, "dismiss_possible_payment", {"ok": True})


@pytest.fixture
def world(stand_in: Any, monkeypatch: pytest.MonkeyPatch) -> World:
  monkeypatch.setattr(collections_case, "case_view", lambda row, events: {"id": row["id"], "events": events})

  async def refuse(refusal: dict[str, Any], _ctx: Any) -> JSONResponse:
    return JSONResponse({"error": {"code": refusal["code"]}}, refusal["status"])

  monkeypatch.setattr(collections_case_routes, "case_refusal_response", refuse)
  return World(stand_in)


def post_bodies() -> list[tuple[str, dict[str, Any]]]:
  return [
    ("", OPEN_BODY),
    ("/actions", {"action": "pause"}),
    ("/forwards", {"forward_id": str(uuid4()), "action": "retry"}),
    ("/possible-payments", {"hit_id": str(uuid4()), "action": "dismiss"}),
  ]


class TestTheDoor:
  async def test_answers_401_without_a_session(self, app: FastAPI, invoice_id: str) -> None:
    assert (await anonymous(app, "GET", f"/invoices/{invoice_id}/collection")).status_code == 401
    for path, body in post_bodies():
      assert (await anonymous(app, "POST", f"/invoices/{invoice_id}/collection{path}", json=body)).status_code == 401

  async def test_refuses_a_viewer_the_writes(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, invoice_id: str, world: World
  ) -> None:
    await set_role(session, company, user.id, "viewer")
    for path, body in post_bodies():
      assert (await client.post(f"/invoices/{invoice_id}/collection{path}", json=body)).status_code == 403
    assert (world.open.calls, world.act.calls, world.forward.calls, world.dismiss.calls) == ([], [], [], [])

  @pytest.mark.parametrize(
    ("path", "body"),
    [
      ("", {"expected_remaining": "x"}),
      ("", {**OPEN_BODY, "dismissed_transaction_ids": ["nope"]}),
      ("", {**OPEN_BODY, "expected_remaining": -1}),
      ("/actions", {"action": "escalate"}),
      ("/actions", {"action": "pause", "until": "1 nov"}),
      ("/actions", {"action": "pause", "until": "2026-02-30"}),
      ("/forwards", {"forward_id": "x", "action": "retry"}),
      ("/forwards", {"forward_id": str(uuid4()), "action": "send"}),
      ("/possible-payments", {"hit_id": "x", "action": "dismiss"}),
      ("/possible-payments", {"hit_id": str(uuid4()), "action": "book"}),
    ],
  )
  async def test_answers_400_for_a_bad_body(self, client: httpx.AsyncClient, invoice_id: str, world: World, path: str, body: Any) -> None:
    assert (await client.post(f"/invoices/{invoice_id}/collection{path}", json=body)).status_code == 400

  async def test_answers_400_for_a_bad_id(self, client: httpx.AsyncClient, world: World) -> None:
    assert (await client.get("/invoices/not-a-uuid/collection")).status_code == 400
    for path, body in post_bodies():
      assert (await client.post(f"/invoices/not-a-uuid/collection{path}", json=body)).status_code == 400

  async def test_answers_404_for_an_invoice_the_company_does_not_have(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, other_user: User, world: World
  ) -> None:
    other = await make_company(session, other_user)
    foreign = await insert_invoice(session, other, other_user.id)
    for url in (f"/invoices/{foreign}/collection", f"/invoices/{uuid4()}/collection"):
      for res in (await client.get(url), await client.post(url, json=OPEN_BODY)):
        assert (res.status_code, code(res)) == (404, "INVOICE_NOT_FOUND")
    assert world.open.calls == []


class TestReadTheCase:
  async def read(self, client: httpx.AsyncClient, invoice_id: str, query: str = "") -> Any:
    res = await client.get(f"/invoices/{invoice_id}/collection{query}")
    assert (res.status_code, res.headers["cache-control"]) == (200, "no-store")
    return res.json()["data"]

  async def test_answers_hidden_and_no_case_while_collections_is_dark(self, client: httpx.AsyncClient, invoice_id: str, world: World) -> None:
    world.availability.answer = HIDDEN
    data = await self.read(client, invoice_id, "?readiness=1")
    assert (data["availability"]["start"], data["availability"]["connection"], data["availability"]["withdrawFreeDays"]) == ("hidden", None, None)
    assert (data["case"], data["readiness"], data["escalation"], data["withdrawFee"]) == (None, None, None, None)
    assert (world.connection.calls, world.readiness.calls) == ([], [])

  @pytest.mark.parametrize("terms_since", [None, date(2026, 5, 2)])
  async def test_names_the_inkassokrav_as_the_first_step_when_no_reminder_fee_was_agreed_for_the_invoice(
    self, client: httpx.AsyncClient, invoice_id: str, world: World, terms_since: date | None
  ) -> None:
    world.connection.answer = {**ROW, "reminder_fee_terms_since": terms_since}
    data = await self.read(client, invoice_id)
    assert data["availability"]["connection"]["defaultStartStep"] == "collection"
    assert data["readiness"] is None

  @pytest.mark.parametrize(
    ("provider", "expected"),
    [({**PROVIDER, "features": {**FEATURES, "startSteps": []}}, "reminder"), ({**PROVIDER, "features": {}}, "collection"), (None, "collection")],
  )
  async def test_keeps_the_companys_default_step_when_the_provider_offers_none_and_assumes_both_only_when_it_does_not_say(
    self, client: httpx.AsyncClient, invoice_id: str, world: World, provider: Any, expected: str
  ) -> None:
    world.availability.answer = {**READY, "provider": provider}
    world.connection.answer = {**ROW, "reminder_fee_terms_since": None}
    assert (await self.read(client, invoice_id))["availability"]["connection"]["defaultStartStep"] == expected

  async def test_answers_the_dialog_checklist_once_the_company_can_hand_over(
    self, client: httpx.AsyncClient, company: UUID, user: User, invoice_id: str, world: World
  ) -> None:
    row = str(uuid4())
    data = await self.read(client, invoice_id, f"?readiness=1&dismissed={row},nope")
    assert data["availability"] == {
      "start": "ready",
      "enabled": True,
      "capability": True,
      "sandbox": False,
      "obligations": False,
      "displayName": "Acme Inkasso",
      "markUrl": None,
      "portalUrl": "https://portal.test",
      "feeSummarySv": "Avgift",
      "withdrawFreeDays": 14,
      "connection": {"state": "active", "ladderMode": "off", "ladderDaysAfterDue": 10, "defaultStartStep": "reminder"},
    }
    assert (data["readiness"], data["escalation"]) == ({"eligible": True}, None)
    assert world.readiness.calls == [((company, invoice_id, [row]), {"user_id": user.id})]
    assert world.case.calls == [((company, invoice_id), {"refresh": True})]

  async def test_shows_the_withdrawal_fee_once_the_free_days_have_passed(self, client: httpx.AsyncClient, invoice_id: str, world: World) -> None:
    for days, may_apply in ((30, True), (1, False)):
      world.case.answer = {**CASE, "openedAt": (datetime.now(UTC) - timedelta(days=days)).isoformat()}
      fee = (await self.read(client, invoice_id))["withdrawFee"]
      assert (fee["mayApply"], fee["freeDays"]) == (may_apply, 14)
    world.case.answer = {**CASE, "isOpen": False}
    assert (await self.read(client, invoice_id))["withdrawFee"] is None

  async def test_checks_an_approval_when_the_dialog_opens_on_an_open_case(
    self, client: httpx.AsyncClient, company: UUID, invoice_id: str, world: World
  ) -> None:
    world.availability.answer = {**READY, "start": "hidden"}
    world.case.answer = CASE
    assert (await self.read(client, invoice_id))["escalation"] is None
    data = await self.read(client, invoice_id, "?readiness=1")
    assert (data["readiness"], data["escalation"], data["case"]) == (None, {"remaining": 1250}, CASE)
    assert world.escalation.calls == [((company, invoice_id, []), {})]

  async def test_a_case_that_was_only_delivered_is_handed_over_like_a_new_one(self, client: httpx.AsyncClient, invoice_id: str, world: World) -> None:
    world.case.answer = {**CASE, "stage": "invoice_sent"}
    data = await self.read(client, invoice_id, "?readiness=1")
    assert (data["readiness"], data["escalation"]) == ({"eligible": True}, None)


class TestHandOver:
  async def test_hands_the_invoice_over_and_answers_the_case(self, client: httpx.AsyncClient, invoice_id: str, world: World) -> None:
    res = await client.post(f"/invoices/{invoice_id}/collection", json=OPEN_BODY)
    assert (res.status_code, res.json()) == (200, {"data": {"case": {"id": "case-1", "events": ["event"]}, "registered": False}})
    assert world.events.calls == [(("case-1",), {})]
    params = world.open.calls[0][0][0]
    assert params == {
      "invoiceId": invoice_id,
      "startStep": "collection",
      "expectedRemaining": Decimal("1250"),
      "attestations": {"bank": True, "delivery": None, "imported": None, "response": None},
      "dismissedTransactionIds": None,
    }
    world.open.answer = {"ok": True, "case": {"id": "case-1"}}
    assert (await client.post(f"/invoices/{invoice_id}/collection", json=OPEN_BODY)).json()["data"]["registered"] is True

  @pytest.mark.parametrize(("refusal", "status"), [("COLLECTIONS_DISABLED", 503), ("CAPABILITY_REQUIRED", 403), ("COLLECTION_REMAINING_CHANGED", 409)])
  async def test_answers_the_refusal(self, client: httpx.AsyncClient, invoice_id: str, world: World, refusal: str, status: int) -> None:
    world.open.answer = {"ok": False, "code": refusal, "status": status}
    res = await client.post(f"/invoices/{invoice_id}/collection", json=OPEN_BODY)
    assert (res.status_code, code(res)) == (status, refusal)
    assert world.events.calls == []


class TestActions:
  async def test_takes_an_action_and_answers_the_case(self, client: httpx.AsyncClient, invoice_id: str, world: World) -> None:
    body = {"action": "pause", "until": "2026-12-31", "message": None}
    res = await client.post(f"/invoices/{invoice_id}/collection/actions", json=body)
    assert (res.status_code, res.json()) == (200, {"data": {"case": {"id": "case-1", "events": ["event"]}}})
    assert world.act.calls[0][0][0] == {
      "invoiceId": invoice_id,
      "action": "pause",
      "step": None,
      "message": None,
      "until": "2026-12-31",
      "attestations": {"bank": None},
      "dismissedTransactionIds": None,
      "feeAcknowledged": None,
    }

  async def test_passes_the_confirmed_withdrawal_fee_on(self, client: httpx.AsyncClient, invoice_id: str, world: World) -> None:
    await client.post(f"/invoices/{invoice_id}/collection/actions", json={"action": "withdraw", "fee_acknowledged": True})
    assert world.act.calls[0][0][0]["feeAcknowledged"] is True

  @pytest.mark.parametrize(
    ("refusal", "status"),
    [
      ("COLLECTION_CASE_NOT_FOUND", 404),
      ("CONNECTOR_COLLECTIONS_ACTION_UNAVAILABLE", 409),
      ("COLLECTION_WITHDRAW_FEE_UNACKNOWLEDGED", 409),
      ("COLLECTION_REGISTER_PAYMENT", 409),
    ],
  )
  async def test_answers_the_refusal(self, client: httpx.AsyncClient, invoice_id: str, world: World, refusal: str, status: int) -> None:
    world.act.answer = {"ok": False, "code": refusal, "status": status}
    res = await client.post(f"/invoices/{invoice_id}/collection/actions", json={"action": "already_paid"})
    assert (res.status_code, code(res)) == (status, refusal)


class TestForwards:
  async def test_retries_a_failed_report_and_answers_the_case_with_what_is_left(
    self, client: httpx.AsyncClient, company: UUID, user: User, invoice_id: str, world: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    drained: list[UUID] = []
    monkeypatch.setattr(case_endpoints, "schedule_collection_forward_drain", drained.append)
    world.case.answer = CASE
    forward = str(uuid4())
    url = f"/invoices/{invoice_id}/collection/forwards"
    res = await client.post(url, json={"forward_id": forward, "action": "retry"})
    assert (res.status_code, res.json()) == (200, {"data": {"case": CASE}})
    assert drained == [company]
    asked = {"company_id": company, "invoice_id": invoice_id, "forward_id": forward, "user_id": user.id}
    assert world.forward.calls == [((), {**asked, "action": "retry"})]
    assert world.case.calls == [((company, invoice_id), {"refresh": False})]
    assert (await client.post(url, json={"forward_id": forward, "action": "resolve"})).status_code == 200
    assert drained == [company]

  @pytest.mark.parametrize(("refusal", "status"), [("COLLECTION_FORWARD_NOT_FOUND", 404), ("COLLECTION_FORWARD_NOT_ACTIONABLE", 409)])
  async def test_answers_404_and_409_for_the_refusals(self, client: httpx.AsyncClient, invoice_id: str, world: World, refusal: str, status: int) -> None:
    world.forward.answer = {"ok": False, "code": refusal}
    res = await client.post(f"/invoices/{invoice_id}/collection/forwards", json={"forward_id": str(uuid4()), "action": "resolve"})
    assert (res.status_code, code(res)) == (status, refusal)


class TestPossiblePayments:
  async def test_dismisses_the_possible_payment_and_answers_the_case(
    self, client: httpx.AsyncClient, company: UUID, user: User, invoice_id: str, world: World
  ) -> None:
    world.case.answer = CASE
    hit = str(uuid4())
    res = await client.post(f"/invoices/{invoice_id}/collection/possible-payments", json={"hit_id": hit, "action": "dismiss"})
    assert (res.status_code, res.json()) == (200, {"data": {"case": CASE}})
    assert world.dismiss.calls == [((), {"company_id": company, "invoice_id": invoice_id, "hit_id": hit, "user_id": user.id})]

  @pytest.mark.parametrize(("refusal", "status"), [("COLLECTION_POSSIBLE_PAYMENT_NOT_FOUND", 404), ("COLLECTION_POSSIBLE_PAYMENT_NOT_ACTIONABLE", 409)])
  async def test_answers_404_and_409_for_the_refusals(self, client: httpx.AsyncClient, invoice_id: str, world: World, refusal: str, status: int) -> None:
    world.dismiss.answer = {"ok": False, "code": refusal}
    res = await client.post(f"/invoices/{invoice_id}/collection/possible-payments", json={"hit_id": str(uuid4()), "action": "dismiss"})
    assert (res.status_code, code(res)) == (status, refusal)
