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
