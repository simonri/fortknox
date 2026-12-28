"""Port of src/lib/collections/__tests__/case-actions.test.ts, over the real database and the fake provider, and the cases of
src/app/api/invoices/[id]/collection/__tests__/route.test.ts these services decide: the routes over the real library."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.events.bus import event_bus
from api.invoices import collections, collections_availability, collections_open_case, collections_service_deps
from api.invoices.collections_case import load_open_case_for_invoice
from api.invoices.collections_case_actions import hand_over_invoice, run_case_action
from api.invoices.collections_rows import Row
from api.models.user import User
from api.tests.invoicing.collections_world import ENV_OFF, ENV_ON, INVOICE_NUMBER, OPENED_AT, CaseWorld, create_case_world, handover_document, retryable_error
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> CaseWorld:
  return await create_case_world(session, company, user.id)


@pytest.fixture(autouse=True)
def _document(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(collections_open_case, "resolve_handover_document", handover_document)


@pytest.fixture
def updates(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str | None, str]]:
  """(event, stage, close reason, user) of the case events emitted."""
  heard: list[tuple[str, str, str | None, str]] = []
  emit = event_bus.emit

  async def listen(event: Any, *, session: Any) -> None:
    if event.type in ("collection.case_updated", "collection.case_closed"):
      heard.append((event.type, event.payload.stage, event.payload.close_reason, str(event.payload.user_id)))
    await emit(event, session=session)

  monkeypatch.setattr(event_bus, "emit", listen)
  return heard


async def act(world: CaseWorld, action: str, deps: dict[str, Any] | None = None, **params: Any) -> dict[str, Any]:
  return await run_case_action(world.deps(**(deps or {})), {"invoiceId": world.invoice, "action": action, **params})


def refused(outcome: dict[str, Any]) -> tuple[str, int]:
  assert outcome["ok"] is False
  return outcome["code"], outcome["status"]


def taken(outcome: dict[str, Any]) -> Row:
  assert outcome["ok"] is True, outcome
  return outcome["case"]  # type: ignore[no-any-return]


async def pay_part(world: CaseWorld) -> None:
  await world.set("invoices", world.invoice, status="partially_paid", paid_amount=Decimal(250), remaining_amount=Decimal(1000))


class TestRunCaseAction:
  async def test_pauses_a_case_even_with_every_start_gate_closed(self, world: CaseWorld, updates: list[Any]) -> None:
    """Serving an open case is an obligation."""
    await world.case_after(2)
    outcome = await act(world, "pause", {"env": ENV_OFF, "facts": world.facts(capability=False)}, until="2026-10-16")
    assert taken(outcome)["stage"] == "paused"
    [sent] = world.adapter.sent("case_action")
    assert (sent["action"], sent["until"], sent["step"], sent["message"]) == ("pause", "2026-10-16", None, None)
    [trail] = await world.events("user_action")
    assert (trail["label"], trail["actor_user_id"], trail["raw"]["channel"]) == ("pause", str(world.user), "web")
    assert ("collection.case_updated", "paused", None, str(world.user)) in updates

  async def test_refuses_an_approval_while_the_start_gates_are_closed(self, world: CaseWorld) -> None:
    await world.case_after(6)
    assert refused(await act(world, "approve_step", {"env": ENV_OFF})) == ("COLLECTIONS_DISABLED", 503)

  async def test_refuses_an_action_the_case_does_not_offer(self, world: CaseWorld) -> None:
    await world.case_after(2)
    outcome = await act(world, "approve_legal_action")
    assert refused(outcome)[0] == "CONNECTOR_COLLECTIONS_ACTION_UNAVAILABLE"
    assert outcome["details"] == {"action": "approve_legal_action", "stage": "reminder"}
    assert world.adapter.sent("case_action") == []

  async def test_needs_a_written_reason_for_a_dispute(self, world: CaseWorld) -> None:
    await world.case_after(2)
    assert refused(await act(world, "dispute", message="nej")) == ("COLLECTION_ACTION_MESSAGE_REQUIRED", 400)
    assert taken(await act(world, "dispute", message="Ej levererad"[:10]))["stage"] == "paused"
    [trail] = await world.events("user_action")
    assert trail["raw"]["has_message"] is True

  async def test_checks_the_bank_before_approving_the_next_step_and_records_when(self, world: CaseWorld) -> None:
    row = await world.case_after(6)
    assert (row["stage"], row["decision_kind"]) == ("awaiting_decision", "approve_collection_notice")
    payment = await world.bank_row(description=f"Faktura {INVOICE_NUMBER}")
    outcome = await act(world, "approve_step")
    assert refused(outcome)[0] == "COLLECTION_BANK_CANDIDATES"
    assert outcome["details"]["candidates"] == [payment]
    assert world.adapter.sent("case_action") == []

    case = taken(await act(world, "approve_step", dismissedTransactionIds=[payment]))
    stored = await world.case(row["id"])
    assert case["stage"] == "collection"
    for checked_at in (case["last_bank_checked_at"], stored["last_bank_checked_at"]):
      assert datetime.fromisoformat(checked_at) == world.now
    [sent] = world.adapter.sent("case_action")
    assert (sent["action"], sent["idempotencyKey"]) == ("approve_step", f"{row['id']}:approve_step:0")

  async def test_asks_a_person_to_attest_an_unsynced_bank_before_an_escalation_and_refuses_an_agent(self, world: CaseWorld) -> None:
    await world.case_after(6)
    await world.set("bank_connections", world.bank, last_synced_at=datetime(2026, 10, 1, tzinfo=UTC))
    agent, attested = {"channel": "agent"}, {"attestations": {"bank": True}}
    assert refused(await act(world, "approve_step"))[0] == "COLLECTION_ATTESTATION_REQUIRED"
    assert refused(await act(world, "approve_step", agent))[0] == "COLLECTION_BANK_STALE"
    assert refused(await act(world, "approve_step", agent, **attested))[0] == "COLLECTION_ATTESTATION_WEB_ONLY"
    assert taken(await act(world, "approve_step", **attested))["stage"] == "collection"

  async def test_gives_each_decision_its_own_key_and_repeats_the_key_of_a_failed_one(self, world: CaseWorld) -> None:
    row = await world.case_after(2)
    world.adapter.failures.append(retryable_error())
    assert refused(await act(world, "pause")) == ("CONNECTOR_UNREACHABLE", 503)
    taken(await act(world, "pause"))
    taken(await act(world, "resume"))
    assert [s["idempotencyKey"] for s in world.adapter.sent("case_action")] == [f"{row['id']}:{k}" for k in ("pause:0", "pause:0", "resume:1")]

  async def test_withdraws_and_leaves_the_invoice_status_alone(self, world: CaseWorld, updates: list[Any]) -> None:
    row = await world.case_after(2)
    case = taken(await act(world, "withdraw"))
    assert (case["is_open"], case["close_reason"], case["actions"]) == (False, "withdrawn", [])
    assert (await world.case(row["id"]))["closed_at"] is not None
    assert (await world.invoice_status()) == "sent"
    assert ("collection.case_closed", "closed_other", "withdrawn", str(world.user)) in updates
    # Nothing open any more.
    assert refused(await act(world, "pause")) == ("COLLECTION_CASE_NOT_FOUND", 404)

  async def test_withdraws_free_of_charge_within_the_free_days_and_after_them_once_the_person_confirms_the_fee(self, world: CaseWorld) -> None:
    await world.case_after(6)
    world.now = OPENED_AT + timedelta(days=15)
    outcome = await act(world, "withdraw")
    assert refused(outcome) == ("COLLECTION_WITHDRAW_FEE_UNACKNOWLEDGED", 409)
    assert outcome["details"]["free_days"] == 14
    assert datetime.fromisoformat(outcome["details"]["free_until"]) == datetime(2026, 10, 20, 8, tzinfo=UTC)
    assert world.adapter.sent("case_action") == []

    case = taken(await act(world, "withdraw", feeAcknowledged=True))
    assert (case["is_open"], case["close_reason"]) == (False, "withdrawn")
    [trail] = await world.events("user_action")
    assert (trail["label"], trail["raw"]["withdraw_fee_may_apply"], trail["raw"]["withdraw_fee_acknowledged"]) == ("withdraw", True, True)

  async def test_pauses_until_a_date_after_today_and_at_most_14_days_ahead(self, world: CaseWorld) -> None:
    await world.case_after(2)
    for until in ("2026-10-06", "2026-10-01", "2026-10-21"):
      outcome = await act(world, "pause", until=until)
      assert refused(outcome) == ("COLLECTION_PAUSE_UNTIL_INVALID", 400)
      assert outcome["details"] == {"after": "2026-10-06", "latest": "2026-10-20"}
    assert world.adapter.sent("case_action") == []
    taken(await act(world, "pause", until="2026-10-20"))
    assert [s["until"] for s in world.adapter.sent("case_action")] == ["2026-10-20"]

  async def test_never_sends_the_customer_has_paid(self, world: CaseWorld) -> None:
    """The payment is booked instead, or the claim contested."""
    row = await world.case_after(2)
    actions = ["already_paid", "confirm_not_paid"]
    await world.set("collection_cases", row["id"], stage="awaiting_decision", decision_kind="debtor_says_paid", actions=actions)
    outcome = await act(world, "already_paid")
    assert refused(outcome) == ("COLLECTION_REGISTER_PAYMENT", 409)
    assert outcome["details"] == {"invoice_id": world.invoice}
    assert refused(await act(world, "confirm_not_paid", message="kort"))[0] == "COLLECTION_ACTION_MESSAGE_REQUIRED"
    # "It is not paid" is an escalation: the books and the bank are checked first.
    await world.set("invoices", world.invoice, status="paid", paid_amount=Decimal(1250), remaining_amount=Decimal(0))
    outcome = await act(world, "confirm_not_paid", message="Ingen betalning syns i banken.")
    assert refused(outcome)[0] == "COLLECTION_NOT_ELIGIBLE"
    assert [b["code"] for b in outcome["details"]["blocks"]] == ["elig_paid"]
    assert world.adapter.sent("case_action") == []

  async def test_does_not_escalate_while_the_books_hold_a_payment_the_provider_has_not_heard_of(self, world: CaseWorld) -> None:
    await world.case_after(6)
    await pay_part(world)
    outcome = await act(world, "approve_step")
    assert refused(outcome)[0] == "COLLECTION_PAYMENT_NOT_REPORTED"
    assert outcome["details"] == {"remaining": 1000, "provider_outstanding": 1250}
    assert world.adapter.sent("case_action") == []
    # Pausing and withdrawing still work: they are obligations.
    taken(await act(world, "pause"))

  async def test_takes_not_a_payment_of_this_invoice_from_a_person_in_the_web_ui_only(self, world: CaseWorld) -> None:
    await world.case_after(6)
    outcome = await act(world, "approve_step", {"channel": "agent"}, dismissedTransactionIds=[str(uuid4())])
    assert refused(outcome) == ("COLLECTION_ATTESTATION_WEB_ONLY", 403)
    assert world.adapter.sent("case_action") == []

  async def test_reads_the_oresavrundning_as_no_payment(self, session: AsyncSession, company: UUID, user: User) -> None:
    """An invoice rounded up to the krona escalates."""
    amounts = {"subtotal": Decimal("999.68"), "vat_amount": Decimal("249.92"), "total": Decimal("1249.6"), "remaining_amount": Decimal("1249.6")}
    world = await create_case_world(session, company, user.id, **amounts)
    row = await world.case_after(6)
    assert row["claim_amount"] == 1250
    assert taken(await act(world, "approve_step"))["stage"] == "collection"

  async def test_takes_start_only_through_the_handover_which_runs_the_full_handover_checklist_first(self, world: CaseWorld) -> None:
    watched = await world.delivered_claim()
    world.now += timedelta(minutes=2)
    handover = {"invoiceId": world.invoice, "expectedRemaining": 1250, "startStep": "reminder"}
    # An invoice the handover refuses: a currency the provider does not take.
    await world.set("invoices", world.invoice, currency="EUR")
    for channel in ("web", "agent"):
      outcome = await act(world, "start", {"channel": channel}, step="reminder")
      assert refused(outcome) == ("COLLECTION_START_VIA_HANDOVER", 409)
      assert outcome["details"] == {"invoice_id": world.invoice}
    assert refused(await hand_over_invoice(world.deps(), handover))[0] == "COLLECTION_NOT_ELIGIBLE"
    assert world.adapter.calls == []

    await world.set("invoices", world.invoice, currency="SEK")
    case = taken(await hand_over_invoice(world.deps(), handover))
    assert (case["id"], case["stage"]) == (watched["id"], "reminder")
    assert [(name, call["action"], call["step"]) for name, call in world.adapter.calls] == [("case_action", "start", "reminder")]


class TestTheRoutes:
  """POST /invoices/{id}/collection and .../actions, on the wall clock, with a company that pays for collections."""

  @pytest_asyncio.fixture(autouse=True)
  async def switched_on(self, world: CaseWorld, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    async def paid(*_: Any) -> bool:
      return True

    world.now = datetime.now(UTC)
    await world.set("bank_connections", world.bank, last_synced_at=world.now - timedelta(hours=1))
    monkeypatch.setattr(collections, "read_collections_env", lambda: {**ENV_ON, "pilot": frozenset({str(company)})})
    monkeypatch.setattr(collections_availability.capabilities, "has_capability", paid)
    monkeypatch.setattr(collections_service_deps, "collections_adapter_for", lambda _route: world.adapter)

  @staticmethod
  async def open(client: httpx.AsyncClient, world: CaseWorld, expected_remaining: int = 1250) -> httpx.Response:
    return await client.post(f"/invoices/{world.invoice}/collection", json={"start_step": "reminder", "expected_remaining": expected_remaining})

  @staticmethod
  async def action(client: httpx.AsyncClient, world: CaseWorld, **body: Any) -> httpx.Response:
    return await client.post(f"/invoices/{world.invoice}/collection/actions", json=body)

  @staticmethod
  async def read(client: httpx.AsyncClient, world: CaseWorld, query: str = "") -> dict[str, Any]:
    res = await client.get(f"/invoices/{world.invoice}/collection{query}")
    assert res.status_code == 200, res.text
    return res.json()["data"]  # type: ignore[no-any-return]

  async def test_answers_hidden_and_no_case_while_collections_is_dark(
    self, client: httpx.AsyncClient, world: CaseWorld, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(collections, "read_collections_env", lambda: ENV_OFF)
    data = await self.read(client, world, "?readiness=1")
    assert (data["availability"]["start"], data["case"], data["readiness"]) == ("hidden", None, None)

  async def test_answers_the_dialog_checklist_once_the_company_can_hand_over(self, client: httpx.AsyncClient, world: CaseWorld) -> None:
    data = await self.read(client, world, "?readiness=1")
    availability, readiness = data["availability"], data["readiness"]
    assert (availability["start"], availability["displayName"]) == ("ready", "Acme Inkasso")
    # The overdue banner names the company's configured first step.
    assert availability["connection"]["defaultStartStep"] == "reminder"
    assert (readiness["eligible"], readiness["deliveryAttestation"], readiness["watching"]) == (True, None, False)
    assert (readiness["claim"]["amount"], readiness["claim"]["remaining"]) == (1250, 1250)
    customer = readiness["customer"]
    assert (customer["kind"], customer["identity"], customer["missingAddress"]) == ("business", "not_needed", [])
    assert readiness["bankCheck"]["outcome"] == "pass"

  async def test_answers_the_customer_has_paid_with_the_payment_to_book_and_checks_an_approval_when_the_dialog_opens(
    self, client: httpx.AsyncClient, world: CaseWorld
  ) -> None:
    await self.open(client, world)
    case = await load_open_case_for_invoice(world.session, world.company, world.invoice)
    assert case is not None
    await world.set("collection_cases", case["id"], stage="awaiting_decision", decision_kind="debtor_says_paid", actions=["already_paid", "confirm_not_paid"])
    paid = await self.action(client, world, action="already_paid")
    assert (paid.status_code, paid.json()["error"]["code"]) == (409, "COLLECTION_REGISTER_PAYMENT")

    await world.set("collection_cases", case["id"], decision_kind="approve_collection_notice", actions=["approve_step", "pause", "withdraw"])
    data = await self.read(client, world, "?readiness=1")
    escalation = data["escalation"]
    assert data["readiness"] is None
    assert (escalation["remaining"], escalation["providerOutstanding"], escalation["refusal"]) == (1250, 1250, None)
    assert escalation["bankCheck"]["outcome"] == "pass"

  async def test_answers_503_while_collections_is_switched_off_and_hands_nothing_over(
    self, client: httpx.AsyncClient, world: CaseWorld, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(collections, "read_collections_env", lambda: ENV_OFF)
    res = await self.open(client, world)
    assert (res.status_code, res.json()["error"]["code"]) == (503, "COLLECTIONS_DISABLED")
    assert await load_open_case_for_invoice(world.session, world.company, world.invoice) is None
    assert world.adapter.calls == []

  async def test_answers_the_paywall_without_the_paid_capability(self, client: httpx.AsyncClient, world: CaseWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    async def unpaid(*_: Any) -> bool:
      return False

    monkeypatch.setattr(collections_availability.capabilities, "has_capability", unpaid)
    assert (await self.open(client, world)).status_code == 403

  async def test_hands_the_invoice_over_and_answers_the_case(self, client: httpx.AsyncClient, world: CaseWorld) -> None:
    res = await self.open(client, world)
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    case = data["case"]
    assert (data["registered"], case["invoiceId"], case["submissionStatus"], case["isOpen"]) == (True, world.invoice, "registered", True)
    assert "provider_case_ref" not in case
    assert "fake." not in json.dumps(data)

  async def test_answers_409_when_the_amount_still_owed_changed(self, client: httpx.AsyncClient, world: CaseWorld) -> None:
    res = await self.open(client, world, 1000)
    assert (res.status_code, res.json()["error"]["code"]) == (409, "COLLECTION_REMAINING_CHANGED")
    assert res.json()["error"]["details"] == {"remaining": 1250}

  async def test_takes_the_actions_the_case_offers_one_after_the_other_and_refuses_the_rest_with_409(self, client: httpx.AsyncClient, world: CaseWorld) -> None:
    await self.open(client, world)
    res = await self.action(client, world, action="approve_legal_action")
    assert (res.status_code, res.json()["error"]["code"]) == (409, "CONNECTOR_COLLECTIONS_ACTION_UNAVAILABLE")
    assert (await self.action(client, world, action="pause", message=None)).status_code == 200
    assert (await self.action(client, world, action="resume")).status_code == 200
    assert [e["label"] for e in await world.events("user_action")] == ["pause", "resume"]

  async def test_an_open_case_with_every_start_gate_closed_stays_readable_and_can_be_paused(
    self, client: httpx.AsyncClient, world: CaseWorld, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    assert (await self.open(client, world)).status_code == 200

    async def unpaid(*_: Any) -> bool:
      return False

    monkeypatch.setattr(collections, "read_collections_env", lambda: ENV_OFF)
    monkeypatch.setattr(collections_availability.capabilities, "has_capability", unpaid)
    case = (await self.read(client, world))["case"]
    assert case["stage"] == "registered"
    assert "pause" in case["actions"]

    res = await self.action(client, world, action="pause")
    assert (res.status_code, res.json()["data"]["case"]["stage"]) == (200, "paused")

  async def test_answers_404_without_an_open_case(self, client: httpx.AsyncClient, world: CaseWorld) -> None:
    res = await self.action(client, world, action="pause")
    assert (res.status_code, res.json()["error"]["code"]) == (404, "COLLECTION_CASE_NOT_FOUND")

  async def test_asks_for_the_fee_to_be_confirmed_before_withdrawing_after_the_free_days(self, client: httpx.AsyncClient, world: CaseWorld) -> None:
    await self.open(client, world)
    case = await load_open_case_for_invoice(world.session, world.company, world.invoice)
    assert case is not None
    await world.set("collection_cases", case["id"], opened_at=world.now - timedelta(days=20))
    fee = (await self.read(client, world))["withdrawFee"]
    assert (fee["mayApply"], fee["freeDays"]) == (True, 14)

    refused = await self.action(client, world, action="withdraw")
    error = refused.json()["error"]
    assert (refused.status_code, error["code"]) == (409, "COLLECTION_WITHDRAW_FEE_UNACKNOWLEDGED")
    assert "Acme Inkasso" in error["message"]
    assert (await world.case(case["id"]))["is_open"] is True

    res = await self.action(client, world, action="withdraw", fee_acknowledged=True)
    withdrawn = res.json()["data"]["case"]
    assert (res.status_code, withdrawn["isOpen"], withdrawn["closeReason"]) == (200, False, "withdrawn")
