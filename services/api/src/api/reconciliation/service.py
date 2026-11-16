"""Reconciliation services. Stubs for the parts other modules need before reconciliation is ported (PLAN 4.10)."""

from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def get_account_gl_lines_for_matching(
  session: AsyncSession,
  company_id: UUID,
  account_number: str = "1930",
  date_from: date | None = None,
  date_to: date | None = None,
  *,
  include_matched: bool = False,
) -> list[dict[str, Any]]:
  """The `get_account_gl_lines_for_matching(...)` RPC (db_objects: reconciliation, python_service; SECURITY DEFINER
  with the 20260611120000 tenant guard): posted lines on the account for bank matching, each row with line_id,
  journal_entry_id, debit_amount, credit_amount, line_description, entry_date, voucher_number, voucher_series,
  entry_description, source_type and linked_transaction_count. A signed-in caller that is not a member of the company
  gets no rows; the trusted server path (no user) reads every company."""
  raise PortStub("function:get_account_gl_lines_for_matching")


RESIDUAL_KINDS: dict[str, dict[str, str]] = {
  "bank_fee": {"account": "6570", "label_sv": "Bankavgift", "label_en": "Bank fee", "direction": "out"},
  "interest_expense": {"account": "8410", "label_sv": "Räntekostnad", "label_en": "Interest expense", "direction": "out"},
  "interest_income": {"account": "8310", "label_sv": "Ränteintäkt", "label_en": "Interest income", "direction": "in"},
  "rounding": {"account": "3740", "label_sv": "Öresavrundning", "label_en": "Rounding", "direction": "any"},
}
"""src/lib/reconciliation/residual.ts RESIDUAL_KINDS: per residual kind of a bank match, its BAS account, Swedish and
English label and the direction it applies to. Owner-value stub (RULINGS 2026-11-15 ruling 1) for bookkeeping.api.07's
early port of supplier-payment-lines.ts (the 6570 bank fee), pinned by
tests/parity/bookkeeping/test_parity_api07.py (test_residual_kinds_match_ts); reconciliation replaces it with the
port."""
