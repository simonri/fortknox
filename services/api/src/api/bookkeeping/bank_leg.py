"""The bank side of a booking (lib/bookkeeping/bank-leg.ts, bookkeeping.api.14).

Ported early: isCashLedger, which lib/api/schemas.ts reads at the f55bc8614 pin, by platform.delta.03
(stubs/platform.csv); isMoneyLedger, bankSideOf and templateBankLeg by bookkeeping.delta.16. bookkeeping.api.14 brings
the rest of the file.
"""

from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal, TypedDict

from api.common.zod import compile_js_regex

type BankSide = Literal["debit", "credit"]


class TemplateBankLeg(TypedDict):
  index: int
  moves: bool


_CASH_LEDGER = compile_js_regex(r"^19\d{2}$")


def is_cash_ledger(account: Any) -> bool:
  """A BAS 19xx cash ledger (kassa, bank, Swish)."""
  return bool(account) and isinstance(account, str) and _CASH_LEDGER.search(account) is not None


def is_money_ledger(account: Any, money_ledgers: Sequence[str] = ()) -> bool:
  """isMoneyLedger: a ledger money moves on for the company, a 19xx cash ledger or one of its card ledgers."""
  return is_cash_ledger(account) or (bool(account) and account in money_ledgers)


def bank_side_of(transaction_amount: Any) -> BankSide:
  """bankSideOf: the side a bank transaction moves its own ledger on, credit for an outflow, debit for an inflow."""
  return "credit" if transaction_amount < 0 else "debit"


def template_bank_leg(
  lines: Sequence[Mapping[str, Any]], bank_side: BankSide, settlement_account: str, money_ledgers: Sequence[str] = ()
) -> TemplateBankLeg | None:
  """templateBankLeg: the line of a booking template (a company's mall) that books a bank transaction's settlement
  ledger, and whether its account has to move there.

  A mall books the accounts it was saved with. Only a line that stands for "the bank" moves, and only when the mall
  does not already name the transaction's ledger:
    1. A line on the bank side already on the settlement ledger is the bank leg as saved: nothing moves. A mall that
       names the ledger on its other side only (a transfer replayed from its other end) is prefilled as saved as well.
    2. Else the one money ledger (19xx, or a card ledger in `money_ledgers`) on the bank side moves to the settlement
       ledger.
    3. A mall without any money ledger line names its money leg only by the "Betalning" tag: the one line tagged
       settlement on the bank side moves. Booked as saved, the bank would not move, which commit_journal_entry refuses.
  So a non-cash line of a mall that names a bank never moves (crm#1321). None when no single line is the bank leg: the
  mall is prefilled as saved and the person sees what to change.
  """

  def on_bank_side(test: Callable[[Mapping[str, Any]], bool]) -> list[int]:
    return [index for index, line in enumerate(lines) if line["side"] == bank_side and test(line)]

  as_saved = on_bank_side(lambda line: line["account"] == settlement_account)
  if as_saved:
    return {"index": as_saved[0], "moves": False}
  if any(line["account"] == settlement_account for line in lines):
    return None

  def is_money(line: Mapping[str, Any]) -> bool:
    return is_money_ledger(line["account"], money_ledgers)

  cash = on_bank_side(is_money)
  if cash:
    return {"index": cash[0], "moves": True} if len(cash) == 1 else None
  if any(is_money(line) for line in lines):
    return None

  tagged = on_bank_side(lambda line: line.get("type") == "settlement")
  return {"index": tagged[0], "moves": True} if len(tagged) == 1 else None
