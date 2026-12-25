"""Per-currency totals and the currency of a bank file (port of src/lib/import/bank-file/currency-summary.ts)."""

from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any, TypedDict

from api.money import round_ore
from api.sie.bank_file.types import ParsedBankTransaction


class BankFileCurrencyTotals(TypedDict):
  currency: str
  total_income: Decimal
  total_expenses: Decimal


def summarize_by_currency(transactions: Iterable[ParsedBankTransaction]) -> list[BankFileCurrencyTotals]:
  """summarizeByCurrency: income positive, expenses negative, as the parsers sign them. The parser stats sum every row
  whatever its currency, which says nothing about a multi-currency export (Wise, camt.053)."""
  totals: dict[str, list[Decimal]] = {}
  for tx in transactions:
    row = totals.setdefault(tx.get("currency") or "SEK", [Decimal(0), Decimal(0)])
    row[0 if tx["amount"] > 0 else 1] += tx["amount"]
  return [
    {"currency": currency, "total_income": round_ore(income), "total_expenses": round_ore(expenses)} for currency, (income, expenses) in sorted(totals.items())
  ]


def dominant_currency(transactions: Iterable[Mapping[str, Any]]) -> str:
  """dominantCurrency: the currency most rows are denominated in ('SEK' when none say; the first seen on a tie). One file
  is one physical account, so this is that account's currency."""
  counts: dict[str, int] = {}
  for tx in transactions:
    currency = (tx.get("currency") or "SEK").upper()
    counts[currency] = counts.get(currency, 0) + 1
  return max(counts, key=lambda currency: counts[currency], default="SEK")
