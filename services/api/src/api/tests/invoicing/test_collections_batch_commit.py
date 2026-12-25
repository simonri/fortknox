"""Port of src/lib/collections/__tests__/{batch-commit.test.ts,batch-fixtures.ts}, over the real database and the fake provider."""

from datetime import timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4, uuid5

import pytest
import pytest_asyncio
from api.invoices import collections_batch_commit, collections_open_case
from api.invoices.collections_batch_commit import _BATCH_ITEM_NAMESPACE, batch_approval_refusal, batch_item_case_id, commit_collections_daily_batch
from api.invoices.collections_case import load_open_case_for_invoice
from api.invoices.collections_flags import CollectionsEnv
from api.invoices.collections_rows import Row
from api.models.user import User
from api.tests.fixtures.pg import as_user
from api.tests.invoicing.collections_world import (
  ENV_ON,
  INVOICE_NUMBER,
  LADDER_ENV,
  CaseWorld,
  create_case_world,
  handover_document,
  install_batch_fakes,
  refused_error,
)
from api.tests.invoicing.conftest import set_role
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  install_batch_fakes(monkeypatch)
  monkeypatch.setattr(collections_open_case, "resolve_handover_document", handover_document)


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> CaseWorld:
  world = await create_case_world(session, company, user.id)
  await world.run("UPDATE collection_connections SET minimum_amount = 100 WHERE company_id = :c", c=company)
  return world


async def staged_batch(world: CaseWorld) -> Row:
  outcome = await world.stage()
  assert outcome["status"] == "staged", outcome
  return next(b for b in await world.batches() if b["id"] == outcome["operationId"])


async def commit(world: CaseWorld, operation: Row) -> Any:
  outcome = await commit_collections_daily_batch(
    world.session,
    company_id=world.company,
    user_id=world.user,
    user_label="ada@test.se",
    operation_id=operation["id"],
    params=operation["params"],
    env=LADDER_ENV,
    facts=world.facts(),
    now=lambda: world.now,
    adapter_for=lambda _route: world.adapter,
  )
  assert outcome["ok"], outcome
  data = outcome["data"]
  assert (data["done_count"], data["skipped_count"]) == (len(data["done"]), len(data["skipped"]))
  return data


def skipped(data: Any) -> list[tuple[str, str, str]]:
  assert data["done"] == []
  return [(s["kind"], s["reason"], s["code"]) for s in data["skipped"]]


async def bank_payment(world: CaseWorld) -> str:
  return await world.bank_row(description=f"Betalning {INVOICE_NUMBER}")


async def pay_part(world: CaseWorld) -> None:
  await world.set("invoices", world.invoice, status="partially_paid", paid_amount=Decimal(250), remaining_amount=Decimal(1000))


class TestCaseIds:
  def test_derives_one_stable_id_per_operation_invoice_and_kind(self) -> None:
    """Ids already derived in the TS stay the same: its uuidV5 over the same namespace and name."""
    invoice = "44444444-4444-4444-8444-444444444444"
    derived = batch_item_case_id("op-1", invoice, "open")
    assert derived == str(uuid5(_BATCH_ITEM_NAMESPACE, f"op-1:{invoice}:open")) == "caefb2f8-41ba-5f60-be30-aa97e4fec044"
    assert len({derived, batch_item_case_id("op-2", invoice, "open"), batch_item_case_id("op-1", invoice, "start")}) == 3


