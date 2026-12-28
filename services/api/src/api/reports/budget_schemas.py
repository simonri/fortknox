"""The request contracts of the budget operations (port of src/lib/budgets/schemas.ts), shared by the dashboard, v1 and MCP doors.
Amounts are in the SIE sign the budget keeps (debit positive, as #PBUDGET): a revenue budget on class 3 is negative."""

from typing import Annotated, Any, Literal

from api.accounts.bas_data.result_accounts import is_resultatkonto
from api.common.api_schemas._shared import AccountNumber, Uuid, one_of
from api.common.zod import OMIT, RefineCtx, ZBool, ZCoerceInt, ZMoney, ZNumber, ZodModel, ZString, gte, lte, max_len, min_len, refine, regex, trim, zod_refine
from api.dimensions.service import DimensionsBagSchema
from api.reports.budget_months import is_budget_month

# Resultatkonton only: budgets are P&L only.
type BudgetAccount = Annotated[AccountNumber, refine(is_resultatkonto, "A budget covers resultatkonton 3000-8999 only.")]
type BudgetMonth = Annotated[ZString, refine(is_budget_month, "Expected a month as YYYY-MM.")]
type SieAmount = Annotated[ZMoney, refine(lambda n: abs(n) < 1e13, "Amount out of range.")]
type BudgetName = Annotated[ZString, trim(), min_len(1), max_len(100)]
# A boolean over MCP, the strings 'true'/'false' in a query string.
type QueryBoolean = Annotated[Any, one_of((True, False, "true", "false"))]


class ListBudgetsInput(ZodModel):
  fiscal_period_id: Uuid = OMIT
  include_archived: QueryBoolean = OMIT


class GetBudgetInput(ZodModel):
  budget_id: Uuid
  account_number: BudgetAccount = OMIT
  # Lines per page (default 1000) and lines to skip.
  limit: Annotated[ZCoerceInt, gte(1), lte(1000)] = OMIT
  offset: Annotated[ZCoerceInt, gte(0)] = OMIT


class CreateBudgetInput(ZodModel):
  fiscal_period_id: Uuid
  name: BudgetName
  # The year's default budget is the one reports read. Omitted: the default when the year has none yet.
  is_default: ZBool = OMIT


class UpdateBudgetInput(ZodModel):
  budget_id: Uuid
  name: BudgetName = OMIT
  is_default: ZBool = OMIT
  # True archives it (read-only, never the default); False restores it.
  archived: ZBool = OMIT

  @zod_refine
  def _something_to_change(self) -> Any:
    ctx = RefineCtx()
    if self.name is None and self.is_default is None and self.archived is None:
      ctx.add("Send at least one of name, is_default, archived.")
    ctx.done()
    return self


class DeleteBudgetInput(ZodModel):
  budget_id: Uuid


class BudgetLineInput(ZodModel):
  account_number: BudgetAccount
  month: BudgetMonth
  # Omitted: the untagged line.
  dimensions: DimensionsBagSchema = OMIT
  # 0 removes the cell.
  amount: SieAmount


class UpsertBudgetLinesInput(ZodModel):
  budget_id: Uuid
  lines: Annotated[list[BudgetLineInput], min_len(1), max_len(5000)]


class CopyActualsInput(ZodModel):
  budget_id: Uuid
  # The year to copy from; omitted: the year before the budget's.
  source_fiscal_period_id: Uuid = OMIT
  percent_change: Annotated[ZNumber, gte(-100), lte(1000)] = OMIT
  # Copies only the actuals tagged with this bag, into lines tagged the same.
  dimensions: DimensionsBagSchema = OMIT
  account_numbers: Annotated[list[BudgetAccount], min_len(1), max_len(500)] = OMIT


class SpreadInput(ZodModel):
  budget_id: Uuid
  account_number: BudgetAccount
  # The yearly amount.
  amount: SieAmount
  # last_year: in proportion to last year's months on the account.
  method: Literal["even", "last_year"] = OMIT
  dimensions: DimensionsBagSchema = OMIT
  source_fiscal_period_id: Uuid = OMIT


class BudgetVsActualInput(ZodModel):
  # The budget to compare; omitted: the default budget of fiscal_period_id.
  budget_id: Uuid = OMIT
  fiscal_period_id: Uuid = OMIT
  from_month: BudgetMonth = OMIT
  to_month: BudgetMonth = OMIT
  dim_no: Annotated[ZString, regex(r"^[1-9][0-9]*$")] = OMIT
  dim_code: Annotated[ZString, min_len(1), max_len(40)] = OMIT

  @zod_refine
  def _what_goes_together(self) -> Any:
    ctx = RefineCtx()
    if not self.budget_id and not self.fiscal_period_id:
      ctx.add("Send budget_id or fiscal_period_id.", ["budget_id"])
    if (self.dim_no is None) != (self.dim_code is None):
      ctx.add("dim_no and dim_code go together.", ["dim_code"])
    if self.from_month and self.to_month and self.from_month > self.to_month:
      ctx.add("to_month is before from_month.", ["to_month"])
    ctx.done()
    return self


class BudgetGridInput(ZodModel):
  """Which lines the dashboard grid shows. untagged: those without a tag; tag: those tagged exactly dim_no = dim_code; sum: every
  line summed per account and month, read-only. Omitted: sum when the budget has tagged lines, else untagged."""

  budget_id: Uuid
  mode: Literal["untagged", "tag", "sum"] = OMIT
  dim_no: Annotated[ZString, regex(r"^[1-9][0-9]{0,3}$")] = OMIT
  dim_code: Annotated[ZString, min_len(1), max_len(40), regex(r'^[^"{}]+$')] = OMIT

  @zod_refine
  def _what_goes_together(self) -> Any:
    ctx = RefineCtx()
    if (self.dim_no is None) != (self.dim_code is None):
      ctx.add("dim_no and dim_code go together.", ["dim_code"])
    if self.mode == "tag" and self.dim_no is None:
      ctx.add("mode tag needs dim_no and dim_code.", ["dim_no"])
    ctx.done()
    return self


# How a spreadsheet writes its amounts; a SIE file is always debit positive. revenue_positive: as the resultatrapport.
type BudgetImportSign = Literal["debit_positive", "revenue_positive"]


class ImportBudgetOptions(ZodModel):
  """The options of a budget import; the file itself travels beside them."""

  # Omitted: read from the file (revenue positive on class 3 means revenue_positive).
  sign: BudgetImportSign = OMIT
  # True: cells the file leaves out are removed. Otherwise the file's cells are written over the budget and other cells stay.
  replace: ZBool = OMIT
