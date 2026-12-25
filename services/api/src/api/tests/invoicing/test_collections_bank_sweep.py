"""Port of src/lib/collections/__tests__/bank-sweep.test.ts, and the cases of
src/app/api/invoices/[id]/collection/possible-payments/__tests__/route.test.ts the library decides, over
the database and the fake provider: a bank row that may pay a case
invoice pauses the case once and raises a possible payment; an unrelated row does not; a failed pause is retried; a booked or
dismissed row answers it; a person's resume ends the automatic pause. Which rows open_bank_rows holds is
tests/banking/test_pg_bank_row_open_read.py."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.invoices.collections_bank_sweep import (
  SWEEP_PAUSE_RETRY_AFTER_MS,
  dismiss_possible_payment,
  load_possible_payments,
  pause_case_automatically,
  sweep_collection_payments,
  sweep_upkeep,
)
from api.invoices.collections_case_actions import run_case_action
from api.invoices.collections_service_deps import CollectionsActor, CollectionsServiceDeps
from api.models.user import User
from api.tests.invoicing.collections_world import ENV_ON, INVOICE_NUMBER, CaseWorld, create_case_world, retryable_error
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> CaseWorld:
  return await create_case_world(session, company, user.id)


@pytest_asyncio.fixture
async def case_id(world: CaseWorld) -> str:
  row = await world.open_case()
  world.now += timedelta(minutes=10)
  return str(row["id"])


async def sweep(world: CaseWorld, *transaction_ids: str) -> dict[str, int]:
  return await sweep_collection_payments(world.sweep_deps(), company_id=world.company, transaction_ids=list(transaction_ids))


def retry_time() -> datetime:
  """Past the wait after a hit's last write, which the database stamped with the real time."""
  return datetime.now(UTC) + timedelta(milliseconds=SWEEP_PAUSE_RETRY_AFTER_MS + 1000)


class TestSweepOnABankIngest:
  async def test_pauses_the_case_once_for_a_row_carrying_the_ocr_and_records_the_possible_payment(self, world: CaseWorld, case_id: str) -> None:
    row = await world.bank_row(reference=INVOICE_NUMBER)
    assert "pause" in (await world.case(case_id))["actions"]

    assert await sweep(world, row) == {"cases": 1, "hits": 1, "paused": 1, "notPaused": 0, "failed": 0}
    case = await world.case(case_id)
    assert (case["stage"], case["paused_by_sweep"], case["pause_reason"]) == ("paused", True, "possible_payment")
    [hit] = await world.hits()
    assert [hit[k] for k in ("case_id", "transaction_id", "reason", "status", "pause_state", "pause_attempts")] == [
      case_id,
      row,
      "reference",
      "open",
      "paused",
      1,
    ]
    assert [(e["label"], e["amount"]) for e in await world.events("possible_payment")] == [("paused", 1250)]

    # The same row again (a re-import, the nightly run): nothing new.
    assert (await sweep(world, row))["hits"] == 0
    assert (await sweep_collection_payments(world.sweep_deps()))["hits"] == 0
    assert len(await world.hits()) == 1

    assert await load_possible_payments(world.session, world.company, case_id) == [
      {"id": hit["id"], "transactionId": row, "date": "2026-10-05", "amount": Decimal(1250), "reason": "reference", "pauseState": "paused"}
    ]

  async def test_leaves_an_unrelated_row_an_outgoing_row_and_a_booked_row_alone(self, world: CaseWorld, case_id: str) -> None:
    unrelated = await world.bank_row(description="Ränta", amount=3)
    outgoing = await world.bank_row(reference=INVOICE_NUMBER, amount=-1250)
    booked = await world.bank_row(reference=INVOICE_NUMBER, invoice_id=UUID(world.invoice))
    assert (await sweep(world, unrelated, outgoing, booked))["hits"] == 0
    assert (await world.case(case_id))["paused_by_sweep"] is False
    assert await world.hits() == []

  async def test_matches_the_customers_name_only_up_to_what_is_left_to_pay(self, world: CaseWorld, case_id: str) -> None:
    too_much = await world.bank_row(merchant_name="Kundbolaget Norr AB", amount=5000)
    assert (await sweep(world, too_much))["hits"] == 0
    partial = await world.bank_row(merchant_name="Kundbolaget Norr AB", amount=500)
    assert (await sweep(world, partial))["hits"] == 1
    [hit] = await world.hits()
    assert (hit["reason"], hit["amount"]) == ("name", 500)

  async def test_skips_a_row_the_person_already_said_is_not_a_payment_of_the_invoice_at_the_handover(self, world: CaseWorld, case_id: str) -> None:
    row = await world.bank_row(reference=INVOICE_NUMBER)
    await world.run(
      """UPDATE collection_cases SET bank_check = jsonb_build_object('dismissed', jsonb_build_array(jsonb_build_object('transaction_id', CAST(:t AS text))))
         WHERE id = CAST(:i AS uuid)""",
      t=row,
      i=case_id,
    )
    assert (await sweep(world, row))["hits"] == 0

  async def test_finds_every_unexplained_row_in_the_nightly_run(self, world: CaseWorld, case_id: str) -> None:
    await world.bank_row(reference=INVOICE_NUMBER, amount=400)
    await world.bank_row(day="2026-07-01", reference=INVOICE_NUMBER)  # before the invoice date
    summary = await sweep_collection_payments(world.sweep_deps())
    assert (summary["cases"], summary["hits"], summary["paused"]) == (1, 1, 1)

  async def test_given_rows_need_their_company(self, world: CaseWorld) -> None:
    with pytest.raises(ValueError, match="names their company"):
      await sweep_collection_payments(world.sweep_deps(), transaction_ids=[str(uuid4())])


