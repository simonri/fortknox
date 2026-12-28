"""The income statement measures (port of src/lib/measures/definitions.ts): nettoomsättning and rörelsekostnader over a range,
and the result from the fiscal year's first day to a date, each read off the resultaträkning."""

# ruff: noqa: E501 - the definitions and sentences are kept on one line, verbatim from the TS

from collections.abc import Callable, Iterable, Mapping
from decimal import Decimal
from typing import Any, Literal, NamedTuple

from api.money import round_ore
from api.reports.data_status import build_report_data_status
from api.reports.income_definitions import NETTOOMSATTNING_RANGES, in_account_ranges
from api.reports.income_statement import generate_income_statement
from api.reports.measures.explain import flatten_lines, ledger_for_accounts, printed, ties_out
from api.reports.measures.params import require_fiscal_period_containing
from api.reports.measures.types import (
  AsOfScope,
  MeasureBreakdown,
  MeasureComputed,
  MeasureContext,
  MeasureContributor,
  MeasureDefinition,
  MeasureEquals,
  MeasureFiscalPeriod,
  PeriodScope,
)

_ZERO = Decimal(0)


class IncomeSource(NamedTuple):
  """The resultaträkning over the range, exactly as /reports/income-statement builds it."""

  fiscal_period: MeasureFiscalPeriod
  from_date: str | None
  to_date: str | None
  report: Mapping[str, Any]


class IncomePart(NamedTuple):
  """One income statement row as a contributor, with the side its amount is read on and its sign in the measure (an expense
  counts negative in the result)."""

  contributor: MeasureContributor
  side: Literal["credit", "debit"]
  sign: Literal[1, -1]


async def _computed(
  ctx: MeasureContext, fiscal_period: MeasureFiscalPeriod, from_date: str | None, to_date: str | None, figure: str
) -> MeasureComputed[IncomeSource]:
  period_id = fiscal_period["id"]
  report = await generate_income_statement(ctx.session, ctx.company_id, period_id, from_date=from_date, to_date=to_date)
  end = to_date or fiscal_period["period_end"]
  return MeasureComputed(
    {
      "value": report[figure],
      "count": None,
      "as_of": end,
      "period": {"start": from_date or fiscal_period["period_start"], "end": end, "fiscal_period_id": period_id},
      "caveats": [],
      "data_status": await build_report_data_status(ctx.session, ctx.company_id, period_id=period_id, from_date=from_date, to_date=to_date),
    },
    IncomeSource(fiscal_period, from_date, to_date, report),
  )


def _section_parts(
  sections: Iterable[Mapping[str, Any]], side: Literal["credit", "debit"], sign: Literal[1, -1], keep: Callable[[str], bool] = lambda _: True
) -> list[IncomePart]:
  """sectionParts: the rows of the report's sections. A row's amount is on its section's side: credit minus debit for revenue
  and finansiella poster, debit minus credit for expenses."""
  return [
    IncomePart({"kind": "account", "account_number": row["account_number"], "name": row["account_name"], "amount": round_ore(sign * row["amount"])}, side, sign)
    for section in sections
    for row in section["rows"]
    if keep(row["account_number"])
  ]


async def _breakdown(ctx: MeasureContext, computed: MeasureComputed[IncomeSource], parts: list[IncomePart]) -> MeasureBreakdown:
  """The tie-out: each account's huvudbok lines in the range, bokslut entries left out as the resultaträkning leaves them out,
  equal its row; the contributors add up to the value."""
  source, value = computed.source, computed.result["value"]
  accounts = [part.contributor["account_number"] for part in parts]
  ledgers = await ledger_for_accounts(ctx, source.fiscal_period["id"], accounts, from_date=source.from_date, to_date=source.to_date, exclude_year_end=True)
  problems = []
  for contributor, side, sign in parts:
    number = contributor["account_number"]
    lines = ledgers[number].lines if number in ledgers else []
    debit_minus_credit = sum((line["debit"] - line["credit"] for line in lines), _ZERO)
    net = debit_minus_credit if side == "debit" else -debit_minus_credit
    row_amount = sign * contributor["amount"]
    if not ties_out(net, row_amount, len(lines) + 1):
      problems.append(f"account {number}: huvudbok lines {printed(round_ore(net))} vs report row {printed(row_amount)}")
  contributors = [part.contributor for part in parts]
  total = sum((c["amount"] for c in contributors), _ZERO)
  if not ties_out(total, value, len(contributors)):
    problems.append(f"contributors sum {printed(round_ore(total))} vs value {printed(value)}")
  return MeasureBreakdown(contributors, {"kind": "journal_lines", "items": flatten_lines(ledgers.values())}, problems)


def _income_statement_equals(figure: str) -> MeasureEquals:
  return {"report": "Resultaträkning", "figure": figure, "v1_path": "/reports/income-statement", "mcp_tool": "gnubok_get_income_statement"}


