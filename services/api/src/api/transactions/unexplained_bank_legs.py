"""The bank legs no bank row or payment explains yet (the get_unexplained_bank_legs RPC of migration 20261023094100,
python_service; called by src/lib/invoices/duplicate-payment-detection.ts, the batch covering-set search).

Stub (PLAN 4.10), needed by reconciliation.tests.02 (tests/reconciliation/test_pg_bank_reconciliation_facts.py).
"""

from collections.abc import Sequence
from datetime import date
from typing import Any
from uuid import UUID

from api.common.port_stub import PortStub


async def get_unexplained_bank_legs(
  session: Any, company_id: UUID | str, account_number: str | None, low: date, high: date, own_transaction_ids: Sequence[UUID | str]
) -> list[dict[str, Any]]:
  """The RPC's rows (journal_entry_id, entry_date, description, voucher_series, voucher_number, status, source_type,
  account_number, debit_amount, credit_amount): the lines on the account (None: 1910-1949) of posted verifikat dated
  low..high that are no storno, correction or opening balance and that no bank row other than `own_transaction_ids`, no
  payment with a bank row and no voucher link holds. A caller who is no member of the company reads none."""
  raise PortStub("supabase/migrations/20261023094100_bank_reconciliation_facts.sql:get_unexplained_bank_legs")