class TestWhenTheProviderCannotPause:
  async def test_records_a_failed_pause_and_tries_again_on_a_later_sync_run_with_the_same_key(self, world: CaseWorld, case_id: str) -> None:
    world.adapter.failures = [retryable_error()]
    row = await world.bank_row(reference=INVOICE_NUMBER)
    summary = await sweep(world, row)
    assert (summary["hits"], summary["paused"], summary["failed"]) == (1, 0, 1)
    [hit] = await world.hits()
    assert (hit["pause_state"], hit["pause_attempts"], hit["pause_error"]) == ("failed", 1, "CONNECTOR_UNREACHABLE")
    assert (await world.case(case_id))["paused_by_sweep"] is False
    assert [e["label"] for e in await world.events("possible_payment")] == ["failed"]

    # Too soon for a retry.
    assert (await sweep_upkeep(world.sweep_deps(datetime.now(UTC))))["retried"] == 0
    assert await sweep_upkeep(world.sweep_deps(retry_time())) == {"retried": 1, "paused": 1, "resolved": 0}
    [hit] = await world.hits()
    assert (hit["pause_state"], hit["pause_attempts"], hit["pause_error"]) == ("paused", 2, None)
    case = await world.case(case_id)
    assert (case["stage"], case["paused_by_sweep"]) == ("paused", True)
    assert [request["idempotencyKey"] for _, request in world.adapter.calls[1:]] == [f"{case_id}:sweep:{row}"] * 2
    assert [e["label"] for e in await world.events("possible_payment")] == ["failed", "paused"]

  async def test_pauses_later_when_a_step_that_offered_no_pause_moves_on(self, world: CaseWorld, case_id: str) -> None:
    await world.set("collection_cases", case_id, actions=["withdraw"])
    row = await world.bank_row(reference=INVOICE_NUMBER)
    summary = await sweep(world, row)
    assert (summary["hits"], summary["notPaused"]) == (1, 1)
    assert [h["pause_state"] for h in await world.hits()] == ["unavailable"]

    assert (await sweep_upkeep(world.sweep_deps(retry_time())))["retried"] == 0
    await world.set("collection_cases", case_id, actions=["pause", "withdraw"])
    upkeep = await sweep_upkeep(world.sweep_deps(retry_time()))
    assert (upkeep["retried"], upkeep["paused"]) == (1, 1)
    assert (await world.case(case_id))["paused_by_sweep"] is True

  async def test_leaves_a_case_the_person_paused_as_it_is(self, world: CaseWorld, case_id: str) -> None:
    paused = {**await world.case(case_id), "stage": "paused"}
    result = await pause_case_automatically(world.sweep_deps(), paused, idempotency_key="k", reason="possible_payment")
    assert result.outcome == "already_paused"
    assert (await world.case(case_id))["paused_by_sweep"] is False


