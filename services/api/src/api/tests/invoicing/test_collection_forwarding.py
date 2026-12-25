"""Port of src/lib/collections/__tests__/forwarding.test.ts (and two cases of the forwards route's own suite): the drain over the
real outbox (its claim and finish, whose lease and ordering races are integrity/test_pg_collection_payment_forwards.py's) and the
fake provider, recording what reached it. The clock is the real one: the claim compares next_attempt_at with the database's."""

from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.invoices import case_endpoints, collection_forwarding, collections_open_case
from api.invoices.collection_forwarding import (
  CLOSED_PAID_REACH,
  FORWARD_MAX_ATTEMPTS,
  ForwardDrainDeps,
  ForwardDrainSummary,
  act_on_forward_issue,
  capped_forward_amount,
  drain_collection_forwards,
  forward_backoff_ms,
  forward_error_is_retryable,
  forward_issue_of,
  load_forward_issues,
  within_closed_paid_reach,
)
from api.invoices.collections_case import case_view
from api.invoices.collections_errors import CollectionsError
from api.invoices.collections_open_case import open_collection_case
from api.invoices.collections_port import Answer, CollectionsCallContext, Input
from api.invoices.collections_rows import Row, insert_row, read_rows
from api.models.platform import CollectionPaymentForward
from api.models.user import User
from api.tests.invoicing.collections_world import CaseWorld, RecordingAdapter, create_case_world, handover_document
from api.tests.invoicing.conftest import insert_invoice
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PAID_ON = "2026-10-05"
_order = count()


