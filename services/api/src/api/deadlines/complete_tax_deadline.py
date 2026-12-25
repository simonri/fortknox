"""Mark a system-generated tax deadline completed from an external signal: a declaration was generated, filed or decided
(port of src/lib/deadlines/complete-tax-deadline.ts).

Deadline completion is a courtesy on top of the filing flow, never part of it: this logs failures and returns instead of
raising, so a broken deadline row can never block a submission to Skatteverket.
"""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message
from api.common.logger import create_logger

log = create_logger("complete-tax-deadline")


async def complete_tax_deadline(
  session: AsyncSession, company_id: UUID | str, tax_deadline_types: Sequence[str], tax_period: str, new_status: Literal["submitted", "confirmed"]
) -> int:
  """How many deadlines were completed.

  `tax_period` must use the deadline generator's format (tax/deadline_generator): `YYYY-MM` for monthly, `YYYY-QN` for
  quarterly, `YYYY` for annual. Build it from the caller's own period params; do not reverse-parse Skatteverket's
  redovisningsperiod strings.

  Pass every deadline type that can represent the filing (e.g. both `moms_monthly` and `moms_quarterly` for a VAT
  filing): the company's settings decide which one exists, and the type filter makes the wrong one a no-op."""
  result = await attempt(
    session,
    """
      UPDATE deadlines SET is_completed = true, completed_at = :now, status = :status, status_changed_at = :now
       WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND tax_deadline_type = ANY(CAST(:types AS text[])) AND tax_period = :period
         AND is_completed = false
      RETURNING id
    """,
    {"now": datetime.now(UTC), "status": new_status, "c": str(company_id), "types": list(tax_deadline_types), "period": tax_period},
  )
  if result.error is not None:
    # No caller retries (the filing that triggered this is already recorded), so the deadline stays open while the filing
    # is done: an error, so it reaches error tracking (accounted#115). Still never a raise.
    log.error(
      "Failed to auto-complete tax deadline",
      {
        "companyId": str(company_id),
        "taxDeadlineTypes": list(tax_deadline_types),
        "taxPeriod": tax_period,
        "error": db_message(result.error),
      },
    )
    return 0
  return len(result.rows)
