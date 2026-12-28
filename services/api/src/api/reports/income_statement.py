"""Resultaträkning (port of src/lib/reports/income-statement.ts): classes 3-8 per BAS group, before every bokslut entry."""

from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_data.result_accounts import is_arets_resultat_account
from api.money import js_round2, round_ore
from api.reports.income_definitions import (
  AKTIVERAT_ARBETE_RANGES,
  INCOME_STATEMENT_DEFINITIONS,
  NETTOOMSATTNING_RANGES,
  OVRIGA_RORELSEINTAKTER_RANGES,
  AccountRange,
  in_account_ranges,
)
from api.reports.trial_balance import TrialBalanceRow, generate_trial_balance

_ZERO = Decimal(0)
_VISIBLE = Decimal("0.005")

REVENUE_GROUPS: dict[str, str] = {
  "30": "Huvudintäkter",
  "31": "Momsfria intäkter",
  "32": "Förmåner",
  "33": "Försäljning tjänster utanför Sverige",
  "34": "Egna uttag",
  "35": "Fakturerade kostnader",
  "36": "Sidointäkter",
  "37": "Intäktskorrigeringar",
  "38": "Aktiverat arbete",
  "39": "Övriga rörelseintäkter",
}
EXPENSE_GROUPS: dict[str, str] = {
  "40": "Varor och material",
  "41": "Förändring lager",
  "42": "Sålda handelsvaror VMB",
  "43": "Råvaror och material",
  "44": "Inköp omvänd betalningsskyldighet",
  "45": "Inköp utlandet",
  "46": "Underentreprenader och legoarbeten",
  "47": "Erhållna rabatter",
  "48": "Andra produktionskostnader",
  "49": "Lagerförändringar",
  "50": "Lokalkostnader",
  "51": "Fastighetskostnader",
  "52": "Hyra av tillgångar",
  "53": "Energikostnader",
  "54": "Förbrukningsinventarier och förbrukningsmaterial",
  "55": "Reparation och underhåll",
  "56": "Transportkostnader",
  "57": "Frakter och transporter",
  "58": "Resekostnader",
  "59": "Reklam och PR",
  "60": "Övriga försäljningskostnader",
  "61": "Kontorsmateriel",
  "62": "Tele och post",
  "63": "Försäkringar och riskkostnader",
  "64": "Förvaltningskostnader",
  "65": "Övriga externa tjänster",
  "67": "Särskilt för ideella föreningar och stiftelser",
  "68": "Inhyrd personal",
  "69": "Övriga kostnader",
  "70": "Löner kollektivanställda",
  "72": "Löner tjänstemän/företagsledare",
  "73": "Kostnadsersättningar och förmåner",
  "74": "Pensionskostnader",
  "75": "Sociala avgifter",
  "76": "Övriga personalkostnader",
  "77": "Nedskrivningar",
  "78": "Avskrivningar",
  "79": "Övriga rörelsekostnader",
}
FINANCIAL_GROUPS: dict[str, str] = {
  "80": "Resultat andelar koncernföretag",
  "81": "Resultat andelar intresseföretag",
  "82": "Resultat övriga värdepapper",
  "83": "Ränteintäkter",
  "84": "Räntekostnader",
  "88": "Bokslutsdispositioner",
  "89": "Skatter och årets resultat",
}


async def generate_income_statement(
  session: AsyncSession,
  company_id: UUID | str,
  fiscal_period_id: UUID | str,
  *,
  from_date: str | None = None,
  to_date: str | None = None,
  dimensions: dict[str, str] | None = None,
) -> dict[str, Any]:
  """generateIncomeStatement: the IncomeStatementReport, its period left for the caller to fill. The year-end chain is out: the
  closing verifikat zeroes classes 3-8. With a from_date the trial balance rolls earlier activity into the opening columns, so
  the window's movements are summed, as the resultatrapport does; without one the closing columns are the same figures."""
  balance = await generate_trial_balance(
    session, company_id, fiscal_period_id, closing_entry="exclude-all-year-end", from_date=from_date, to_date=to_date, dimensions=dimensions
  )
  return build_income_statement_from_rows(balance["rows"], period_movements=bool(from_date))


