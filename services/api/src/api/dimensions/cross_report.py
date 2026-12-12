"""Stubs (PLAN 4.10): the dimension report RPCs (db_objects: ledger, python_service), read by lib/reports/dimension-pnl.ts
and lib/reports/dimension-cross.ts (reports.api.04, reports.api.12) and the gnubok_get_dimension_pnl MCP tool.

Each builds its exclusion set (the IB entry and the year-end chain) through year_end_chain_entry_ids, which closing
ports with result_closing_entry_ids; these are ported with or after it, before the reports chunks call them
(docs/port/DECISIONS.md, ledger.tests.02).
"""

from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def get_dimension_cross_buckets(
  session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, dim_a: str, dim_b: str, from_date: date | None, to_date: date | None
) -> list[dict[str, Any]]:
  """The posted result lines (3000-8999) of the period tagged on either dimension, summed per account and the two raw
  codes: [{account_number, code_a, code_b, debit, credit}]. The IB entry and the year-end chain are left out. Read
  from ledger_tagset_days once the company is built, else from the ledger_dimension_entries locator, else from the
  lines. Refuses one dimension on both axes (22023)."""
  raise PortStub("function:get_dimension_cross_buckets")


async def get_dimension_cross_lines(
  session: AsyncSession,
  company_id: UUID,
  fiscal_period_id: UUID,
  dim_a: str,
  code_a: str | None,
  dim_b: str,
  code_b: str | None,
  account_from: str | None,
  account_to: str | None,
  from_date: date | None,
  to_date: date | None,
  after_date: date | None,
  after_voucher: int | None,
  after_line_id: UUID | None,
  limit: int,
) -> dict[str, Any]:
  """One page of the lines behind a cell of the cross report, in (entry_date, voucher_number, line_id) order after
  the keyset: {lines: [{line_id, journal_entry_id, entry_date, voucher_number, account_number, debit_amount,
  credit_amount, dimensions}], has_more}. Codes compare trimmed as JavaScript trims; NULL is the untagged row or
  column."""
  raise PortStub("function:get_dimension_cross_lines")


async def get_dimension_pnl_buckets(
  session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, dim_no: str, from_date: date | None, to_date: date | None
) -> list[dict[str, Any]]:
  """The posted lines of the period tagged on one dimension, summed per account and code: [{account_number, code,
  debit, credit}], the IB entry and the year-end chain left out."""
  raise PortStub("function:get_dimension_pnl_buckets")
