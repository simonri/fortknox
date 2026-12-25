"""Port of src/lib/collections/__tests__/invoice-collection.test.ts, over the real database and the fake provider, with the page's
retry of a submitted handover and the reads the card renders without."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.customers.protect_personal_number import encrypt_customer_personal_number
from api.invoices import collections_open_case, invoice_collection
from api.invoices.collections_open_case import open_collection_case
from api.invoices.collections_port import Answer, CollectionsCallContext, Input
from api.invoices.collections_rows import Row, insert_row
from api.invoices.invoice_collection import load_case_escalation_check, load_invoice_case, load_invoice_readiness
from api.models.platform import CollectionPaymentForward
from api.models.user import User
from api.tests.invoicing.collections_world import OPENED_AT, CaseWorld, create_case_world, handover_document, refused_error, retryable_error
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> CaseWorld:
  return await create_case_world(session, company, user.id)


@pytest.fixture
def reads(world: CaseWorld, monkeypatch: pytest.MonkeyPatch) -> list[Input]:
  """The times the case was read from the provider."""
  seen: list[Input] = []
  get_case = world.adapter.get_case

  async def counting(ctx: CollectionsCallContext, request: Input) -> Answer:
    seen.append(request)
    return await get_case(ctx, request)

  monkeypatch.setattr(world.adapter, "get_case", counting)
  return seen


async def page(world: CaseWorld, *, refresh: bool = True, now: datetime | None = None) -> dict[str, Any] | None:
  return await load_invoice_case(world.session, world.company, world.invoice, refresh=refresh, now=now or world.now, adapter_for=lambda _route: world.adapter)


async def shown(world: CaseWorld, **options: Any) -> dict[str, Any]:
  view = await page(world, **options)
  assert view is not None
  return view


async def forward(world: CaseWorld, case: Row, **values: Any) -> Row:
  row = {
    "company_id": str(world.company),
    "case_id": case["id"],
    "kind": "payment",
    "invoice_payment_id": str(uuid4()),
    "amount": Decimal(500),
    "payment_date": "2026-10-06",
    **values,
  }
  return await insert_row(world.session, CollectionPaymentForward, row)


def pass_time(world: CaseWorld, **after: float) -> None:
  """The time after the handover."""
  world.now = OPENED_AT + timedelta(**after)


class TestLoadInvoiceCase:
  async def test_answers_none_for_an_invoice_never_handed_over(self, world: CaseWorld) -> None:
    assert await page(world) is None

  async def test_re_reads_an_open_case_from_the_provider_at_most_once_a_minute(self, world: CaseWorld, reads: list[Input]) -> None:
    await world.open_case()
    pass_time(world, seconds=30)
    assert (await shown(world))["stage"] == "registered"
    assert reads == []

    pass_time(world, minutes=2)
    view = await shown(world)
    assert len(reads) == 1
    assert (view["stage"], view["isOpen"], view["submissionStatus"]) == ("reminder", True, "registered")
    assert view["events"]
    assert "provider_case_ref" not in view

  async def test_re_reads_the_case_at_once_when_a_payment_reached_the_provider_after_the_stored_snapshot(self, world: CaseWorld, reads: list[Input]) -> None:
    case = await world.open_case()
    await forward(world, case, status="forwarded", forwarded_at=(OPENED_AT + timedelta(seconds=10)).isoformat())
    # Within the throttle, but the snapshot predates the report: read again.
    pass_time(world, seconds=30)
    assert (await shown(world))["forwardsInFlight"] is False
    assert len(reads) == 1

    # The new snapshot covers the report: the throttle stands again.
    pass_time(world, seconds=40)
    await shown(world)
    assert len(reads) == 1

  async def test_the_throttle_stands_for_a_reported_payment_when_the_last_read_failed(self, world: CaseWorld, reads: list[Input]) -> None:
    case = await world.open_case()
    await forward(world, case, status="forwarded", forwarded_at=(OPENED_AT + timedelta(seconds=10)).isoformat())
    await world.set("collection_cases", case["id"], sync_error="CONNECTOR_UNREACHABLE")
    pass_time(world, seconds=30)
    assert (await shown(world))["syncError"] == "CONNECTOR_UNREACHABLE"
    assert reads == []

  async def test_tells_the_page_a_payment_report_is_still_on_its_way_but_not_one_waiting_for_a_retry(self, world: CaseWorld) -> None:
    case = await world.open_case()
    pending = await forward(world, case, status="pending")
    assert (await shown(world, refresh=False))["forwardsInFlight"] is True

    await world.set("collection_payment_forwards", pending["id"], next_attempt_at=OPENED_AT + timedelta(minutes=5))
    assert (await shown(world, refresh=False))["forwardsInFlight"] is False

  async def test_shows_each_letter_and_decision_once_however_often_the_case_is_read(self, world: CaseWorld) -> None:
    await world.open_case()
    view: dict[str, Any] = {}
    for minutes in (2, 4, 7, 9):
      pass_time(world, minutes=minutes)
      view = await shown(world)
    labels = [e["label"] for e in view["events"]]
    assert labels == list(dict.fromkeys(labels))
    assert len([e for e in view["events"] if e["kind"] == "letter"]) == 1

  async def test_keeps_a_refused_handover_on_the_card_with_its_error_and_offers_no_actions_on_it(
    self, world: CaseWorld, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(collections_open_case, "resolve_handover_document", handover_document)
    world.adapter.open_failures.append(refused_error())
    await open_collection_case(world.deps(), {"invoiceId": world.invoice, "expectedRemaining": 1250})
    view = await shown(world)
    assert (view["submissionStatus"], view["isOpen"], view["actions"]) == ("failed", False, [])
    assert view["syncError"] == "CONNECTOR_COLLECTIONS_DEBTOR_INVALID"

  async def test_shows_the_stored_case_with_the_error_when_the_provider_does_not_answer(self, world: CaseWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    case = await world.open_case()

    async def unreachable(*_: Any) -> Answer:
      raise retryable_error()

    monkeypatch.setattr(world.adapter, "get_case", unreachable)
    pass_time(world, minutes=2)
    view = await shown(world)
    assert (view["stage"], view["syncError"]) == ("registered", "CONNECTOR_UNREACHABLE")
    assert (await world.case(case["id"]))["sync_error"] == "CONNECTOR_UNREACHABLE"

  async def test_retries_a_submitted_handover_from_the_page_at_most_every_30_seconds(self, world: CaseWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(collections_open_case, "resolve_handover_document", handover_document)
    monkeypatch.setattr(collections_open_case, "read_archived_document", handover_document)
    world.adapter.open_failures.append(retryable_error())
    outcome = await open_collection_case(world.deps(), {"invoiceId": world.invoice, "expectedRemaining": 1250})
    # The database stamps updated_at.
    touched = datetime.fromisoformat((await world.case(outcome["case"]["id"]))["updated_at"]).astimezone(UTC)

    assert (await shown(world, now=touched + timedelta(seconds=29)))["submissionStatus"] == "submitted"
    assert len(world.adapter.sent("open_case")) == 1
    assert (await shown(world, now=touched + timedelta(seconds=30)))["submissionStatus"] == "registered"
    assert len(world.adapter.sent("open_case")) == 2

  async def test_renders_the_card_when_the_forwards_and_the_possible_payments_cannot_be_read(self, world: CaseWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.open_case()

    async def broken(session: AsyncSession, *_: Any) -> Any:
      await session.execute(text("SELECT 1 / 0"))

    for name in ("load_case_forward_state", "load_forward_issues", "load_possible_payments"):
      monkeypatch.setattr(invoice_collection, name, broken)
    view = await shown(world)
    assert (view["stage"], view["forwardIssues"], view["possiblePayments"], view["forwardsInFlight"]) == ("registered", [], [], False)


class TestLoadInvoiceReadiness:
  async def readiness(self, world: CaseWorld) -> dict[str, Any] | None:
    return await load_invoice_readiness(world.session, world.company, world.invoice, user_id=world.user, now=world.now)

  async def test_answers_none_without_a_live_connection(self, world: CaseWorld) -> None:
    await world.set("collection_connections", (await world.connection())["id"], state="disconnected", ended_at=world.now)
    assert await self.readiness(world) is None

  async def test_names_what_a_consumer_lacks_without_blocking_on_the_personnummer(self, world: CaseWorld) -> None:
    await world.set("customers", world.customer, customer_type="individual", org_number=None, personal_number=None, address_line1=None)
    readiness = await self.readiness(world)
    assert readiness is not None
    assert readiness["eligible"] is False
    customer = readiness["customer"]
    assert (customer["kind"], customer["identity"], customer["missingAddress"]) == ("private", "missing", ["address_line1"])
    assert readiness["hints"] == ["debtor_missing_personal_number"]
    assert [b["code"] for b in readiness["blocks"]] == ["debtor_missing_address"]
    assert (readiness["startSteps"], readiness["defaultStartStep"]) == (["reminder", "collection"], "reminder")

  async def test_says_whether_the_stored_personnummer_can_be_sent(self, world: CaseWorld) -> None:
    for stored, identity in (("19800101-1231", "ok"), ("19800101-1232", "invalid")):
      await world.set("customers", world.customer, customer_type="individual", org_number=None, personal_number=encrypt_customer_personal_number(stored))
      readiness = await self.readiness(world)
      assert readiness is not None
      assert readiness["customer"]["identity"] == identity

  async def test_a_claim_the_provider_watches_does_not_block_its_own_start(self, world: CaseWorld) -> None:
    await world.delivered_claim()
    readiness = await self.readiness(world)
    assert readiness is not None
    assert (readiness["watching"], readiness["eligible"], readiness["blocks"]) == (True, True, [])


class TestLoadCaseEscalationCheck:
  async def check(self, world: CaseWorld, dismissed: tuple[str, ...] = ()) -> dict[str, Any] | None:
    return await load_case_escalation_check(world.session, world.company, world.invoice, dismissed, now=world.now)

  async def test_answers_none_for_a_case_that_waits_for_no_escalation(self, world: CaseWorld) -> None:
    assert await self.check(world) is None
    case = await world.open_case()
    await world.set("collection_cases", case["id"], actions=["pause", "withdraw"])
    assert await self.check(world) is None

  async def test_answers_the_refusal_the_commit_would_give_until_the_person_dismisses_the_bank_row(self, world: CaseWorld) -> None:
    case = await world.open_case()
    await world.set("collection_cases", case["id"], actions=["approve_step"])
    row_id = await world.bank_row(description=f"Betalning {case['invoice_id']} 20261042")
    check = await self.check(world)
    assert check is not None
    assert check["refusal"] == {"code": "COLLECTION_BANK_CANDIDATES", "details": {"candidates": [row_id]}}
    assert [c["transactionId"] for c in check["bankCheck"]["candidates"]] == [row_id]
    dismissed = await self.check(world, (row_id,))
    assert dismissed is not None
    assert dismissed["refusal"] is None