def build_income_statement_from_rows(rows: Sequence[TrialBalanceRow], *, period_movements: bool = False) -> dict[str, Any]:
  """buildIncomeStatementFromRows: the report from trial balance rows the caller already holds, which must come from a trial
  balance without the year-end chain. `period_movements` is required when they were generated with a from_date."""

  def of_classes(*classes: int) -> list[TrialBalanceRow]:
    return [r for r in rows if r["account_class"] in classes]

  revenue = _sections(of_classes(3), REVENUE_GROUPS, "credit", "Övriga intäkter", period_movements)
  expenses = _sections(of_classes(4, 5, 6, 7), EXPENSE_GROUPS, "debit", "Övriga kostnader", period_movements)
  # Årets resultat (8990-8999) stays out: an omföring to 2099 through it would cancel the computed result.
  financial_rows = [r for r in of_classes(8) if not is_arets_resultat_account(r["account_number"])]
  financial = _sections(financial_rows, FINANCIAL_GROUPS, "mixed", "Övriga finansiella poster", period_movements)

  total_revenue, total_expenses, total_financial = (sum((s["subtotal"] for s in sections), _ZERO) for sections in (revenue, expenses, financial))
  # Summed from the sections' rounded rows, so the three lines always add up to total_revenue.
  revenue_rows = [row for section in revenue for row in section["rows"]]

  def sum_ranges(ranges: Sequence[AccountRange]) -> Decimal:
    return round_ore(sum((row["amount"] for row in revenue_rows if in_account_ranges(row["account_number"], ranges)), _ZERO))

  return {
    "revenue_sections": [s for s in revenue if s["rows"]],
    "total_revenue": js_round2(total_revenue),
    "expense_sections": [s for s in expenses if s["rows"]],
    "total_expenses": js_round2(total_expenses),
    "financial_sections": [s for s in financial if s["rows"]],
    "total_financial": js_round2(total_financial),
    "net_result": js_round2(total_revenue - total_expenses + total_financial),
    "nettoomsattning": sum_ranges(NETTOOMSATTNING_RANGES),
    "aktiverat_arbete": sum_ranges(AKTIVERAT_ARBETE_RANGES),
    "ovriga_rorelseintakter": sum_ranges(OVRIGA_RORELSEINTAKTER_RANGES),
    "rorelseresultat": round_ore(total_revenue - total_expenses),
    "definitions": INCOME_STATEMENT_DEFINITIONS,
    "period": {"start": "", "end": ""},
  }


def _sections(
  rows: Iterable[TrialBalanceRow], groups: Mapping[str, str], normal_balance: Literal["debit", "credit", "mixed"], fallback_title: str, period_movements: bool
) -> list[dict[str, Any]]:
  """buildSections: every row in exactly one section, by its two-digit group or in the catch-all, so no account is ever missing
  from the totals."""
  by_group: dict[str, list[dict[str, Any]]] = {}
  for r in rows:
    net = r["period_credit"] - r["period_debit"] if period_movements else r["closing_credit"] - r["closing_debit"]
    code = r["account_number"][:2]
    by_group.setdefault(code if code in groups else "", []).append(
      {"account_number": r["account_number"], "account_name": r["account_name"], "amount": js_round2(-net if normal_balance == "debit" else net)}
    )
  return [
    {
      "title": title,
      "rows": [r for r in by_group[code] if abs(r["amount"]) > _VISIBLE],
      "subtotal": js_round2(sum((r["amount"] for r in by_group[code]), _ZERO)),
    }
    for code, title in [*groups.items(), ("", fallback_title)]
    if code in by_group
  ]
