"""Rows of a sale Stripe made as the seller to the end customer, Stripe Managed Payments (port of
src/lib/transactions/managed-payments.ts, banking.api.19, ported early by banking.delta.15).

readWithManagedPayments, the second read for a database without the column yet, has no counterpart: a Fortknox deploy
migrates before the code runs.
"""

from collections.abc import Mapping
from typing import Any


def is_managed_payments_row(tx: Mapping[str, Any]) -> bool:
  """isManagedPaymentsRow: the sale, Stripe's fee, the tax Stripe withheld and pays on itself, and a refund of the sale. Only
  the Stripe feed marks one. Stripe has handled the end customer's moms, and how the company books such a row is not decided
  here, so no proposal is made for it (api.transactions.propose)."""
  return tx.get("stripe_managed_payments") is True