@pytest.mark.asyncio
class TestCommit:
  async def test_hands_an_approved_invoice_over_as_a_batch_case_under_the_derived_id(self, world: CaseWorld) -> None:
    operation = await staged_batch(world)
    case_id = batch_item_case_id(operation["id"], world.invoice, "open")
    assert await commit(world, operation) == {
      "batch_date": "2026-10-06",
      "done": [{"invoice_id": world.invoice, "kind": "open", "case_id": case_id}],
      "skipped": [],
      "done_count": 1,
      "skipped_count": 0,
    }
    assert len(world.adapter.sent("open_case")) == 1
    case = await world.case(case_id)
    assert (case["origin"], case["pending_operation_id"], case["opened_by"], case["submission_status"]) == (
      "batch",
      operation["id"],
      str(world.user),
      "registered",
    )

  async def test_runs_again_without_a_second_handover(self, world: CaseWorld) -> None:
    operation = await staged_batch(world)
    await commit(world, operation)
    again = await commit(world, operation)
    assert (again["done_count"], again["skipped_count"]) == (1, 0)
    assert len(world.adapter.sent("open_case")) == 1

  async def test_skips_an_invoice_whose_remaining_amount_changed_since_the_morning(self, world: CaseWorld) -> None:
    operation = await staged_batch(world)
    await pay_part(world)
    data = await commit(world, operation)
    assert skipped(data) == [("open", "changed", "COLLECTION_REMAINING_CHANGED")]
    assert data["skipped"][0]["invoice_id"] == world.invoice
    assert world.adapter.calls == []

  async def test_skips_an_invoice_a_new_bank_row_may_have_paid(self, world: CaseWorld) -> None:
    operation = await staged_batch(world)
    await bank_payment(world)
    assert skipped(await commit(world, operation)) == [("open", "bank", "COLLECTION_BANK_CANDIDATES")]

  async def test_skips_an_invoice_whose_bank_went_stale_since_the_morning(self, world: CaseWorld) -> None:
    operation = await staged_batch(world)
    world.now += timedelta(hours=26)
    assert skipped(await commit(world, operation)) == [("open", "bank", "COLLECTION_ATTESTATION_REQUIRED")]
    assert world.adapter.calls == []

  async def test_skips_a_customer_marked_never_to_collection_since_the_batch_was_staged(self, world: CaseWorld) -> None:
    operation = await staged_batch(world)
    await world.set("customers", world.customer, collections_excluded=True)
    assert skipped(await commit(world, operation)) == [("open", "ineligible", "COLLECTION_CUSTOMER_EXCLUDED")]

  async def test_sends_nothing_for_an_item_an_administrator_took_out(self, world: CaseWorld) -> None:
    operation = await staged_batch(world)
    await world.run(
      """INSERT INTO collection_batch_removals (company_id, pending_operation_id, invoice_id, kind, removed_by)
         VALUES (:c, CAST(:o AS uuid), CAST(:i AS uuid), 'open', :u)""",
      c=world.company,
      o=operation["id"],
      i=world.invoice,
      u=world.user,
    )
    data = await commit(world, operation)
    assert (data["done"], data["skipped"], world.adapter.calls) == ([], [], [])

  async def test_reports_the_provider_refusing_a_handover_as_the_provider_not_answering(self, world: CaseWorld) -> None:
    operation = await staged_batch(world)
    world.adapter.open_failures.append(refused_error())
    assert skipped(await commit(world, operation)) == [("open", "connector", "CONNECTOR_COLLECTIONS_DEBTOR_INVALID")]

  async def test_a_failure_of_our_own_skips_the_item(self, world: CaseWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*_: Any) -> None:
      raise RuntimeError("boom")

    operation = await staged_batch(world)
    monkeypatch.setattr(collections_batch_commit, "open_collection_case", fail)
    assert skipped(await commit(world, operation)) == [("open", "error", "INTERNAL_ERROR")]

  async def test_approves_the_next_step_a_case_waits_for_after_the_bank_check(self, world: CaseWorld) -> None:
    row = await world.case_after(6)
    operation = await staged_batch(world)
    assert [(i["kind"], i["case_id"]) for i in operation["params"]["items"]] == [("approve_step", row["id"])]
    data = await commit(world, operation)
    assert (data["done"], data["skipped"]) == ([{"invoice_id": world.invoice, "kind": "approve_step", "case_id": row["id"]}], [])
    assert [a["action"] for a in world.adapter.sent("case_action")] == ["approve_step"]

  async def test_starts_reminders_on_a_delivered_invoice_on_that_same_case_and_not_once_a_bank_row_may_be_the_payment(self, world: CaseWorld) -> None:
    row = await world.delivered_claim()
    operation = await staged_batch(world)
    assert [(i["kind"], i["case_id"]) for i in operation["params"]["items"]] == [("start", row["id"])]

    paid = await bank_payment(world)
    assert [(kind, reason) for kind, reason, _ in skipped(await commit(world, operation))] == [("start", "bank")]
    assert world.adapter.calls == []

    await world.run("DELETE FROM transactions WHERE id = CAST(:t AS uuid)", t=paid)
    data = await commit(world, operation)
    assert (data["done"], data["skipped"]) == ([{"invoice_id": world.invoice, "kind": "start", "case_id": row["id"]}], [])
    assert [(name, call.get("action"), call.get("step")) for name, call in world.adapter.calls] == [("case_action", "start", "reminder")]

  async def test_skips_an_approval_whose_case_moved_on_and_one_whose_amount_changed(self, world: CaseWorld) -> None:
    row = await world.case_after(6)
    operation = await staged_batch(world)
    await world.set("collection_cases", row["id"], stage="collection", decision_kind=None)
    assert skipped(await commit(world, operation)) == [("approve_step", "ineligible", "CONNECTOR_COLLECTIONS_ACTION_UNAVAILABLE")]

    await world.set("collection_cases", row["id"], stage="awaiting_decision", decision_kind="approve_collection_notice")
    await pay_part(world)
    assert skipped(await commit(world, operation)) == [("approve_step", "changed", "COLLECTION_REMAINING_CHANGED")]
    current = await load_open_case_for_invoice(world.session, world.company, world.invoice)
    assert current is not None and current["stage"] == "awaiting_decision"

  async def test_refuses_params_it_cannot_read(self, world: CaseWorld) -> None:
    outcome = await commit_collections_daily_batch(world.session, company_id=world.company, user_id=world.user, operation_id=uuid4(), params={"items": "nope"})
    assert (outcome["ok"], outcome["code"], outcome["status"]) == (False, "VALIDATION_ERROR", 400)


@pytest.mark.asyncio
class TestApprovalRefusal:
  @staticmethod
  async def refusal(world: CaseWorld, *, env: CollectionsEnv = LADDER_ENV, **facts: Any) -> tuple[str, int] | None:
    async def load_facts(*_: Any) -> Any:
      return world.facts(**facts)

    async with as_user(world.session, world.user, world.company):
      refused = await batch_approval_refusal(world.session, world.company, env=env, load_facts=load_facts)
    if refused is None:
      return None
    assert refused["messageSv"]
    return refused["code"], refused["status"]

  async def test_wants_an_owner_or_administrator(self, world: CaseWorld) -> None:
    await set_role(world.session, world.company, world.user, "admin")
    assert await self.refusal(world) is None
    await set_role(world.session, world.company, world.user, "member")
    assert await self.refusal(world) == ("COLLECTION_BATCH_ADMIN_ONLY", 403)

  async def test_wants_the_daily_batch_start_gates_to_still_say_yes(self, world: CaseWorld) -> None:
    assert await self.refusal(world) is None
    assert await self.refusal(world, env=ENV_ON) == ("COLLECTIONS_DISABLED", 503)
    assert await self.refusal(world, ladder_mode="off") == ("COLLECTIONS_NOT_ACTIVE", 409)
    assert await self.refusal(world, capability=False) == ("capability_blocked", 403)
