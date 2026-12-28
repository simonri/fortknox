"""src/lib/collections/__tests__/fake-adapter.test.ts (invoicing.api.15). Seeded walks against Node:
tests/parity/invoicing/test_parity_collections_adapters.py."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from api.invoices.collections_adapters.fake import (
  FAKE_COLLECTION_FEE,
  CaseHandle,
  FakeCollectionsAdapter,
  FakeCollectionsStore,
  decode_fake_case_ref,
  encode_fake_case_ref,
)
from api.invoices.collections_errors import CollectionsError
from api.invoices.collections_port import CollectionsCallContext
from api.mcp.connect_collections_contract import CollectionsOperation, safe_parse_collections
from api.tests.invoicing.collections_fakes import CONNECT_FIXTURES

OPENED = datetime(2026, 10, 4, 8, tzinfo=UTC)
CTX = CollectionsCallContext("company-1", "fake-connection-company-1")
BEFORE = CollectionsCallContext("company-1", None)
OPEN = CONNECT_FIXTURES["openCase"]["request"]


class Fake:
  def __init__(self) -> None:
    self.now = OPENED
    self.adapter = FakeCollectionsAdapter(now=lambda: self.now, store=FakeCollectionsStore(), minute_ms=60_000)

  def at(self, *, minutes: float) -> None:
    self.now = OPENED + timedelta(minutes=minutes)

  async def open(self, **changes: Any) -> Any:
    return (await self.adapter.open_case(CTX, {**OPEN, **changes}))["case"]

  async def read(self, case: Any) -> Any:
    return await self.adapter.get_case(CTX, {"caseRef": case["caseRef"]})

  async def act(self, case: Any, key: str, action: str) -> Any:
    request = {"idempotencyKey": key, "caseRef": case["caseRef"], "action": action, "step": None, "message": None, "until": None}
    return await self.adapter.case_action(CTX, request)

  async def onboard(self) -> CollectionsCallContext:
    connection = await self.adapter.onboard(BEFORE, CONNECT_FIXTURES["onboard"]["request"])
    return CollectionsCallContext("company-1", connection["connectionHandle"])


@pytest.fixture
def fake() -> Fake:
  return Fake()


def fields(value: dict[str, Any], *names: str) -> tuple[Any, ...]:
  return tuple(value[name] for name in names)


def payment(case: Any, key: str, ref: str, amount: Any) -> dict[str, Any]:
  return {"idempotencyKey": key, "caseRef": case["caseRef"], "paymentRef": ref, "date": "2026-10-04", "amount": amount, "description": None}


def receipt(ref: str, ignored: int = 0) -> dict[str, Any]:
  return {"accepted": True, "providerRef": f"fake-payment-{ref}", "ignoredAmount": ignored}


@pytest.mark.asyncio
class TestDeterminism:
  async def test_answers_the_same_for_the_same_inputs_store_and_time_in_two_separate_stores(self) -> None:
    a, b = Fake(), Fake()
    case_a, case_b = await a.open(), await b.open()
    assert case_a == case_b
    a.at(minutes=7)
    b.at(minutes=7)
    assert await a.read(case_a) == await b.read(case_b)

  async def test_round_trips_the_case_handle_within_the_contract_length(self) -> None:
    handle = CaseHandle("collection", int(OPENED.timestamp() * 1000), Decimal("1250.5"), Decimal("999.99"), "x" * 64)
    ref = encode_fake_case_ref(handle)
    assert len(ref) <= 128
    assert decode_fake_case_ref(ref) == handle
    assert decode_fake_case_ref("not-a-fake-ref") is None

  async def test_answers_a_replayed_open_case_with_the_same_case(self, fake: Fake) -> None:
    first = await fake.adapter.open_case(CTX, OPEN)
    fake.at(minutes=3)
    replay = await fake.adapter.open_case(CTX, OPEN)
    assert replay["case"]["caseRef"] == first["case"]["caseRef"]
    assert replay["acceptedAt"] == first["acceptedAt"]

  async def test_refuses_a_request_the_contract_refuses_like_connect_would(self, fake: Fake) -> None:
    with pytest.raises(CollectionsError) as refused:
      await fake.open(invoice={**OPEN["invoice"], "claimRemaining": 0})
    assert refused.value.code == "CONNECTOR_REQUEST_INVALID"

  async def test_every_operation_answers_in_the_contract_shape(self, fake: Fake) -> None:
    def in_shape(operation: CollectionsOperation, answer: Any) -> bool:
      return safe_parse_collections(operation, "response", answer).success

    opened = await fake.adapter.open_case(CTX, OPEN)
    assert in_shape("openCase", opened)
    fake.at(minutes=30)
    assert in_shape("getCase", await fake.read(opened["case"]))
    assert in_shape("connection", await fake.adapter.connection(CTX))
    document = await fake.adapter.case_document(CTX, {"caseRef": opened["case"]["caseRef"], "documentRef": "letter-1"})
    assert in_shape("caseDocument", document)
    assert await fake.adapter.changes({"after": None}) == {"changes": [], "next": None}
    assert await fake.adapter.settlements(CTX, {"since": "2026-09-01"}) == []
    for read in (fake.adapter.settlement, fake.adapter.settlement_document, fake.adapter.mark_settlement_booked):
      with pytest.raises(CollectionsError) as missing:
        await read(CTX, {"settlementRef": "s-1"})
      assert missing.value.code == "COLLECTIONS_NOT_FOUND"


@pytest.mark.asyncio
class TestTimelineAndActions:
  async def test_walks_a_reminder_handover_to_a_waiting_collection_notice_then_approval_moves_it_to_collection(self, fake: Fake) -> None:
    opened = await fake.open()
    assert fields(opened, "stage", "isOpen", "outstandingPrincipal", "actions") == ("registered", True, 1000, ["pause", "withdraw"])

    fake.at(minutes=1)
    assert (await fake.read(opened))["stage"] == "reminder"

    fake.at(minutes=5)
    waiting = await fake.read(opened)
    assert fields(waiting, "stage", "decisionKind") == ("awaiting_decision", "approve_collection_notice")
    assert "approve_step" in waiting["actions"]

    approved = await fake.act(opened, "a-1", "approve_step")
    assert fields(approved, "stage", "decisionKind", "outstandingTotal") == ("collection", None, 1000 + FAKE_COLLECTION_FEE)
    # The approval is remembered on later reads.
    fake.at(minutes=60)
    assert (await fake.read(opened))["stage"] == "collection"

  async def test_pauses_and_resumes_back_to_the_waiting_decision(self, fake: Fake) -> None:
    opened = await fake.open()
    fake.at(minutes=6)
    assert fields(await fake.act(opened, "p-1", "pause"), "stage", "actions") == ("paused", ["resume", "withdraw"])
    assert fields(await fake.act(opened, "r-1", "resume"), "stage", "decisionKind") == ("awaiting_decision", "approve_collection_notice")

  async def test_withdraw_closes_the_case_for_good_and_an_action_the_stage_does_not_offer_is_refused(self, fake: Fake) -> None:
    opened = await fake.open()
    fake.at(minutes=2)
    withdrawn = await fake.act(opened, "w-1", "withdraw")
    assert fields(withdrawn, "stage", "isOpen", "closeReason", "actions", "outstandingPrincipal") == ("closed_other", False, "withdrawn", [], 0)
    with pytest.raises(CollectionsError) as refused:
      await fake.act(opened, "a-2", "approve_step")
    assert refused.value.code == "CONNECTOR_COLLECTIONS_ACTION_UNAVAILABLE"
    # A replay of the withdrawal under its own key is answered, not refused.
    assert (await fake.act(opened, "w-1", "withdraw"))["closeReason"] == "withdrawn"

  async def test_starts_a_collection_handover_at_the_collection_notice(self, fake: Fake) -> None:
    opened = await fake.open(idempotencyKey="case-c", startStep="collection")
    fake.at(minutes=1)
    assert (await fake.read(opened))["stage"] == "collection"


@pytest.mark.asyncio
class TestMoneyReportedToTheProvider:
  async def test_lowers_the_principal_acknowledges_the_payment_closes_when_paid_and_reopens_on_a_revert(self, fake: Fake) -> None:
    opened = await fake.open()
    fake.at(minutes=2)
    assert await fake.adapter.register_payment(CTX, payment(opened, "f-1", "pay-1", 400)) == receipt("pay-1")
    partial = await fake.read(opened)
    assert partial["outstandingPrincipal"] == 600
    assert partial["reportedPayments"] == [{"paymentRef": "pay-1", "amount": 400, "matchedAmount": 400, "date": "2026-10-04"}]

    fake.now += timedelta(seconds=1)
    assert await fake.adapter.register_payment(CTX, payment(opened, "f-2", "pay-2", 700)) == receipt("pay-2", 100)
    assert fields(await fake.read(opened), "stage", "closeReason", "isOpen") == ("closed_paid", "paid", False)

    fake.now += timedelta(seconds=1)
    await fake.adapter.revert_payment(CTX, payment(opened, "f-2:revert", "pay-2", 600))
    assert fields(await fake.read(opened), "stage", "isOpen", "outstandingPrincipal") == ("reminder", True, 600)

  async def test_closes_as_credited_when_credit_notes_cover_the_principal_and_a_replayed_report_counts_once(self, fake: Fake) -> None:
    opened = await fake.open()
    fake.at(minutes=2)
    note = {"idempotencyKey": "c-1", "caseRef": opened["caseRef"], "creditRef": "credit-1", "date": "2026-10-04", "amount": 500}
    await fake.adapter.register_credit_note(CTX, note)
    await fake.adapter.register_credit_note(CTX, note)
    assert (await fake.read(opened))["outstandingPrincipal"] == 500
    await fake.adapter.register_credit_note(CTX, {**note, "idempotencyKey": "c-2", "creditRef": "credit-2"})
    assert fields(await fake.read(opened), "stage", "closeReason") == ("closed_other", "credited")

  async def test_answers_a_replayed_payment_with_its_first_receipt_even_after_it_paid_the_case_off(self, fake: Fake) -> None:
    opened = await fake.open()
    fake.at(minutes=2)
    paid = payment(opened, "f-1", "pay-1", Decimal(1000))
    assert await fake.adapter.register_payment(CTX, paid) == receipt("pay-1")
    assert fields(await fake.read(opened), "stage", "isOpen") == ("closed_paid", False)

    fake.now += timedelta(seconds=1)
    assert await fake.adapter.register_payment(CTX, paid) == receipt("pay-1")
    assert len((await fake.read(opened))["reportedPayments"]) == 1


@pytest.mark.asyncio
class TestConnection:
  async def test_walks_not_started_awaiting_terms_awaiting_signature_then_active(self, fake: Fake) -> None:
    before = await fake.adapter.connection(BEFORE)
    assert fields(before, "state", "subStatus", "connectionHandle") == ("connecting", "not_started", None)

    onboarded = await fake.adapter.onboard(BEFORE, CONNECT_FIXTURES["onboard"]["request"])
    assert fields(onboarded, "state", "subStatus", "connectionHandle") == ("connecting", "awaiting_terms", "fake-connection-company-1")
    assert safe_parse_collections("onboard", "response", onboarded).success

    ctx = CollectionsCallContext("company-1", onboarded["connectionHandle"])
    accepted = await fake.adapter.accept_terms(ctx, CONNECT_FIXTURES["acceptTerms"]["request"])
    assert (accepted["subStatus"], accepted["terms"]["accepted"]) == ("awaiting_signature", True)
    assert await fake.adapter.start_signature(ctx, CONNECT_FIXTURES["startSignature"]["request"]) == {"signUrl": None, "signers": []}
    assert fields(await fake.adapter.connection(ctx), "state", "subStatus") == ("active", None)
    assert (await fake.adapter.disconnect(ctx, CONNECT_FIXTURES["disconnect"]["request"]))["state"] == "disconnected"
    assert (await fake.adapter.connection(ctx))["state"] == "disconnected"

  async def test_never_lets_a_status_read_skip_the_terms_or_the_signature(self, fake: Fake) -> None:
    ctx = await fake.onboard()
    waiting = await fake.adapter.connection(ctx)
    assert (*fields(waiting, "state", "subStatus"), waiting["terms"]["accepted"]) == ("connecting", "awaiting_terms", False)

    # A signature started before the terms were accepted activates nothing.
    await fake.adapter.start_signature(ctx, CONNECT_FIXTURES["startSignature"]["request"])
    assert fields(await fake.adapter.connection(ctx), "state", "subStatus") == ("connecting", "awaiting_terms")

    await fake.adapter.accept_terms(ctx, CONNECT_FIXTURES["acceptTerms"]["request"])
    assert fields(await fake.adapter.connection(ctx), "state", "subStatus") == ("connecting", "awaiting_signature")

    # A replayed onboard does not move the connection back.
    await fake.adapter.onboard(ctx, CONNECT_FIXTURES["onboard"]["request"])
    assert (await fake.adapter.connection(ctx))["subStatus"] == "awaiting_signature"

  async def test_starts_over_at_the_terms_when_a_cancelled_activation_is_onboarded_again(self, fake: Fake) -> None:
    ctx = await fake.onboard()
    await fake.adapter.cancel_onboarding(ctx, CONNECT_FIXTURES["cancelOnboarding"]["request"])
    assert (await fake.adapter.connection(ctx))["state"] == "disconnected"
    await fake.onboard()
    assert fields(await fake.adapter.connection(ctx), "state", "subStatus") == ("connecting", "awaiting_terms")

  async def test_reads_a_handle_this_process_has_not_seen_as_active(self, fake: Fake) -> None:
    connection = await fake.adapter.connection(CollectionsCallContext("company-1", "fake-connection-elsewhere"))
    assert connection["state"] == "active"
