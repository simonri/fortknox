"""Ports of src/lib/collections/__tests__/{batch,batch-removals}.test.ts. The removals' paging was PostgREST's 1000-row page: here
one query reads them all, in the migrated database."""

from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.zod import safe_parse
from api.invoices.collections_batch import BatchParamsSchema, batch_confirmation_matches, batch_skip_reason, collection_work_counts, remaining_batch_items
from api.invoices.collections_batch_removals import load_batch_removals
from api.models.user import User
from api.tests.invoicing.collections_world import OPENED_AT
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

A = "11111111-1111-4111-8111-1111111111aa"
B = "11111111-1111-4111-8111-1111111111bb"
CASE = "11111111-1111-4111-8111-1111111111cc"


def item(invoice_id: str, kind: str = "open") -> dict[str, Any]:
  approve = kind == "approve_step"
  return {
    "kind": kind,
    "invoice_id": invoice_id,
    "case_id": None if kind == "open" else CASE,
    "invoice_number": "F-1",
    "customer_name": "Kund AB",
    "due_date": "2026-09-01",
    "remaining_amount": 1250,
    "start_step": None if approve else "reminder",
    "decision_kind": "approve_reminder" if approve else None,
    "reminder_fee_agreed": None if approve else False,
    "bank_check": "pass",
  }


class TestSkipReason:
  @pytest.mark.parametrize(
    ("code", "details", "upstream", "reason"),
    [
      ("COLLECTION_REMAINING_CHANGED", None, False, "changed"),
      ("COLLECTION_BANK_CANDIDATES", None, False, "bank"),
      ("COLLECTION_BANK_STALE", None, False, "bank"),
      ("COLLECTION_PAYMENT_NOT_REPORTED", None, False, "bank"),
      ("COLLECTION_ATTESTATION_REQUIRED", {"attestations": ["bank"]}, False, "bank"),
      ("COLLECTION_ATTESTATION_REQUIRED", {"attestations": ["delivery"]}, False, "ineligible"),
      ("COLLECTION_NOT_ELIGIBLE", None, False, "ineligible"),
      ("COLLECTION_CUSTOMER_EXCLUDED", None, False, "ineligible"),
      ("CONNECTOR_COLLECTIONS_ACTION_UNAVAILABLE", None, True, "ineligible"),
      ("CONNECTOR_UNREACHABLE", None, True, "connector"),
      ("COLLECTIONS_UNAVAILABLE", None, False, "connector"),
      ("INTERNAL_ERROR", None, False, "error"),
    ],
  )
  def test_names_one_reason_per_refusal(self, code: str, details: Any, upstream: bool, reason: str) -> None:
    assert batch_skip_reason(code, details, upstream=upstream) == reason


class TestRemainingItems:
  def test_leaves_out_exactly_the_removed_items_and_adds_nothing(self) -> None:
    items = [item(A), item(B), item(A, "approve_step")]
    assert remaining_batch_items(items, [{"invoice_id": A, "kind": "open"}]) == [item(B), item(A, "approve_step")]
    assert remaining_batch_items(items, [{"invoice_id": "11111111-1111-4111-8111-1111111111dd", "kind": "open"}]) == items
    assert remaining_batch_items(items, []) == items


class TestParamsSchema:
  def test_reads_a_staged_batch_and_refuses_an_item_whose_bank_check_did_not_pass(self) -> None:
    params = {"batch_date": "2026-10-07", "connection_id": "11111111-1111-4111-8111-1111111111ee", "items": [item(A)], "excluded": []}
    assert safe_parse(BatchParamsSchema, params).success is True
    assert safe_parse(BatchParamsSchema, {**params, "items": [{**item(A), "bank_check": "stale"}]}).success is False


class TestConfirmationWord:
  def test_wants_the_typed_word_case_and_spaces_aside(self) -> None:
    assert [batch_confirmation_matches(t) for t in ("skicka", "  Skicka ", "godkänn", "")] == [True, True, False, False]


class TestWorkCounts:
  """Att göra counts an invoice once."""

  def test_leaves_a_decision_the_batch_proposes_to_the_batch_row(self) -> None:
    assert collection_work_counts([CASE, "other-case"], [item(A), item(B, "approve_step")], []) == {"decision": 1, "batchReady": 2}

  def test_gives_a_decision_back_to_the_decision_row_once_it_is_taken_out_of_the_batch(self) -> None:
    removed = [{"invoice_id": B, "kind": "approve_step"}]
    assert collection_work_counts([CASE], [item(A), item(B, "approve_step")], removed) == {"decision": 1, "batchReady": 1}

  def test_counts_every_decision_without_a_batch(self) -> None:
    assert collection_work_counts([CASE], [], []) == {"decision": 1, "batchReady": 0}


@pytest.mark.asyncio
class TestLoadBatchRemovals:
  @staticmethod
  async def operation(session: AsyncSession, company: UUID, user: User, status: str = "pending") -> str:
    operation_id = str(uuid4())
    await session.execute(
      text("""INSERT INTO pending_operations (id, company_id, user_id, operation_type, title, params, status)
              VALUES (CAST(:i AS uuid), :c, :u, 'collections_daily_batch', 'Dagens inkasso', '{}', :s)"""),
      {"i": operation_id, "c": company, "u": user.id, "s": status},
    )
    return operation_id

  @staticmethod
  async def remove(session: AsyncSession, company: UUID, user: User, operation_id: str, count: int) -> None:
    """`count` removals, the latest written first."""
    await session.execute(
      text("""INSERT INTO collection_batch_removals (company_id, pending_operation_id, invoice_id, kind, removed_by, removed_at)
              SELECT :c, CAST(:o AS uuid), gen_random_uuid(), 'open', :u, CAST(:at AS timestamptz) - make_interval(secs => n)
              FROM generate_series(1, :n) n"""),
      {"c": company, "o": operation_id, "u": user.id, "at": OPENED_AT, "n": count},
    )

  async def test_reads_every_removal_of_the_batch_in_the_order_they_were_taken_out(self, session: AsyncSession, company: UUID, user: User) -> None:
    operation_id, other = await self.operation(session, company, user), await self.operation(session, company, user, "rejected")
    await self.remove(session, company, user, operation_id, 1201)
    await self.remove(session, company, user, other, 1)
    read = await load_batch_removals(session, company, operation_id)
    assert len(read) == 1201
    assert read[-1].keys() == {"invoice_id", "kind", "removed_by", "removed_at"}
    assert (read[-1]["kind"], read[-1]["removed_by"]) == ("open", str(user.id))
    assert read[-1]["removed_at"].startswith((OPENED_AT - timedelta(seconds=1)).isoformat()[:19])
    assert [r["removed_at"] for r in read] == sorted(r["removed_at"] for r in read)

  async def test_reads_the_batch_of_this_company(self, session: AsyncSession, company: UUID, user: User) -> None:
    operation_id = await self.operation(session, company, user)
    await self.remove(session, company, user, operation_id, 1)
    assert await load_batch_removals(session, uuid4(), operation_id) == []

  async def test_raises_when_the_removals_cannot_be_read(self, session: AsyncSession, company: UUID) -> None:
    """Sending without them could send an unticked item."""
    await session.execute(text("ALTER TABLE collection_batch_removals RENAME TO gone"))
    with pytest.raises(DBAPIError):
      await load_batch_removals(session, company, uuid4())
