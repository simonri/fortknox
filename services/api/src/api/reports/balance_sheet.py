"""Balansräkning (port of src/lib/reports/balance-sheet.ts): classes 1-2 per BAS group, assets against equity and
liabilities."""

from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.money import js_round2, round_ore
from api.reports.imbalance_diagnosis import build_imbalance_diagnosis
from api.reports.trial_balance import TrialBalanceRow, generate_trial_balance

_ZERO = Decimal(0)
_VISIBLE = Decimal("0.005")
EQUITY_SECTION_TITLE = "Eget kapital"

ASSET_GROUPS: dict[str, str] = {
  "10": "Immateriella anläggningstillgångar",
  "11": "Byggnader och mark",
  "12": "Maskiner och inventarier",
  "13": "Finansiella anläggningstillgångar",
  "14": "Lager och pågående arbeten",
  "15": "Kundfordringar",
  "16": "Övriga kortfristiga fordringar",
  "17": "Förutbetalda kostnader och upplupna intäkter",
  "18": "Kortfristiga placeringar",
  "19": "Kassa och bank",
}
EQUITY_LIABILITY_GROUPS: dict[str, str] = {
  "20": EQUITY_SECTION_TITLE,
  "21": "Obeskattade reserver",
  "22": "Avsättningar",
  "23": "Långfristiga skulder",
  "24": "Kortfristiga skulder",
  "25": "Skatteskulder",
  "26": "Moms och punktskatter",
  "27": "Personalens skatter och avgifter",
  "28": "Övriga kortfristiga skulder",
  "29": "Upplupna kostnader och förutbetalda intäkter",
}


async def generate_balance_sheet(
  session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str, *, from_date: str | None = None, to_date: str | None = None
) -> dict[str, Any]:
  """generateBalanceSheet: the BalanceSheetReport. The resultatavslut stays in: 2099 must carry årets resultat."""
  balance = await generate_trial_balance(session, company_id, fiscal_period_id, closing_entry="include", from_date=from_date, to_date=to_date)
  return balance_sheet_from_trial_balance(balance["rows"])


def balance_sheet_from_trial_balance(rows: Sequence[TrialBalanceRow]) -> dict[str, Any]:
  """balanceSheetFromTrialBalance: the sheet from trial balance rows the caller already holds. They must come from
  generate_trial_balance with closing_entry='include' over the same period and range."""
  assets = _sections((r for r in rows if r["account_class"] == 1), ASSET_GROUPS, "debit")
  equity_liabilities = _sections((r for r in rows if r["account_class"] == 2), EQUITY_LIABILITY_GROUPS, "credit")

  # The period result is part of eget kapital, as in the årsredovisning: a synthetic row in its section and subtotal.
  result = computed_result(rows)
  if abs(result) > _VISIBLE:
    row = {"account_number": "", "account_name": "Beräknat resultat", "amount": result}
    equity = next((s for s in equity_liabilities if s["title"] == EQUITY_SECTION_TITLE), None)
    if equity:
      equity["rows"].append(row)
      equity["subtotal"] = round_ore(equity["subtotal"] + result)
    else:
      equity_liabilities.insert(0, {"title": EQUITY_SECTION_TITLE, "rows": [row], "subtotal": result})

  total_assets = js_round2(sum((s["subtotal"] for s in assets), _ZERO))
  total_equity_liabilities = js_round2(sum((s["subtotal"] for s in equity_liabilities), _ZERO))
  diagnosis = build_imbalance_diagnosis(js_round2(total_assets - total_equity_liabilities))
  return {
    "asset_sections": [s for s in assets if s["rows"]],
    "total_assets": total_assets,
    "equity_liability_sections": [s for s in equity_liabilities if s["rows"]],
    "total_equity_liabilities": total_equity_liabilities,
    "period": {"start": "", "end": ""},
    **({"imbalance_diagnosis": diagnosis} if diagnosis else {}),
  }


def computed_result(rows: Iterable[TrialBalanceRow]) -> Decimal:
  """computedResult: årets resultat before bokslut: the closing balance, credit-positive, of every row OUTSIDE classes 1-2, not just
  classes 3-8. A resultatavslut posted to 2099 whose counter-line landed on a class 0/9 or class-less account then cancels
  itself here instead of counting the result twice. Balansräkning and Balansrapport both read it here."""
  return round_ore(sum((r["closing_credit"] - r["closing_debit"] for r in rows if r["account_class"] not in (1, 2)), _ZERO))


def _sections(rows: Iterable[TrialBalanceRow], groups: Mapping[str, str], normal_balance: Literal["debit", "credit"]) -> list[dict[str, Any]]:
  by_group: dict[str, list[dict[str, Any]]] = {}
  for r in rows:
    debit = r["closing_debit"] - r["closing_credit"]
    amount = js_round2(debit if normal_balance == "debit" else -debit)
    by_group.setdefault(r["account_number"][:2], []).append({"account_number": r["account_number"], "account_name": r["account_name"], "amount": amount})
  return [
    {
      "title": title,
      "rows": [r for r in by_group[code] if abs(r["amount"]) > _VISIBLE],
      "subtotal": js_round2(sum((r["amount"] for r in by_group[code]), _ZERO)),
    }
    for code, title in groups.items()
    if code in by_group
  ]
