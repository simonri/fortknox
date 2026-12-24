"""Port of src/lib/payments/orders/__tests__/status.test.ts (8 cases): api.transactions.payments.order_status.

The TS read the CHECK, the trigger's CASE arms and the partial index out of the migration file; here they are read from the
migrated database's catalog."""

import re

import pytest
from api.transactions.payments.order_status import (
  OPEN_PAYMENT_ORDER_CANDIDATE_STATUSES,
  PAYMENT_ORDER_STATUSES,
  PAYMENT_ORDER_TRANSITIONS,
  can_move_payment_order,
  counts_as_used_bank_payment,
  is_bank_confirming,
  is_open_payment_order,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def quoted(sql: str) -> list[str]:
  return re.findall(r"'(\w+)'", sql)


class TestTheDatabaseAgrees:
  @pytest.mark.asyncio
  async def test_lists_the_same_statuses_as_the_table_check(self, session: AsyncSession) -> None:
    checks = (
      await session.execute(text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = 'public.payment_orders'::regclass AND contype = 'c'"))
    ).scalars()
    status_check = [c for c in checks if re.search(r"\(\(?status = ANY", c) and "awaiting_second_signer" in c and "draft" in c]
    assert len(status_check) == 1
    assert quoted(status_check[0]) == list(PAYMENT_ORDER_STATUSES)

  @pytest.mark.asyncio
  async def test_mirrors_the_transitions_the_database_trigger_allows(self, session: AsyncSession) -> None:
    source = (await session.execute(text("SELECT prosrc FROM pg_proc WHERE proname = 'enforce_payment_order_lifecycle'"))).scalar_one()
    arms = {m[1]: quoted(m[2]) for m in re.finditer(r"WHEN '(\w+)' THEN ARRAY\[([^\]]*)\]", source)}
    assert arms
    # Final statuses fall to the ELSE arm: nothing.
    assert {status: sorted(PAYMENT_ORDER_TRANSITIONS[status]) for status in PAYMENT_ORDER_STATUSES} == {
      status: sorted(arms.get(status, [])) for status in PAYMENT_ORDER_STATUSES
    }

  @pytest.mark.asyncio
  async def test_keeps_the_open_order_read_in_step_with_the_partial_unique_index(self, session: AsyncSession) -> None:
    index = (await session.execute(text("SELECT pg_get_indexdef('public.uq_payment_orders_open_per_supplier_invoice'::regclass)"))).scalar_one()
    assert set(OPEN_PAYMENT_ORDER_CANDIDATE_STATUSES) == set(quoted(index))
    for status in OPEN_PAYMENT_ORDER_CANDIDATE_STATUSES:
      # Every candidate is open for at least one order, so the read never drops an open order.
      assert is_open_payment_order({"status": status, "supplier_invoice_payment_id": None})


class TestStatuses:
  def test_never_lets_a_final_status_move(self) -> None:
    for from_ in ("executed", "rejected", "cancelled", "failed"):
      for to in PAYMENT_ORDER_STATUSES:
        assert can_move_payment_order(from_, to) == (from_ == to)

  def test_treats_an_executed_order_as_open_until_its_debit_is_matched(self) -> None:
    assert is_open_payment_order({"status": "executed", "supplier_invoice_payment_id": None})
    assert not is_open_payment_order({"status": "executed", "supplier_invoice_payment_id": "pay-1"})
    assert is_open_payment_order({"status": "draft"})
    assert is_open_payment_order({"status": "awaiting_second_signer"})
    for status in ("rejected", "cancelled", "failed"):
      assert not is_open_payment_order({"status": status})

  def test_an_order_awaiting_signature_in_a_finished_signing_is_being_confirmed(self) -> None:
    assert is_bank_confirming({"status": "awaiting_signature"}, "signed")
    assert is_bank_confirming({"status": "awaiting_signature"}, "awaiting_second_signer")

  def test_is_not_confirming_while_the_bankid_runs_nor_once_it_moved_on_nor_with_an_unknown_outcome(self) -> None:
    assert not is_bank_confirming({"status": "awaiting_signature"}, "awaiting_signature")
    assert not is_bank_confirming({"status": "awaiting_signature"}, None)
    assert not is_bank_confirming({"status": "accepted"}, "signed")
    assert not is_bank_confirming({"status": "submitted"}, "signed")
    assert not is_bank_confirming({"status": "awaiting_signature", "outcome_unknown_at": "2026-10-16T12:15:00Z"}, "signed")

  def test_counts_every_order_alive_and_every_signed_one_never_one_that_ended_unpaid_unsigned(self) -> None:
    signed_at = "2026-11-11T08:45:48.164Z"
    assert counts_as_used_bank_payment({"status": "submitted", "signed_at": None})
    assert counts_as_used_bank_payment({"status": "accepted", "signed_at": signed_at})
    assert counts_as_used_bank_payment({"status": "executed", "signed_at": None})
    assert counts_as_used_bank_payment({"status": "rejected", "signed_at": signed_at})
    for status in ("rejected", "cancelled", "failed"):
      assert not counts_as_used_bank_payment({"status": status, "signed_at": None})
