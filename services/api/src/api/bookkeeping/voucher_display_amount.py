"""The amount a verifikat shows in an overview, the "Belopp" column of the verifikat list (port of
src/lib/bookkeeping/voucher-display-amount.ts, crm#1280).

The voucher total (omslutning, the sum of the debit lines) counts every technical line a voucher carries: the fiktiv
moms pair of a reverse-charge purchase, the gross-method basis pair, salary withholdings. A 154 kr bank payment of an EU
service then reads as 347 kr, which nobody recognises. So when the voucher records one movement of money through one
money account, the overview shows that line's amount. Every other shape falls back to the omslutning:

  - Money accounts are the BAS 19xx ledgers plus any ledger the company keeps a cash account on (`extra_money_accounts`).
  - Exactly one line may sit on a money account: a transfer between own accounts has no single money amount.
  - No other asset may share the money line's side: that voucher settles one event through several channels, so the
    bank part alone is not its amount.
  - An opening-balance voucher carries balances, not a movement.
  - A zero money line falls back too.

Display only: stored data, reports and SIE export are untouched. The list's amount sorts order by the one SQL mirror of
this rule (_DISPLAY_AMOUNT in api.bookkeeping.verifikat_list_rpc), so a change here must change it too: the shapes in
tests/fixtures/voucher_display_amount_shapes.py are checked against both.
"""

import math
from collections.abc import Mapping, Set
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from api.accounts.account_classifier import classify_account_heuristic
from api.bookkeeping.bank_leg import is_cash_ledger
from api.money import from_double, round_ore_double, to_double


@dataclass(frozen=True, slots=True)
class VoucherDisplayAmount:
  amount: Decimal
  """What the overview shows."""
  debit_total: Decimal
  """The omslutning: sum of the debit lines (equals the credit side)."""
  basis: Literal["money", "total"]
  """'money' when `amount` is the single money line, 'total' when it is the omslutning."""


def _num(value: Any) -> float:
  if value is None or value == "":
    return 0.0
  try:
    number = to_double(value)
  except (ArithmeticError, ValueError):
    return 0.0
  return number if math.isfinite(number) else 0.0


def voucher_display_amount(entry: Mapping[str, Any], extra_money_accounts: Set[str] | None = None) -> VoucherDisplayAmount:
  """voucherDisplayAmount: `entry` holds `source_type` and `lines` (account_number, debit_amount, credit_amount)."""
  lines = entry.get("lines") or []
  debits = 0.0
  for line in lines:
    debits += _num(line["debit_amount"])
  debit_total = from_double(round_ore_double(debits))
  total = VoucherDisplayAmount(amount=debit_total, debit_total=debit_total, basis="total")

  if entry.get("source_type") == "opening_balance":
    return total

  extra = extra_money_accounts or frozenset()
  money_lines = [i for i, line in enumerate(lines) if is_cash_ledger(line["account_number"]) or line["account_number"] in extra]
  if len(money_lines) != 1:
    return total

  money = money_lines[0]
  net = _num(lines[money]["debit_amount"]) - _num(lines[money]["credit_amount"])
  amount = round_ore_double(abs(net))
  if amount == 0:
    return total

  money_side = "debit_amount" if net > 0 else "credit_amount"
  split_settlement = any(
    i != money and _num(line[money_side]) > 0 and classify_account_heuristic(line["account_number"])["account_type"] == "asset" for i, line in enumerate(lines)
  )
  if split_settlement:
    return total

  return VoucherDisplayAmount(amount=from_double(amount), debit_total=debit_total, basis="money")
