"""Verifikationsserie per bankkonto (port of lib/bookkeeping/cash-account-voucher-series.ts, ported early by
bookkeeping.api.02 for GET /bookkeeping/voucher-sequences/next).

Resolution order for an entry booked from a bank transaction:
  1. explicit voucher_series in the request (the booking dialog's picker)
  2. cash_accounts.voucher_series of the transaction's account (this module)
  3. company_settings.default_voucher_series_per_source_type (engine)
  4. 'A' (engine)

This covers step 2 only: None whenever there is no override, so callers let the engine handle 3 and 4. A lookup
failure is None too: a broken override never blocks a booking.
"""

import re
from collections.abc import Mapping
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message

log = structlog.get_logger("cash-account-voucher-series")

_SERIES_LETTER = re.compile(r"[A-Z]")


def cash_account_series_override(account: Mapping[str, Any] | None) -> str | None:
  """The override letter of a cash account row, or None."""
  value = account.get("voucher_series") if account else None
  return value if isinstance(value, str) and _SERIES_LETTER.fullmatch(value) else None


async def resolve_cash_account_voucher_series(session: AsyncSession, company_id: UUID | str, cash_account_id: str | None) -> str | None:
  """The series override of one of the company's cash accounts; None when the account is unknown, has no override,
  or the read fails (logged: the entry then lands in the per-type default)."""
  if not cash_account_id:
    return None
  try:
    async with session.begin_nested():
      rows = (
        (
          await session.execute(
            text("SELECT voucher_series FROM cash_accounts WHERE company_id = :c AND id = CAST(CAST(:id AS text) AS uuid)"),
            {"c": str(company_id), "id": cash_account_id},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    log.warning(
      "cash_accounts voucher_series lookup failed; using per-type default",
      companyId=str(company_id),
      cashAccountId=cash_account_id,
      error=pg_error_message(e),
    )
    return None
  return cash_account_series_override(rows[0] if len(rows) == 1 else None)
