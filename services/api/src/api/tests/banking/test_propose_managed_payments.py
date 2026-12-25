"""Port of src/lib/transactions/__tests__/propose-managed-payments.test.ts (1) and the row check of
managed-payments.test.ts:
propose_for_transactions and a row of a sale Stripe made as the seller (Stripe Managed Payments). Stripe has handled the end
customer's moms, and how the company books the row is not decided here, so the row gets no proposal at all: not a learned
rule, not the catalog, not the assistant's read. The same row without the mark proposes as before."""

import pytest
from api.tests.banking.propose_world import ProposeWorld, world
from api.transactions.managed_payments import is_managed_payments_row

__all__ = ["world"]

FEE = "Stripe-avgift (Stripe-betalning Lab AB)"


@pytest.mark.asyncio
async def test_proposes_nothing_for_a_managed_payments_row_and_as_before_for_the_same_row_unmarked(world: ProposeWorld) -> None:
  # A Stripe fee row a learned rule books to bank costs.
  await world.rule(rule_name="Learned: Stripe", merchant_pattern="Stripe", debit_account="6570", credit_account="1686")
  marked, unmarked = [
    await world.row(FEE, -7.7, merchant_name="Stripe", import_source="stripe", transaction_method="fee", stripe_managed_payments=mark) for mark in (True, False)
  ]
  proposals = (await world.propose(marked, unmarked))["proposals"]
  assert proposals[marked["id"]] == []
  assert [p["source"] for p in proposals[unmarked["id"]]][0] == "rule"


def test_is_a_row_the_stripe_feed_marked_and_no_other() -> None:
  assert is_managed_payments_row({"stripe_managed_payments": True}) is True
  assert is_managed_payments_row({"stripe_managed_payments": False}) is False
  assert is_managed_payments_row({}) is False
