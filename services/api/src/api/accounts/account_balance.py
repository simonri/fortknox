"""The balance of one account at the end of a day (port of src/lib/bookkeeping/account-balance.ts, ledger.api.09)."""

from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.account_ib_floor import account_ib_floor
from api.common.js_error import database_error_fields
from api.reconciliation.gl_balance import sum_account_balance


async def _opening_balance_floor_date(session: AsyncSession, company_id: UUID | str, account_number: str, cutoff_date: str) -> str | None:
  """The date of findOpeningBalanceFloor (lib/bookkeeping/ledger-balance.ts at the pin): the latest ingående balans on
  the account on or before the cutoff, read through the account_ib_floor RPC. Raises on a read failure with the TS's
  message: the floor decides what the balance is, so a caller must not guess it."""
  try:
    async with session.begin_nested():
      floor = await account_ib_floor(session, UUID(str(company_id)), account_number, date.fromisoformat(cutoff_date))
  except DBAPIError as error:
    fields = database_error_fields(error)
    raise RuntimeError(f"Kunde inte läsa ingående balans: {fields['message'] if fields else error}") from error
  return floor.floor_date.isoformat() if floor is not None else None


async def account_balance_through(session: AsyncSession, company_id: UUID | str, account_number: str, day: str) -> Decimal | None:
  """The balance (debit minus credit) of one account at the end of `day`: its latest ingående balans on or before the
  day plus everything booked from that day on, or all history when the account never had an IB. The one read for
  "what stands on this account on a day" outside the reports, which get the same figure from the trial balance.

  A sum over every posting counts each year an IB restates once more: the owner loan register read a 50 000 kr loan
  as 100 000 after the first year-end, and the onboarding summary read a skattekonto of 6 000 kr as 13 000 after two
  imported years.

  None when the lines cannot be read (never 0: 0 is a balance claim). Raises when the IB cannot be read: without the
  floor there is no balance to state."""
  floor_date = await _opening_balance_floor_date(session, company_id, account_number, day)
  return await sum_account_balance(session, company_id, account_number, from_date=floor_date, cutoff_date=day)