async def _net_revenue(ctx: MeasureContext, scope: PeriodScope) -> MeasureComputed[IncomeSource]:
  return await _computed(ctx, scope.fiscal_period, scope.from_date, scope.to_date, "nettoomsattning")


async def _explain_net_revenue(ctx: MeasureContext, _scope: PeriodScope, computed: MeasureComputed[IncomeSource]) -> MeasureBreakdown:
  sections = computed.source.report["revenue_sections"]
  return await _breakdown(ctx, computed, _section_parts(sections, "credit", 1, lambda account: in_account_ranges(account, NETTOOMSATTNING_RANGES)))


NET_REVENUE = MeasureDefinition(
  id="net_revenue",
  name_sv="Omsättning (nettoomsättning)",
  name_en="Net revenue (nettoomsättning)",
  definition="Nettoomsättning over the range: sales including egna uttag, fakturerade kostnader and sidointäkter, net of intäktskorrigeringar (BAS 3000-3799), excluding VAT, before bokslut entries. Not other operating income (aktiverat arbete, övriga rörelseintäkter). Range: period_id and optional from_date/to_date inside it; default the fiscal year that contains today.",
  definition_sv="Nettoomsättning för perioden: försäljning inklusive egna uttag, fakturerade kostnader och sidointäkter, minus intäktskorrigeringar (BAS 3000-3799), exklusive moms, före bokslutstransaktioner. Övriga rörelseintäkter ingår inte. Standard: räkenskapsåret som omfattar dagens datum.",
  dimension="period",
  equals=_income_statement_equals("nettoomsattning, same period_id/from_date/to_date"),
  compute=_net_revenue,
  explain=_explain_net_revenue,
)


async def _operating_expenses(ctx: MeasureContext, scope: PeriodScope) -> MeasureComputed[IncomeSource]:
  return await _computed(ctx, scope.fiscal_period, scope.from_date, scope.to_date, "total_expenses")


async def _explain_operating_expenses(ctx: MeasureContext, _scope: PeriodScope, computed: MeasureComputed[IncomeSource]) -> MeasureBreakdown:
  return await _breakdown(ctx, computed, _section_parts(computed.source.report["expense_sections"], "debit", 1))


OPERATING_EXPENSES = MeasureDefinition(
  id="operating_expenses",
  name_sv="Kostnader (rörelsekostnader)",
  name_en="Operating expenses",
  definition="Operating expenses over the range: every expense account of the operating result (BAS classes 4-7: goods, external costs, personnel, depreciation booked outside bokslut), debit minus credit, excluding VAT, before bokslut entries. Not finansiella poster (interest) or skatt. Range: period_id and optional from_date/to_date inside it; default the fiscal year that contains today.",
  definition_sv="Rörelsekostnader för perioden: alla kostnadskonton i rörelseresultatet (BAS klass 4-7), debet minus kredit, exklusive moms, före bokslutstransaktioner. Finansiella poster och skatt ingår inte. Standard: räkenskapsåret som omfattar dagens datum.",
  dimension="period",
  equals=_income_statement_equals("total_expenses, same period_id/from_date/to_date"),
  compute=_operating_expenses,
  explain=_explain_operating_expenses,
)


async def _result_to_date(ctx: MeasureContext, scope: AsOfScope) -> MeasureComputed[IncomeSource]:
  return await _computed(ctx, await require_fiscal_period_containing(ctx, scope.as_of), None, scope.as_of, "net_result")


async def _explain_result_to_date(ctx: MeasureContext, _scope: AsOfScope, computed: MeasureComputed[IncomeSource]) -> MeasureBreakdown:
  report = computed.source.report
  parts = [
    *_section_parts(report["revenue_sections"], "credit", 1),
    *_section_parts(report["expense_sections"], "debit", -1),
    # Finansiella poster are read credit minus debit (the 'mixed' sections).
    *_section_parts(report["financial_sections"], "credit", 1),
  ]
  return await _breakdown(ctx, computed, parts)


RESULT_TO_DATE = MeasureDefinition(
  id="result_to_date",
  name_sv="Resultat hittills i år",
  name_en="Result year to date",
  definition="Result of the fiscal year from its first day to the end of as_of_date: operating income minus operating expenses plus finansiella poster (BAS 3000-8989), before bokslut entries (skatt, bokslutsdispositioner and year-end depreciation are not deducted), so it is not årets resultat once bokslut is booked. as_of_date defaults to today.",
  definition_sv="Räkenskapsårets resultat från första dagen till och med as_of_date: rörelseintäkter minus rörelsekostnader plus finansiella poster (BAS 3000-8989), före bokslutstransaktioner (skatt och bokslutsdispositioner är inte avdragna). Standard: dagens datum.",
  dimension="as_of",
  equals=_income_statement_equals("net_result with period_id = the fiscal year containing as_of and to_date = as_of"),
  compute=_result_to_date,
  explain=_explain_result_to_date,
)