class TestAnsweringAPossiblePayment:
  @pytest_asyncio.fixture
  async def paid_row(self, world: CaseWorld, case_id: str) -> str:
    row = await world.bank_row(reference=INVOICE_NUMBER)
    await sweep(world, row)
    return row

  async def test_is_answered_when_the_bank_row_is_booked(self, world: CaseWorld, case_id: str, paid_row: str) -> None:
    await world.set("transactions", paid_row, invoice_id=UUID(world.invoice))
    assert await load_possible_payments(world.session, world.company, case_id) == []
    assert (await sweep_upkeep(world.sweep_deps()))["resolved"] == 1
    assert [h["status"] for h in await world.hits()] == ["booked"]
    # The case stays paused until a person resumes it.
    assert (await world.case(case_id))["paused_by_sweep"] is True

  async def test_is_answered_when_the_person_says_it_pays_something_else_once(self, world: CaseWorld, case_id: str, paid_row: str) -> None:
    [hit] = await world.hits()

    async def dismiss(invoice_id: str) -> dict[str, object]:
      return await dismiss_possible_payment(world.session, company_id=world.company, invoice_id=invoice_id, hit_id=hit["id"], user_id=world.user)

    assert await dismiss(str(uuid4())) == {"ok": False, "code": "COLLECTION_POSSIBLE_PAYMENT_NOT_FOUND"}
    assert await dismiss(world.invoice) == {"ok": True}
    [hit] = await world.hits()
    assert (hit["status"], hit["resolved_by"]) == ("dismissed", str(world.user))
    assert [e["label"] for e in await world.events("possible_payment")] == ["paused", "dismissed"]
    assert await dismiss(world.invoice) == {"ok": False, "code": "COLLECTION_POSSIBLE_PAYMENT_NOT_ACTIONABLE"}

  @pytest.mark.needs_stub("api.invoices.collections_case_actions.run_case_action")
  async def test_ends_the_automatic_pause_when_a_person_resumes_the_case(self, world: CaseWorld, case_id: str, paid_row: str) -> None:
    assert "resume" in (await world.case(case_id))["actions"]
    deps = CollectionsServiceDeps(
      session=world.session,
      company_id=str(world.company),
      actor=CollectionsActor(user_id=str(world.user), name="Ada Admin"),
      channel="web",
      facts=world.facts(),
      env=ENV_ON,
      now=lambda: world.now,
      adapter_for=lambda _route: world.adapter,
    )
    assert (await run_case_action(deps, {"invoiceId": world.invoice, "action": "resume"}))["ok"] is True
    case = await world.case(case_id)
    assert (case["paused_by_sweep"], case["pause_reason"]) == (False, None)

  async def test_closes_the_open_hits_of_a_case_the_provider_closed(self, world: CaseWorld, case_id: str, paid_row: str) -> None:
    await world.set("collection_cases", case_id, is_open=False, stage="closed_other", close_reason="withdrawn", closed_at=world.now, actions=[])
    assert (await sweep_upkeep(world.sweep_deps()))["resolved"] == 1
    assert [h["status"] for h in await world.hits()] == ["closed"]


class TestTheRoute:
  """POST /invoices/{id}/collection/possible-payments over the real library, with every start gate closed."""

  @pytest_asyncio.fixture
  async def hits(self, world: CaseWorld, case_id: str) -> list[str]:
    await sweep(world, await world.bank_row(reference=INVOICE_NUMBER), await world.bank_row(reference=INVOICE_NUMBER, day="2026-10-04"))
    return [str(h["id"]) for h in await world.hits()]

  @staticmethod
  async def call(client: httpx.AsyncClient, invoice_id: str, hit_id: str) -> httpx.Response:
    return await client.post(f"/invoices/{invoice_id}/collection/possible-payments", json={"hit_id": hit_id, "action": "dismiss"})

  async def test_answers_404_for_a_possible_payment_of_another_invoice_or_that_does_not_exist(
    self, client: httpx.AsyncClient, world: CaseWorld, hits: list[str]
  ) -> None:
    for invoice_id, hit_id in ((str(uuid4()), hits[0]), (world.invoice, str(uuid4()))):
      res = await self.call(client, invoice_id, hit_id)
      assert (res.status_code, res.json()["error"]["code"]) == (404, "COLLECTION_POSSIBLE_PAYMENT_NOT_FOUND")
    assert [h["status"] for h in await world.hits()] == ["open", "open"]

  @pytest.mark.needs_stub("api.invoices.invoice_collection.load_invoice_case")
  async def test_dismisses_with_every_start_gate_closed_and_answers_the_case_without_it_then_409(
    self, client: httpx.AsyncClient, world: CaseWorld, hits: list[str]
  ) -> None:
    dismissed, other = hits
    res = await self.call(client, world.invoice, dismissed)
    assert res.status_code == 200
    assert [p["id"] for p in res.json()["data"]["case"]["possiblePayments"]] == [other]
    assert [(h["status"], h["resolved_by"]) for h in await world.hits()] == [("dismissed", str(world.user)), ("open", None)]
    assert (await self.call(client, world.invoice, dismissed)).status_code == 409
