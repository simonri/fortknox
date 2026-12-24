"""The business account of posted lines (port of src/lib/suggestion-log/business-account.ts).

The one account that is neither a cash ledger (19xx), VAT (26xx) nor the row's own settlement ledger. In a file of its own,
without imports, so the bank side can read an earlier booking by the same rule the decision log reads a final booking by
(api.transactions.booking_precedent) without importing the log.
"""

from collections.abc import Mapping, Sequence
from typing import Any


def _is_moms_account(account: str) -> bool:
  """A moms account as business_account_of_lines leaves it out: the 26xx group."""
  return account.startswith("26")


def business_account_of_lines(lines: Sequence[Mapping[str, Any]], settlement_ledgers: Sequence[str] = ()) -> str | None:
  """businessAccountOfLines: the business account of the lines ({account, debit, credit}); None when they carry none or
  several. `settlement_ledgers`: the row's own, a company card's 2890 included."""
  accounts = {line["account"] for line in lines}
  business = [a for a in accounts if not a.startswith("19") and not _is_moms_account(a) and a not in settlement_ledgers]
  return business[0] if len(business) == 1 else None


def carries_moms_line(lines: Sequence[Mapping[str, Any]]) -> bool:
  """carriesMomsLine: whether the lines carry a moms line at all, by the account rule above."""
  return any(_is_moms_account(line["account"]) for line in lines)
