"""The one balance rule of every door (port of src/lib/bookkeeping/line-balance.ts, bookkeeping.api.15).

Stub (PLAN 4.10): bookkeeping owns the port; the engine.pg balance-trigger cases (platform.delta.03) need it.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import TypedDict

from api.common.port_stub import PortStub

type LineAmount = Decimal | str | None


class BalanceLine(TypedDict, total=False):
  debit_amount: LineAmount
  credit_amount: LineAmount


@dataclass(frozen=True, slots=True)
class LineBalance:
  # Sum of the debits as stored, each line in whole öre.
  total_debit: Decimal
  # Sum of the credits as stored, each line in whole öre.
  total_credit: Decimal
  # total_debit - total_credit, to the öre.
  difference: Decimal
  # Debits equal credits and both are above zero: what may post (hard rule 3).
  balanced: bool


def stored_line_amount(amount: LineAmount) -> Decimal:
  """One side of one line as journal_entry_lines stores it: to the öre."""
  raise PortStub("src/lib/bookkeeping/line-balance.ts:storedLineAmount")


def line_balance(lines: Sequence[BalanceLine]) -> LineBalance:
  """Whether a set of journal lines balances, for the amounts the lines store."""
  raise PortStub("src/lib/bookkeeping/line-balance.ts:lineBalance")
