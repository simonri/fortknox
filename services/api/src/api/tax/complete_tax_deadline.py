"""src/lib/deadlines/complete-tax-deadline.ts, ported ahead by skatteverket.api.01 (stubs/skatteverket.csv)."""

from collections.abc import Sequence
from typing import Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.common.logger import create_logger

log = create_logger("complete-tax-deadline")


async def complete_tax_deadline(
  session: AsyncSession, company_id: UUID | str, tax_deadline_types: Sequence[str], tax_period: str, new_status: Literal["submitted", "confirmed"]
) -> int:
  """Mark a system-generated tax deadline completed from an external signal (a declaration generated, filed or decided), and
  answer how many were.

  A courtesy on top of the filing flow, never part of it: a failure is logged, not raised, so a broken deadline row never
  blocks a submission. `tax_period` is in the deadline generator's format (`YYYY-MM`, `YYYY-QN`, `YYYY`), built from the
  caller's own period. Pass every deadline type that can stand for the filing: the company's settings decide which exists."""
  try:
    async with session.begin_nested():
      result = await session.execute(
        text("""
          UPDATE deadlines SET is_completed = true, completed_at = clock_timestamp(), status = :status, status_changed_at = clock_timestamp()
          WHERE company_id = :c AND tax_deadline_type = ANY(CAST(:types AS text[])) AND tax_period = :period AND is_completed = false
          RETURNING id
        """),
        {"c": str(company_id), "types": list(tax_deadline_types), "period": tax_period, "status": new_status},
      )
      return len(result.all())
  except DBAPIError as e:
    # No caller retries (the filing that triggered this is already recorded): an error, so it reaches error tracking.
    log.error(  # noqa: TRY400 - the TS log.error
      "Failed to auto-complete tax deadline",
      {"companyId": str(company_id), "taxDeadlineTypes": list(tax_deadline_types), "taxPeriod": tax_period, "error": pg_error_message(e)},
    )
    return 0
