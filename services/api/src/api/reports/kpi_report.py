"""The KPI report (nyckeltal) of one fiscal period, one implementation behind the dashboard route and the v1 operation reports.kpi
(port of src/lib/reports/kpi-report.ts)."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.migration_providers import service as migration
from api.money import round_ore
from api.reports import income_statement, kpi, kpi_aggregates, ledgers, monthly_breakdown, trial_balance
from api.reports.repository import ReportRepository

_ZERO = Decimal(0)
_TOP_EXPENSE_ACCOUNTS = 5


async def generate_kpi_report(ctx: OperationContext, period_id: str, *, dimensions: dict[str, str] | None = None) -> OperationOutcome:
  """generateKpiReport: the KPIReport, or FISCAL_PERIOD_NOT_FOUND / REPORT_GENERATION_FAILED.

  The dimension filter applies to the result side only (net result, revenue and expenses, months, expense composition). Cash, VAT,
  receivables and the supplier and invoice figures stay company-wide: a "cash position" of one project would be silently wrong.
  The view hides those tiles under a filter."""
  period = await ReportRepository(ctx.session).fiscal_period(ctx.company_id, period_id)
  if period is None:
    return OperationOutcome(ok=False, code="FISCAL_PERIOD_NOT_FOUND", details={"period_id": period_id})
  try:
    return OperationOutcome(ok=True, data=await _build(ctx, period, dimensions))
  except Exception as error:
    ctx.log.error("kpi report generation failed", error=str(error), periodId=period_id)  # noqa: TRY400 - log.error, as the TS logged it
    return OperationOutcome(ok=False, code="REPORT_GENERATION_FAILED")


async def _build(ctx: OperationContext, period: Mapping[str, Any], dimensions: dict[str, str] | None) -> dict[str, Any]:
  session, company_id = ctx.session, ctx.company_id
  start, end = period["period_start"], period["period_end"]
  if dimensions:
    statement, rows, expense_rows, months = await _filtered_ledger(ctx, str(period["id"]), dimensions)
  else:
    statement, rows, months = await _ledger(ctx, period)
    expense_rows = rows
  overrides = await kpi.fetch_kpi_account_overrides(session, company_id)
  # As they stood at the end of a past period, never today's in last year's report.
  receivables = await ledgers.generate_ar_ledger(session, company_id, kpi.kpi_receivables_as_of(end))
  payment_days = await kpi.fetch_payment_days_in_range(session, company_id, start, end)
  supplier_invoices = await kpi.fetch_top_supplier_invoices(session, company_id, start, end)
  if supplier_invoices["error"]:
    # Logged, or an empty list would pass for "no supplier invoices".
    ctx.log.error("kpi top suppliers query failed", error=supplier_invoices["error"]["message"])
  top = kpi.aggregate_top_suppliers(supplier_invoices["data"] or [])
  return {
    "netResult": statement["net_result"],
    "cashPosition": kpi.calculate_cash_position(rows, overrides.get("cashPosition")),
    "outstandingReceivables": receivables["total_outstanding"],
    "overdueReceivables": receivables["total_overdue"],
    "vatLiability": kpi.calculate_vat_liability(rows, overrides.get("vatLiability")),
    "totalRevenue": statement["total_revenue"],
    "totalExpenses": statement["total_expenses"],
    "grossMargin": kpi.calculate_gross_margin(statement),
    "expenseRatio": kpi.calculate_expense_ratio(statement),
    "avgPaymentDays": kpi.average_payment_days(payment_days),
    "periodComplete": period["is_closed"],
    "months": months["months"],
    "period": {"start": start, "end": end},
    **_expenses(expense_rows),
    "topSuppliers": top["suppliers"],
    "topSuppliersUnconvertedFxCount": top["unconvertedFxCount"],
  }


async def _ledger(ctx: OperationContext, period: Mapping[str, Any]) -> tuple[dict[str, Any], list[trial_balance.TrialBalanceRow], dict[str, Any]]:
  """The income statement, the company's trial balance rows and the months, from the period's aggregates."""
  session, company_id = ctx.session, ctx.company_id
  ob_entry_id = period["opening_balance_entry_id"]
  aggregates = await kpi_aggregates.fetch_kpi_aggregates(session, company_id, period["id"], ob_entry_id)
  prior = None if ob_entry_id else await migration.compute_prior_opening_balances(session, company_id, period["period_start"])
  chart = await trial_balance.fetch_trial_balance_chart(session, company_id)
  names = {a["account_number"]: {"name": a["account_name"], "class": a["account_class"]} for a in chart}
  opening = kpi_aggregates.build_opening_balances(aggregates, prior)
  before_closing = kpi_aggregates.build_trial_balance_rows(opening, aggregates["tb_ex_year_end"], names)
  return (
    income_statement.build_income_statement_from_rows(before_closing),
    kpi_aggregates.build_trial_balance_rows(opening, aggregates["tb"], names),
    monthly_breakdown.assemble_monthly_breakdown(period["period_start"], period["period_end"], monthly_breakdown.month_buckets(aggregates)),
  )


async def _filtered_ledger(
  ctx: OperationContext, period_id: str, dimensions: dict[str, str]
) -> tuple[dict[str, Any], list[trial_balance.TrialBalanceRow], list[trial_balance.TrialBalanceRow], dict[str, Any]]:
  """The filtered income statement, the company's own trial balance rows, the filtered ones and the filtered months. 'include', as
  the unfiltered path's `tb`: the expense composition of a closed year is blank in both (#1051)."""
  session, company_id = ctx.session, ctx.company_id
  statement = await income_statement.generate_income_statement(session, company_id, period_id, dimensions=dimensions)
  whole = await trial_balance.generate_trial_balance(session, company_id, period_id, closing_entry="include")
  filtered = await trial_balance.generate_trial_balance(session, company_id, period_id, closing_entry="include", dimensions=dimensions)
  months = await monthly_breakdown.generate_monthly_breakdown(session, company_id, period_id, dimensions=dimensions)
  return statement, whole["rows"], filtered["rows"], months


def _expenses(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
  """The expense accounts (classes 4-7, debit normal): what each class adds up to and the accounts that cost the most. An account
  with a credit balance (a rare reclassification) is left out of both, so the donut can be drawn."""
  composition = {f"class{number}": _ZERO for number in range(4, 8)}
  accounts = []
  for row in rows:
    amount = row["closing_debit"] - row["closing_credit"]
    if row["account_class"] not in (4, 5, 6, 7) or amount <= 0:
      continue
    composition[f"class{row['account_class']}"] += amount
    accounts.append({"account_number": row["account_number"], "account_name": row["account_name"], "total": round_ore(amount)})
  accounts = sorted((a for a in accounts if a["total"] > 0), key=lambda a: -a["total"])[:_TOP_EXPENSE_ACCOUNTS]
  return {"expenseComposition": {name: round_ore(amount) for name, amount in composition.items()}, "topExpenseAccounts": accounts}
