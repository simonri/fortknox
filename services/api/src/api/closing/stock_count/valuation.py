"""The inventeringslista's arithmetic, pure (src/lib/bokslut/stock-count/valuation.ts): each row's value, the totals per kind of
stock, and the lagerförändring that brings the ledger to the counted value on balansdagen. The pasted list (parseStockPaste) is read
in the browser: apps/web/src/lib/bokslut/stock-count/valuation.ts.

A row is valued at cost less the write-down to net realisable value (lägsta värdets princip, ÅRL 4:9; the write-down is the
company's own assessment per row, e.g. inkurans). Every value is rounded to öre here, once per row, and the totals add the rounded
values, so the list, the PDF and the verifikat show the same figures."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal, NamedTuple, TypedDict

from api.money import Number, round_ore, sum_ore, to_double

type StockCategory = Literal["raw_materials", "supplies", "work_in_progress", "finished_goods", "goods_for_resale"]

_ZERO = Decimal(0)


class StockCategoryAccounts(NamedTuple):
  """The balance account the counted value belongs on, the accounts whose balance makes up the ledger value (the stock account and
  its förändring sub-account in the same group), and the result account of the lagerförändring."""

  stock: str
  ledger: tuple[str, ...]
  change: str
  label_sv: str


# BAS 2026 accounts per kind of stock.
STOCK_CATEGORY_ACCOUNTS: dict[StockCategory, StockCategoryAccounts] = {
  "raw_materials": StockCategoryAccounts("1410", ("1410", "1419"), "4910", "Råvaror"),
  "supplies": StockCategoryAccounts("1420", ("1420", "1429"), "4920", "Tillsatsmaterial och förnödenheter"),
  "work_in_progress": StockCategoryAccounts("1440", ("1440", "1449"), "4940", "Produkter i arbete"),
  "finished_goods": StockCategoryAccounts("1450", ("1450", "1459"), "4950", "Färdiga varor"),
  "goods_for_resale": StockCategoryAccounts("1460", ("1460", "1469"), "4960", "Handelsvaror"),
}
STOCK_CATEGORIES: tuple[StockCategory, ...] = tuple(STOCK_CATEGORY_ACCOUNTS)


def stock_row_value(quantity: Number, unit_cost: Number, write_down_percent: Number) -> Decimal:
  """quantity x unit cost, less the write-down, in öre. Never negative."""
  cost = to_double(quantity) * to_double(unit_cost)
  share = min(max(to_double(write_down_percent), 0), 100) / 100
  return max(_ZERO, round_ore(cost - cost * share))


class CategoryTotal(TypedDict):
  category: StockCategory
  # Before write-downs.
  cost: Decimal
  write_down: Decimal
  value: Decimal
  rows: int


def category_totals(rows: Sequence[Mapping[str, Any]]) -> list[CategoryTotal]:
  """Rows of {category, quantity, unit_cost, value}, their values already in öre (stock_row_value)."""
  totals: list[CategoryTotal] = []
  for category in STOCK_CATEGORIES:
    in_category = [row for row in rows if row["category"] == category]
    if not in_category:
      continue
    cost = sum_ore(round_ore(to_double(row["quantity"]) * to_double(row["unit_cost"])) for row in in_category)
    value = sum_ore(row["value"] for row in in_category)
    totals.append({"category": category, "cost": cost, "write_down": round_ore(cost - value), "value": value, "rows": len(in_category)})
  return totals


class StockAdjustment(TypedDict):
  category: StockCategory
  stock_account: str
  change_account: str
  counted: Decimal
  ledger: Decimal
  # counted - ledger: positive raises the stock (Dr stock / Cr change).
  adjustment: Decimal


class StockAdjustmentLine(TypedDict):
  account_number: str
  debit_amount: Decimal
  credit_amount: Decimal
  line_description: str


def stock_adjustments(totals: Sequence[CategoryTotal], ledger_balances: Mapping[str, Number]) -> list[StockAdjustment]:
  """The adjustment per kind of stock. A kind with rows on the list, or with a balance in the ledger, is compared: the list covers
  every item (LIV 1 §), so a kind the ledger holds and the list does not is counted as nothing."""
  counted_values = {total["category"]: total["value"] for total in totals}
  adjustments: list[StockAdjustment] = []
  for category, accounts in STOCK_CATEGORY_ACCOUNTS.items():
    ledger = sum_ore(ledger_balances.get(account, 0) for account in accounts.ledger)
    if ledger == 0 and category not in counted_values:
      continue
    counted = counted_values.get(category, _ZERO)
    adjustments.append(
      {
        "category": category,
        "stock_account": accounts.stock,
        "change_account": accounts.change,
        "counted": counted,
        "ledger": ledger,
        "adjustment": round_ore(counted - ledger),
      }
    )
  return adjustments


def stock_adjustment_lines(adjustments: Sequence[StockAdjustment]) -> list[StockAdjustmentLine]:
  """The verifikat's lines: one pair per kind whose value moved, the debit first. Balanced by construction."""
  lines: list[StockAdjustmentLine] = []
  for adjustment in adjustments:
    if adjustment["adjustment"] == 0:
      continue
    amount = abs(adjustment["adjustment"])
    text = f"Lagerförändring {STOCK_CATEGORY_ACCOUNTS[adjustment['category']].label_sv.lower()}"
    debit, credit = adjustment["stock_account"], adjustment["change_account"]
    if adjustment["adjustment"] < 0:
      debit, credit = credit, debit
    lines += [
      {"account_number": debit, "debit_amount": amount, "credit_amount": _ZERO, "line_description": text},
      {"account_number": credit, "debit_amount": _ZERO, "credit_amount": amount, "line_description": text},
    ]
  return lines
