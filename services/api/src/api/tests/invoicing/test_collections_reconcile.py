"""Port of src/lib/collections/__tests__/reconcile.test.ts over the migrated database and the fake provider: the expected principal, a
difference the books cannot explain (paused when the provider claims more, flagged when less), a pending report that explains one, a
forward still settling, the once-only resend of an unacknowledged report. reconcileForwardRows is the ported RPC itself
(test_pg_collection_forward_reconcile.py)."""

import itertools
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices.collections_port import CollectionsCallContext
from api.invoices.collections_reconcile import FORWARD_SETTLE_MS, UNACKNOWLEDGED_RESEND_MS, ReconcileDeps, expected_provider_principal, reconcile_cases
from api.invoices.collections_rows import Row, insert_row, read_row
from api.models.platform import CollectionPaymentForward
from api.models.user import User
from api.tests.invoicing.collections_world import CaseWorld, create_case_world, refused_error
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def forward(status: str, amount: int, requested: int | None = None, sent: int | None = None, *, forwarded: bool = False) -> dict[str, Any]:
  return {"status": status, "amount": amount, "request_amount": requested, "sent_amount": sent, "forwarded_at": "2026-10-01T00:00:00Z" if forwarded else None}


class TestExpectedProviderPrincipal:
  def test_adds_reports_not_sent_yet_and_takes_off_removed_payments_the_provider_holds_and_what_it_collected_itself(self) -> None:
    def expected(remaining: int, forwards: list[dict[str, Any]], collected: int) -> Decimal:
      return expected_provider_principal(ledger_remaining=Decimal(remaining), forwards=forwards, collected_unbooked=Decimal(collected))

    assert expected(1000, [], 0) == 1000
    forwards = [
      forward("pending", 300),
      forward("failed", 100, 80),
      forward("revert_pending", 200, 200, 150, forwarded=True),
      forward("forwarded", 50, 50, 50, forwarded=True),
      forward("skipped", 999),
    ]
    assert expected(700, forwards, 30) == 700 + 300 + 80 - 150 - 30
    # A revert that failed is still counted by the provider.
    assert expected(700, [forward("failed", 200, 200, 150, forwarded=True)], 0) == 550
    assert expected(0, [], 500) == 0


class World:
  """The case world with one case handed over, ten minutes ago."""

  def __init__(self, case_world: CaseWorld, case_id: str) -> None:
    self.world = case_world
    self.case_id = case_id

  def deps(self, **overrides: Any) -> ReconcileDeps:
    return ReconcileDeps(session=self.world.session, now=lambda: self.world.now, adapter_for=lambda _route: self.world.adapter, **overrides)

  async def reconcile(self, only: Any = "all", **overrides: Any) -> dict[str, Any]:
    return await reconcile_cases(self.deps(**overrides), only=only)

  async def case(self) -> Row:
    return await self.world.case(self.case_id)

  async def ledger_paid(self, amount: int) -> None:
    """The books hold a payment the provider never heard of (no payment row, so nothing reports it)."""
    await self.world.set("invoices", self.world.invoice, status="partially_paid", paid_amount=amount, remaining_amount=1250 - amount)

  async def provider_hears_of(self, amount: int) -> None:
    connection = await self.world.connection()
    await self.world.adapter.register_payment(
      CollectionsCallContext(str(self.world.company), connection["connection_handle"]),
      {
        "idempotencyKey": str(uuid4()),
        "caseRef": (await self.case())["provider_case_ref"],
        "paymentRef": str(uuid4()),
        "date": "2026-10-05",
        "amount": Decimal(amount),
        "description": None,
      },
    )

  async def write(self, forward_id: str, **values: Any) -> None:
    """The forward row as the drain left it, updated_at included (its trigger stamps the real time)."""
    await self.world.run("SET LOCAL session_replication_role = replica")
    await self.world.set("collection_payment_forwards", forward_id, **values)
    await self.world.run("SET LOCAL session_replication_role = origin")

  async def forward(self, **values: Any) -> str:
    row = {"company_id": str(self.world.company), "case_id": self.case_id, "kind": "payment", "amount": 250, "payment_date": "2026-10-05"}
    created = await insert_row(self.world.session, CollectionPaymentForward, {**row, "invoice_payment_id": str(uuid4()), "status": "pending", **values})
    await self.write(created["id"], updated_at=self.world.now - timedelta(milliseconds=FORWARD_SETTLE_MS + 1))
    return str(created["id"])

  async def forward_row(self, forward_id: str) -> Row:
    row = await read_row(self.world.session, "SELECT * FROM collection_payment_forwards WHERE id = CAST(:i AS uuid)", i=forward_id)
    assert row is not None
    return row

  async def trail(self) -> list[tuple[str, Any]]:
    events = await self.world.events("other")
    return [(e["label"], e["amount"]) for e in events if (e["provider_event_ref"] or "").startswith("reconcile:")]


