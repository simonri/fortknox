"""The import of a budget file (src/lib/import/budget/import-budget.ts, import_export.api.19): the seam the budget doors call."""

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.port_stub import PortStub


async def import_budget_file(
  ctx: OperationContext, *, budget_id: str, filename: str, content: bytes, sign: str | None, replace: bool | None, dry_run: bool
) -> OperationOutcome:
  """importBudgetFile: the file's plan (SIE #PBUDGET or a spreadsheet) as `preview` on a dry run, else saved in one call and
  answered as `data` (the save's counts and the plan's summary)."""
  raise PortStub("src/lib/import/budget/import-budget.ts:importBudgetFile")
