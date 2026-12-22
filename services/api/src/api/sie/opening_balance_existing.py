"""The fiscal year's one ingående balans (port of src/lib/import/opening-balance/existing.ts; ported ahead by
bookkeeping.delta.28 for the year-end close, import_export.api.19 closes the file)."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.user_facing import user_facing

# The registry code a refused second IB answers with.
OPENING_BALANCE_EXISTS_CODE = "OB_PERIOD_ALREADY_HAS_BALANCES"


@dataclass(frozen=True, slots=True)
class ExistingOpeningBalance:
  # None only when the year is flagged as having an IB but names no entry.
  journal_entry_id: str | None
  voucher_label: str | None
  # True when fiscal_periods.opening_balance_entry_id points at this entry: only then can
  # gnubok_correct_opening_balances replace it.
  linked: bool


def _label(series: str | None, number: int | None) -> str | None:
  return format_voucher({"voucher_series": series, "voucher_number": number}, separator="-") if number else None


async def find_existing_opening_balance(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str) -> ExistingOpeningBalance | None:
  """findExistingOpeningBalance: the year's existing ingående balans, or None when it has none.

  Two sources, because neither alone is proof: the period pointer is set by the IB flows and the year-end close, while
  an IB booked as a voucher, or one a replaced SIE import left behind, is a posted source_type 'opening_balance' entry
  with no pointer. A reversed IB is not counted, so storno then a new IB stays possible. Raises on a failed read, so
  callers fail closed against a duplicate IB."""
  params = {"c": str(company_id), "p": str(fiscal_period_id)}
  try:
    async with session.begin_nested():
      pointer = (
        (
          await session.execute(
            text("""
              SELECT p.opening_balances_set, p.opening_balance_entry_id, e.voucher_series, e.voucher_number
                FROM fiscal_periods p
                LEFT JOIN journal_entries e ON e.id = p.opening_balance_entry_id
               WHERE p.id = CAST(:p AS text)::uuid AND p.company_id = :c
            """),
            params,
          )
        )
        .mappings()
        .one_or_none()
      )
      if pointer is not None and pointer["opening_balance_entry_id"]:
        return ExistingOpeningBalance(str(pointer["opening_balance_entry_id"]), _label(pointer["voucher_series"], pointer["voucher_number"]), linked=True)
      first = (
        (
          await session.execute(
            text("""
              SELECT id, voucher_series, voucher_number FROM journal_entries
               WHERE company_id = :c AND fiscal_period_id = CAST(:p AS text)::uuid AND source_type = 'opening_balance' AND status = 'posted'
               ORDER BY voucher_number ASC LIMIT 1
            """),
            params,
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError as e:
    raise RuntimeError(pg_error_message(e)) from e
  if first is not None:
    return ExistingOpeningBalance(str(first["id"]), _label(first["voucher_series"], first["voucher_number"]), linked=False)
  if pointer is not None and pointer["opening_balances_set"]:
    return ExistingOpeningBalance(None, None, linked=False)
  return None


def existing_opening_balance_message(existing: ExistingOpeningBalance) -> str:
  """Swedish refusal for a second IB in a year that already has one: every report reads it as one IB plus one movement
  of the same balances, so the year's balances count twice."""
  which = f" (verifikation {existing.voucher_label})" if existing.voucher_label else ""
  remedy = (
    "Ändra den med gnubok_correct_opening_balances, eller makulera den med gnubok_reverse_journal_entry och bokför sedan en ny."
    if existing.linked
    else "Makulera den med gnubok_reverse_journal_entry och bokför sedan en ny."
  )
  return (
    f"Räkenskapsåret har redan en ingående balans{which}. "
    + "En andra IB-verifikation läses av rapporterna som IB plus en rörelse med samma belopp, så saldona räknas dubbelt. "
    + remedy
  )


class OpeningBalanceExistsError(Exception):
  """A second IB refused. Carries the existing one; its Swedish sentence is the message every door shows (409)."""

  code = OPENING_BALANCE_EXISTS_CODE

  def __init__(self, existing: ExistingOpeningBalance) -> None:
    super().__init__(existing_opening_balance_message(existing))
    self.existing = existing
    user_facing(self, OPENING_BALANCE_EXISTS_CODE)


async def assert_no_opening_balance(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str) -> None:
  """assertNoOpeningBalance: the one question every IB writer asks before it draws a voucher number. Raises
  OpeningBalanceExistsError on a hit, and the read's own error on a failed read."""
  existing = await find_existing_opening_balance(session, company_id, fiscal_period_id)
  if existing is not None:
    raise OpeningBalanceExistsError(existing)


async def link_opening_balance(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str, entry_id: str) -> str | None:
  """linkOpeningBalance: point the year at its posted IB and flag it, as every IB writer must. Returns the update's
  error message for the caller to report; the IB itself is posted either way."""
  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          UPDATE fiscal_periods SET opening_balance_entry_id = CAST(:e AS text)::uuid, opening_balances_set = true
           WHERE id = CAST(:p AS text)::uuid AND company_id = :c
        """),
        {"e": entry_id, "p": str(fiscal_period_id), "c": str(company_id)},
      )
  except DBAPIError as e:
    return pg_error_message(e)
  return None