@pytest_asyncio.fixture
async def session(session: AsyncSession) -> AsyncIterator[AsyncSession]:
  """A session whose rollback undoes only what was not committed, as in a job: the reconcile commits after each case."""
  async with AsyncSession(bind=session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint") as own:
    yield own


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> World:
  case_world = await create_case_world(session, company, user.id)
  opened = await case_world.open_case()
  case_world.now += timedelta(minutes=10)
  return World(case_world, opened["id"])


def some(summary: dict[str, Any], *keys: str) -> tuple[Any, ...]:
  return tuple(summary[key] for key in keys)


@pytest.mark.asyncio
class TestReconcileCases:
  async def test_records_agreement_and_leaves_the_case_alone(self, world: World) -> None:
    assert await world.reconcile() == {"checked": 1, "mismatched": 0, "paused": 0, "resent": 0, "failed": 0, "complete": True}
    case = await world.case()
    assert some(case, "outstanding_mismatch", "outstanding_expected", "paused_by_sweep") == (None, None, False)
    assert datetime.fromisoformat(case["last_reconciled_at"]) == world.world.now

  async def test_pauses_a_case_whose_provider_claims_more_than_the_books_once_and_clears_the_flag_when_they_agree_again(self, world: World) -> None:
    await world.ledger_paid(250)
    assert some(await world.reconcile(), "checked", "mismatched", "paused") == (1, 1, 1)
    case = await world.case()
    assert some(case, "outstanding_mismatch", "outstanding_expected", "stage") == (250, 1000, "paused")
    assert some(case, "paused_by_sweep", "pause_reason") == (True, "outstanding_mismatch")
    assert await world.trail() == [("mismatch_paused", 250)]
    [event] = [e for e in await world.world.events("other") if e["label"] == "mismatch_paused"]
    assert event["raw"] == {"provider_outstanding": 1250, "expected": 1000, "ledger_remaining": 1000}
    [pause] = world.world.adapter.sent("case_action")
    assert pause["idempotencyKey"] == f"{world.case_id}:reconcile:2026-10-06"

    # The same difference the next run: no second pause, no second trail row.
    assert some(await world.reconcile("mismatched"), "checked", "mismatched", "paused") == (1, 1, 0)
    assert len(await world.trail()) == 1

    # The provider hears of the payment: the flag clears, the pause stays for a person to lift.
    await world.provider_hears_of(250)
    assert some(await world.reconcile("mismatched"), "checked", "mismatched") == (1, 0)
    assert some(await world.case(), "outstanding_mismatch", "paused_by_sweep", "pause_reason") == (None, True, "outstanding_mismatch")
    assert sorted(label for label, _ in await world.trail()) == ["cleared", "mismatch_paused"]

    # Nothing is flagged any more: the runs between the daily ones leave the case alone.
    assert (await world.reconcile("mismatched"))["checked"] == 0

  async def test_only_flags_a_provider_that_claims_less_than_the_books(self, world: World) -> None:
    await world.provider_hears_of(250)
    assert some(await world.reconcile(), "mismatched", "paused") == (1, 0)
    assert some(await world.case(), "outstanding_mismatch", "paused_by_sweep") == (-250, False)
    assert await world.trail() == [("mismatch", -250)]

  async def test_counts_a_report_not_sent_yet_and_waits_while_a_forward_is_settling(self, world: World) -> None:
    await world.ledger_paid(250)
    pending = await world.forward()
    assert (await world.reconcile())["mismatched"] == 0

    before = (await world.case())["last_reconciled_at"]
    world.world.now += timedelta(minutes=5)
    await world.write(pending, status="forwarded", forwarded_at=world.world.now, updated_at=world.world.now)
    assert some(await world.reconcile(), "checked", "mismatched") == (1, 0)
    assert (await world.case())["last_reconciled_at"] == before

  async def test_waits_for_a_live_lease_only_never_for_one_a_drain_that_died_left_behind(self, world: World) -> None:
    row = await world.forward(status="skipped", lease_until=world.world.now + timedelta(minutes=1), lease_token=str(uuid4()))
    await world.reconcile()
    assert (await world.case())["last_reconciled_at"] is None

    await world.write(row, lease_until=world.world.now - timedelta(milliseconds=1))
    await world.reconcile()
    assert datetime.fromisoformat((await world.case())["last_reconciled_at"]) == world.world.now

  async def test_sends_an_unacknowledged_report_once_more_under_the_same_key_once(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.ledger_paid(250)
    calls: list[tuple[str, Any]] = []
    register = world.world.adapter.register_payment

    async def spy(ctx: Any, request: Any) -> Any:
      calls.append((request["idempotencyKey"], request["amount"]))
      return await register(ctx, request)

    monkeypatch.setattr(world.world.adapter, "register_payment", spy)
    long_ago = world.world.now - timedelta(milliseconds=UNACKNOWLEDGED_RESEND_MS + 1)
    row = await world.forward(status="forwarded", request_amount=250, sent_amount=250, forwarded_at=long_ago)
    # Seeded at the handover (no request of its own): never resent.
    await world.forward(status="forwarded", sent_amount=100, amount=100, forwarded_at=datetime(2026, 9, 1, tzinfo=UTC))
    # Reported less than a day ago: the provider may still list it.
    await world.forward(status="forwarded", request_amount=10, sent_amount=10, amount=10, forwarded_at=world.world.now - timedelta(hours=23))

    assert (await world.reconcile())["resent"] == 1
    assert calls == [(row, 250)]
    assert (await world.forward_row(row))["resent_at"] is not None
    await world.reconcile()
    assert len(calls) == 1

  async def test_stops_at_the_budget_and_says_so(self, world: World) -> None:
    clock = itertools.count(1000, 1000)
    assert some(await world.reconcile(clock=lambda: next(clock), budget_ms=500), "checked", "complete") == (0, False)

  async def test_records_a_provider_that_cannot_be_read_on_the_case(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(*_: Any) -> Any:
      raise refused_error("CONNECTOR_UNREACHABLE")

    monkeypatch.setattr(world.world.adapter, "get_case", down)
    assert some(await world.reconcile(), "checked", "failed") == (0, 1)
    assert some(await world.case(), "sync_error", "last_reconciled_at") == ("CONNECTOR_UNREACHABLE", None)

  async def test_capital_the_provider_collected_and_the_books_have_not_booked_explains_a_lower_principal(self, world: World) -> None:
    connection = await world.world.connection()
    ctx = CollectionsCallContext(str(world.world.company), connection["connection_handle"])
    ref = {"caseRef": (await world.case())["provider_case_ref"]}
    snapshot = await world.world.adapter.get_case(ctx, ref)
    paid = {"paymentRef": "pay-1", "paidAt": "2026-10-05", "total": Decimal(350), "capitalPaid": Decimal(250), "toCreditorOther": 0, "toAgency": Decimal(100)}

    async def collected(*_: Any) -> Any:
      return {**snapshot, "outstandingPrincipal": Decimal(1000), "collectedPayments": [paid]}

    world.world.adapter.get_case = collected  # type: ignore[method-assign]
    assert (await world.reconcile())["mismatched"] == 0
    # Once booked it no longer explains anything: the books lag no more, and still say 1250.
    await world.world.session.execute(
      text("""
        INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, source, external_ref)
        VALUES (:u, :c, CAST(:i AS uuid), '2026-10-05', 250, 'SEK', 'collections', 'pay-1')
      """),
      {"u": world.world.user, "c": world.world.company, "i": world.world.invoice},
    )
    assert (await world.reconcile())["mismatched"] == 1