class ProviderAdapter(RecordingAdapter):
  """Records the reports, reverts and credit notes too, and answers a canned receipt when a test sets one."""

  receipt: Answer | None = None

  def _reached(self, operation: str, request: Input) -> None:
    self.calls.append((operation, dict(request)))
    if self.failures:
      raise self.failures.pop(0)

  async def register_payment(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    self._reached("report", request)
    return self.receipt or await super().register_payment(ctx, request)

  async def revert_payment(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    self._reached("revert", request)
    return await super().revert_payment(ctx, request)

  async def register_credit_note(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    self._reached("credit", request)
    return await super().register_credit_note(ctx, request)


class Outbox:
  def __init__(self, world: CaseWorld, provider: ProviderAdapter, case: Row) -> None:
    self.world, self.provider, self.case, self.session = world, provider, case, world.session

  async def add(self, **values: Any) -> Row:
    row = {
      "company_id": str(self.world.company),
      "case_id": self.case["id"],
      "kind": "payment",
      "invoice_payment_id": str(uuid4()),
      "amount": Decimal(500),
      "payment_date": PAID_ON,
      "created_at": (self.world.now + timedelta(milliseconds=next(_order))).isoformat(),
      **{k: Decimal(v) if isinstance(v, int) and k.endswith("amount") else v for k, v in values.items()},
    }
    return await insert_row(self.session, CollectionPaymentForward, row)

  async def row(self, row: Row) -> Row:
    [stored] = await read_rows(self.session, "SELECT * FROM collection_payment_forwards WHERE id = CAST(:i AS uuid)", i=row["id"])
    return stored

  async def has(self, row: Row, **expected: Any) -> None:
    stored = await self.row(row)
    assert {k: stored[k] for k in expected} == expected

  async def set_case(self, **values: Any) -> None:
    await self.world.set("collection_cases", self.case["id"], **values)

  async def principal(self) -> Decimal:
    return (await self.world.case(self.case["id"]))["outstanding_principal"]

  async def drain(self, company_id: UUID | None = None) -> ForwardDrainSummary:
    deps = ForwardDrainDeps(session=self.session, now=lambda: self.world.now, adapter_for=lambda _route: self.provider)
    return await drain_collection_forwards(deps, company_id=company_id)


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> CaseWorld:
  return await create_case_world(session, company, user.id, now=datetime.now(UTC))


@pytest_asyncio.fixture
async def box(world: CaseWorld) -> AsyncIterator[Outbox]:
  provider = world.adapter = ProviderAdapter(world)
  case = await world.open_case()
  assert (case["submission_status"], case["outstanding_principal"]) == ("registered", 1250)
  yield Outbox(world, provider, case)


def timeout() -> CollectionsError:
  return CollectionsError("timeout", code="CONNECTOR_TIMEOUT", retryable=True)


class TestReports:
  async def test_reports_a_payment_once_keyed_by_the_forward_row_and_moves_the_remaining_principal(self, box: Outbox) -> None:
    row = await box.add(amount=400)
    assert await box.drain() == ForwardDrainSummary(claimed=1, reported=1)
    assert box.provider.sent("report") == [
      {
        "idempotencyKey": row["id"],
        "caseRef": box.case["provider_case_ref"],
        "paymentRef": row["invoice_payment_id"],
        "date": PAID_ON,
        "amount": 400,
        "description": None,
      }
    ]
    await box.has(row, status="forwarded", sent_amount=400, ignored_amount=0, request_amount=400)
    assert await box.principal() == 850
    [event] = await box.world.events("payment_forwarded")
    assert (event["label"], event["amount"], event["provider_event_ref"]) == ("reported", 400, f"forward:{row['id']}:reported")

    # Nothing left: a second run sends nothing.
    assert await box.drain() == ForwardDrainSummary()
    assert len(box.provider.sent("report")) == 1

  async def test_caps_a_report_at_the_remaining_principal_and_records_the_rest_for_a_person(self, box: Outbox) -> None:
    row = await box.add(amount=1500)
    await box.drain()
    assert box.provider.sent("report")[0]["amount"] == 1250
    await box.has(row, status="forwarded", sent_amount=1250, ignored_amount=250)
    assert await box.principal() == 0
    assert [e["amount"] for e in await box.world.events("payment_forwarded") if e["label"] == "excess"] == [250]
    issue = forward_issue_of(await box.row(row))
    assert issue is not None
    assert (issue["issue"], issue["ignoredAmount"], issue["amount"]) == ("excess", 250, 1500)

  async def test_sends_nothing_when_the_provider_claims_nothing_more_and_hands_the_whole_amount_to_a_person(self, box: Outbox) -> None:
    await box.set_case(outstanding_principal=0)
    row = await box.add(amount=300)
    assert await box.drain() == ForwardDrainSummary(claimed=1, skipped=1)
    assert box.provider.sent("report") == []
    await box.has(row, status="skipped", ignored_amount=300, last_error="above_remaining_principal")
    assert [(e["label"], e["amount"]) for e in await box.world.events("payment_forwarded")] == [("excess", 300)]

  async def test_records_the_part_the_provider_itself_ignored(self, box: Outbox) -> None:
    row = await box.add(amount=200)
    box.provider.receipt = {"accepted": True, "providerRef": "p-9", "ignoredAmount": Decimal(50)}
    await box.drain()
    await box.has(row, status="forwarded", sent_amount=150, ignored_amount=50, provider_ref="p-9")

  async def test_reports_a_credit_note_with_the_credit_note_id_as_its_reference(self, box: Outbox) -> None:
    world = box.world
    # The kept trigger queues the credit note when it is issued.
    credit_id = await insert_invoice(
      world.session,
      world.company,
      world.user,
      status="sent",
      invoice_number="K-1",
      customer_id=UUID(world.customer),
      credited_invoice_id=UUID(world.invoice),
      invoice_date=date.fromisoformat(PAID_ON),
      subtotal=Decimal(-200),
      vat_amount=Decimal(-50),
      total=Decimal(-250),
    )
    await box.drain()
    [row] = await read_rows(world.session, "SELECT * FROM collection_payment_forwards WHERE credit_invoice_id = :i", i=credit_id)
    assert box.provider.sent("credit") == [
      {"idempotencyKey": row["id"], "caseRef": box.case["provider_case_ref"], "creditRef": str(credit_id), "date": PAID_ON, "amount": 250}
    ]
    assert (row["status"], row["sent_amount"]) == ("forwarded", 250)
    assert [e["label"] for e in await world.events("credit_forwarded")] == ["credit"]

  async def test_repeats_the_first_request_body_on_a_retry_even_if_the_remaining_principal_moved_meanwhile(self, box: Outbox) -> None:
    row = await box.add(amount=1500)
    box.provider.failures.append(timeout())
    assert await box.drain() == ForwardDrainSummary(claimed=1, retried=1)
    await box.has(row, status="pending", request_amount=1250, last_error="CONNECTOR_TIMEOUT")
    assert datetime.fromisoformat((await box.row(row))["next_attempt_at"]) == box.world.now + timedelta(milliseconds=forward_backoff_ms(1))

    await box.set_case(outstanding_principal=900)
    await box.world.set("collection_payment_forwards", row["id"], next_attempt_at=box.world.now - timedelta(minutes=1))
    await box.drain()
    assert [(r["idempotencyKey"], r["amount"]) for r in box.provider.sent("report")] == [(row["id"], 1250), (row["id"], 1250)]
    await box.has(row, status="forwarded")

  async def test_the_claim_and_the_request_amount_are_committed_before_the_provider_is_called(self, box: Outbox, monkeypatch: pytest.MonkeyPatch) -> None:
    """The provider acts on the call: a failure after it must find the key and the body it was sent under."""
    row = await box.add(amount=400)
    committed: list[tuple[Any, Any]] = []
    commit, send = box.session.commit, box.provider.register_payment
    at_the_call: list[tuple[Any, Any]] = []

    async def committing() -> None:
      stored = await box.row(row)
      committed.append((stored["lease_token"] is not None, stored["request_amount"]))
      await commit()

    async def sending(ctx: CollectionsCallContext, request: Input) -> Answer:
      at_the_call.extend(committed)
      return await send(ctx, request)

    monkeypatch.setattr(box.session, "commit", committing)
    monkeypatch.setattr(box.provider, "register_payment", sending)
    await box.drain()
    assert at_the_call == [(True, None), (True, 400)]

  async def test_stops_claiming_once_the_budget_is_spent(self, box: Outbox) -> None:
    await box.add(amount=100)
    await box.add(amount=100)
    ticks = iter([0.0, 0.0, 61_000.0])
    deps = ForwardDrainDeps(
      session=box.session, now=lambda: box.world.now, adapter_for=lambda _route: box.provider, clock=lambda: next(ticks), budget_ms=60_000
    )
    assert await drain_collection_forwards(deps) == ForwardDrainSummary(claimed=1, reported=1)


class TestRevertsAndFailures:
  async def test_drops_a_removed_payment_with_its_own_key_and_the_amount_the_provider_holds(self, box: Outbox) -> None:
    row = await box.add(amount=500, status="revert_pending", sent_amount=400, forwarded_at=box.world.now.isoformat())
    await box.set_case(outstanding_principal=850)
    assert await box.drain() == ForwardDrainSummary(claimed=1, reverted=1)
    assert box.provider.sent("revert") == [
      {
        "idempotencyKey": f"{row['id']}:revert",
        "caseRef": box.case["provider_case_ref"],
        "paymentRef": row["invoice_payment_id"],
        "date": PAID_ON,
        "amount": 400,
        "description": None,
      }
    ]
    await box.has(row, status="reverted")
    assert await box.principal() == 1250
    assert [(e["label"], e["amount"]) for e in await box.world.events("payment_reverted")] == [("reverted", 400)]

  async def test_sends_a_revert_before_a_report_on_the_same_case(self, box: Outbox) -> None:
    await box.add(amount=300)
    await box.add(amount=300, status="revert_pending", sent_amount=300, forwarded_at=box.world.now.isoformat())
    await box.drain()
    assert [name for name, _ in box.provider.calls if name != "open_case"] == ["revert", "report"]

  async def test_gives_up_at_once_on_a_refusal_and_after_the_last_attempt_on_a_retryable_failure(self, box: Outbox) -> None:
    refused = await box.add(amount=100)
    box.provider.failures.append(CollectionsError("bad", code="CONNECTOR_VALIDATION_FAILED", retryable=False))
    assert await box.drain() == ForwardDrainSummary(claimed=1, failed=1)
    await box.has(refused, status="failed", last_error="CONNECTOR_VALIDATION_FAILED")

    tired = await box.add(amount=100, attempts=FORWARD_MAX_ATTEMPTS - 1)
    box.provider.failures.append(timeout())
    assert await box.drain() == ForwardDrainSummary(claimed=1, failed=1)
    await box.has(tired, status="failed", attempts=FORWARD_MAX_ATTEMPTS)

  async def test_a_provider_that_does_not_accept_the_report_is_tried_again(self, box: Outbox) -> None:
    row = await box.add(amount=100)
    box.provider.receipt = {"accepted": False, "providerRef": None, "ignoredAmount": Decimal(0)}
    assert await box.drain() == ForwardDrainSummary(claimed=1, retried=1)
    await box.has(row, status="pending", last_error="provider_not_accepted")

  async def test_a_failure_of_our_own_leaves_the_lease_to_run_out(self, box: Outbox, monkeypatch: pytest.MonkeyPatch) -> None:
    row = await box.add(amount=100)

    async def fails(*_: Any) -> None:
      raise RuntimeError("boom")

    monkeypatch.setattr(collection_forwarding, "load_connection_by_id", fails)
    # A session whose rollback undoes only what the drain had not committed, as in a job.
    async with AsyncSession(bind=box.session.bind, join_transaction_mode="create_savepoint") as own:
      deps = ForwardDrainDeps(session=own, adapter_for=lambda _route: box.provider)
      assert await drain_collection_forwards(deps) == ForwardDrainSummary(claimed=1, retried=1)
    await box.has(row, status="pending", attempts=1, last_error=None)
    assert (await box.row(row))["lease_token"] is not None

  async def test_skips_a_case_the_provider_closed_for_another_reason_than_payment_and_still_reverts_on_one_closed_as_paid(self, box: Outbox) -> None:
    await box.set_case(is_open=False, closed_at=box.world.now, stage="closed_other", close_reason="withdrawn")
    withdrawn = await box.add(amount=100)
    assert await box.drain() == ForwardDrainSummary(claimed=1, skipped=1)
    await box.has(withdrawn, status="skipped", last_error="case_closed")
    assert box.provider.sent("report") == []

    await box.set_case(stage="closed_paid", close_reason="paid", closed_at=box.world.now)
    revert = await box.add(amount=100, status="revert_pending", sent_amount=100, forwarded_at=box.world.now.isoformat())
    assert await box.drain() == ForwardDrainSummary(claimed=1, reverted=1)
    await box.has(revert, status="reverted")

  async def test_leaves_a_case_closed_as_paid_more_than_90_days_ago_alone(self, box: Outbox) -> None:
    """A revert there would reopen a claim no new payment follows."""
    now, minute = box.world.now, timedelta(minutes=1)
    closed_at = now - CLOSED_PAID_REACH - minute
    await box.set_case(is_open=False, closed_at=closed_at, stage="closed_paid", close_reason="paid")
    revert = await box.add(amount=100, status="revert_pending", sent_amount=100, forwarded_at=closed_at.isoformat())
    assert await box.drain() == ForwardDrainSummary(claimed=1, skipped=1)
    await box.has(revert, status="skipped", last_error="case_closed")
    assert box.provider.sent("revert") == []

    assert within_closed_paid_reach((now - CLOSED_PAID_REACH + minute).isoformat(), now) is True
    assert within_closed_paid_reach(None, now) is False

  async def test_reads_only_the_named_company_when_asked_to(self, box: Outbox) -> None:
    await box.add(amount=100)
    assert await box.drain(uuid4()) == ForwardDrainSummary()
    assert await box.drain(box.world.company) == ForwardDrainSummary(claimed=1, reported=1)


class TestHelpers:
  async def test_caps_at_the_remaining_principal_never_below_zero_and_not_at_all_when_it_is_unknown(self) -> None:
    assert capped_forward_amount(Decimal(400), Decimal(1250)) == 400
    assert capped_forward_amount(Decimal(1500), Decimal(1250)) == 1250
    assert capped_forward_amount(Decimal(100), Decimal(-5)) == 0
    assert capped_forward_amount(Decimal("100.005"), None) == Decimal("100.01")

  async def test_rests_1_5_30_minutes_2_hours_then_12_hours(self) -> None:
    assert [forward_backoff_ms(n) for n in (1, 2, 3, 4, 5, 8)] == [60_000, 300_000, 1_800_000, 7_200_000, 43_200_000, 43_200_000]

  async def test_retries_what_may_have_reached_the_provider_and_unknown_failures_not_a_refusal(self) -> None:
    assert forward_error_is_retryable(RuntimeError("boom")) is True
    for code, retried in (("CONNECTOR_PROTOCOL_ERROR", True), ("COLLECTIONS_UNAVAILABLE", True), ("CONNECTOR_VALIDATION_FAILED", False)):
      assert forward_error_is_retryable(CollectionsError("x", code=code, retryable=False)) is retried


class TestRegistrationSeedsTheForwards:
  async def test_records_the_handover_requests_earlier_payments_before_the_case_reads_as_registered(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    world = await create_case_world(session, company, user.id, paid_amount=Decimal(250), remaining_amount=Decimal(1000))
    payment_id = uuid4()
    await world.run(
      """INSERT INTO invoice_payments (id, user_id, company_id, invoice_id, payment_date, amount, source)
         VALUES (:id, :u, :c, CAST(:i AS uuid), '2026-09-01', 250, 'bank')""",
      id=payment_id,
      u=user.id,
      c=company,
      i=world.invoice,
    )
    seeded: list[tuple[Any, ...]] = []
    seed = collection_forwarding.seed_collection_forwards

    async def seeding(session: AsyncSession, case_id: UUID, payments: Any, credit_notes: Any) -> int:
      seeded.append((str(case_id), payments, credit_notes, (await world.case(str(case_id)))["submission_status"]))
      return await seed(session, case_id, payments, credit_notes)

    monkeypatch.setattr(collection_forwarding, "seed_collection_forwards", seeding)
    monkeypatch.setattr(collections_open_case, "resolve_handover_document", handover_document)
    outcome = await open_collection_case(world.deps(), {"invoiceId": world.invoice, "expectedRemaining": 1000})
    assert (outcome["ok"], outcome["registered"]) == (True, True)
    assert seeded == [(outcome["case"]["id"], [{"paymentRef": str(payment_id), "date": "2026-09-01", "amount": 250}], [], "submitted")]


class TestAPersonAndAForwardIssue:
  async def test_lists_failed_partly_ignored_and_retrying_forwards_on_the_case_view_and_retries_or_resolves_them(self, box: Outbox) -> None:
    world, at = box.world, box.world.now.isoformat()
    failed_report = await box.add(amount=100, status="failed", attempts=8, last_error="X")
    failed_revert = await box.add(amount=50, status="failed", forwarded_at=at, last_error="Y")
    excess = await box.add(amount=300, status="forwarded", forwarded_at=at, ignored_amount=40)
    await box.add(amount=20, status="pending", attempts=2, last_error="CONNECTOR_TIMEOUT")
    await box.add(amount=10, status="forwarded", forwarded_at=at, ignored_amount=0)

    issues = await load_forward_issues(world.session, world.company, world.invoice)
    # Newest first.
    assert [(i["amount"], i["issue"], i["operation"]) for i in issues] == [
      (20, "retrying", "report"),
      (300, "excess", "report"),
      (50, "failed", "revert"),
      (100, "failed", "report"),
    ]
    assert len(case_view(box.case, [], issues)["forwardIssues"]) == 4

    async def act(forward_id: str, action: Any, invoice_id: str = world.invoice) -> dict[str, Any]:
      return await act_on_forward_issue(
        world.session, company_id=world.company, invoice_id=invoice_id, forward_id=forward_id, action=action, user_id=world.user
      )

    not_actionable = {"ok": False, "code": "COLLECTION_FORWARD_NOT_ACTIONABLE"}
    not_found = {"ok": False, "code": "COLLECTION_FORWARD_NOT_FOUND"}
    assert await act(failed_report["id"], "retry") == {"ok": True}
    await box.has(failed_report, status="pending", attempts=0, last_error=None)
    assert await act(failed_revert["id"], "retry") == {"ok": True}
    await box.has(failed_revert, status="revert_pending")
    # An excess cannot be "retried", only marked handled, once.
    assert await act(excess["id"], "retry") == not_actionable
    assert await act(excess["id"], "resolve") == {"ok": True}
    await box.has(excess, attention_resolved_by=str(world.user))
    assert await act(excess["id"], "resolve") == not_actionable

    assert await act(str(uuid4()), "resolve") == not_found
    assert await act(failed_report["id"], "resolve", str(uuid4())) == not_found


class TestTheRoute:
  """src/app/api/invoices/[id]/collection/forwards/__tests__/route.test.ts, the cases the library decides."""

  async def test_answers_404_for_a_forward_of_another_invoice_or_another_company(self, client: httpx.AsyncClient, box: Outbox) -> None:
    row = await box.add(amount=100, status="failed", attempts=8, last_error="CONNECTOR_TIMEOUT")
    other = "/invoices/99999999-9999-4999-8999-999999999999/collection/forwards"
    assert (await client.post(other, json={"forward_id": row["id"], "action": "retry"})).status_code == 404
    own = f"/invoices/{box.world.invoice}/collection/forwards"
    assert (await client.post(own, json={"forward_id": str(uuid4()), "action": "retry"})).status_code == 404
    await box.has(row, status="failed")

  @pytest.mark.needs_stub("api.invoices.invoice_collection.load_invoice_case")
  async def test_retries_a_failed_report_with_every_start_gate_closed_and_answers_the_case_with_what_is_left(
    self, client: httpx.AsyncClient, box: Outbox, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    drained: list[UUID] = []
    monkeypatch.setattr(case_endpoints, "schedule_collection_forward_drain", drained.append)
    row = await box.add(amount=100, status="failed", attempts=8, last_error="CONNECTOR_TIMEOUT")
    excess = await box.add(amount=100, status="forwarded", forwarded_at=box.world.now.isoformat(), ignored_amount=30, attempts=1)
    url = f"/invoices/{box.world.invoice}/collection/forwards"
    res = await client.post(url, json={"forward_id": row["id"], "action": "retry"})
    assert res.status_code == 200
    await box.has(row, status="pending", attempts=0, last_error=None)
    assert drained == [box.world.company]
    assert [(i["id"], i["issue"]) for i in res.json()["data"]["case"]["forwardIssues"]] == [(excess["id"], "excess")]

    assert (await client.post(url, json={"forward_id": excess["id"], "action": "resolve"})).status_code == 200
    await box.has(excess, attention_resolved_by=str(box.world.user))
    # Nothing left to do on it.
    assert (await client.post(url, json={"forward_id": excess["id"], "action": "resolve"})).status_code == 409
