"""The bank side of a booking (lib/bookkeeping/bank-leg.ts, bookkeeping.api.14).

Typed stub: isCashLedger, which lib/api/schemas.ts reads at the f55bc8614 pin, ported early by platform.delta.03
(stubs/platform.csv), and bankNetAccountTest, ported early by banking.delta.11 (stubs/banking.csv).
"""

from collections.abc import Callable, Sequence
from typing import Any

from api.common.zod import compile_js_regex

_CASH_LEDGER = compile_js_regex(r"^19\d{2}$")


def is_cash_ledger(account: Any) -> bool:
  """A BAS 19xx cash ledger (kassa, bank, Swish)."""
  return bool(account) and isinstance(account, str) and _CASH_LEDGER.search(account) is not None


def bank_net_account_test(settlement_ledgers: Sequence[str]) -> Callable[[str], bool]:
  """bankNetAccountTest: which lines of a verifikat are the bank side of a batch of bank rows, given the ledgers those
  rows settle on: the rule bulk_book_transactions measures its bank net with, here for whoever previews it. A line counts
  when its account is one of those ledgers, or, when any of them is a 19xx cash ledger, anywhere in 1900-1999. So a cash
  account kept elsewhere, such as a payment provider's balance on 1686, is measured on its own ledger alone: a payout
  from it debits 1930, which is the other end of the transfer and not that row's bank side."""
  ledgers = frozenset(settlement_ledgers)
  any_cash_ledger = any(is_cash_ledger(ledger) for ledger in settlement_ledgers)
  return lambda account: account in ledgers or (any_cash_ledger and is_cash_ledger(account))
