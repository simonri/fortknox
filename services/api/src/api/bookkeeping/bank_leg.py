"""The bank side of a booking (lib/bookkeeping/bank-leg.ts, bookkeeping.api.14).

Ported early: isCashLedger, which lib/api/schemas.ts reads at the f55bc8614 pin, by platform.delta.03
(stubs/platform.csv); isMoneyLedger, bankSideOf and templateBankLeg by bookkeeping.delta.16; BANK_LEG_PLACEHOLDER,
settleBankLeg and learnableBankPair by bookkeeping.delta.19 for the counterparty templates; pairLearnedOnMoneyIn by
bookkeeping.delta.21 for the mapping rules. bookkeeping.api.14 brings the rest of the file.
"""

from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal, TypedDict

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.cash_accounts.card_ledger import is_card_ledger_account
from api.common.zod import compile_js_regex

type BankSide = Literal["debit", "credit"]


class TemplateBankLeg(TypedDict):
  index: int
  moves: bool


# The bank ledger a booking is learned and proposed with before the row's own settlement ledger replaces it.
BANK_LEG_PLACEHOLDER: str = resolve_account_role(PINNED_JURISDICTION, "bank")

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


def pair_learned_on_money_in(pair: Mapping[str, Any]) -> bool:
  """pairLearnedOnMoneyIn: whether a learned pair was booked on money in, the bank its debit, the account its credit (a
  19xx debit against a credit that is not one). A pair between two own 19xx ledgers is not."""
  credit = pair.get("credit_account")
  return is_cash_ledger(pair.get("debit_account")) and bool(credit) and not is_cash_ledger(credit)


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


def settle_bank_leg[T: Mapping[str, Any]](pair: T, bank_side: BankSide, settlement_account: str, money_ledgers: Sequence[str] = ()) -> T:
  """settleBankLeg: the pair with its bank leg on the transaction's own settlement ledger. A bank leg that is no money
  ledger is a different booking and stays; the counter leg stays as proposed, unless it already IS the settlement
  ledger, when the proposed bank ledger becomes the counter leg (a transfer replayed from its other end)."""
  bank_leg = pair["credit_account"] if bank_side == "credit" else pair["debit_account"]
  if not is_money_ledger(bank_leg, money_ledgers) or bank_leg == settlement_account:
    return pair
  counter_leg = pair["debit_account"] if bank_side == "credit" else pair["credit_account"]
  counter = bank_leg if counter_leg == settlement_account else counter_leg
  if bank_side == "credit":
    return {**pair, "debit_account": counter, "credit_account": settlement_account}  # type: ignore[return-value]
  return {**pair, "debit_account": settlement_account, "credit_account": counter}  # type: ignore[return-value]


def learnable_bank_pair[T: Mapping[str, Any]](pair: T, transaction_amount: Any) -> T:
  """learnableBankPair: a card row's booking with the bank placeholder on its bank leg, so it replays as the bank on
  a bank row and as the card's ledger on the card's next row. A pair whose other leg is a money ledger too (the card's
  payment from the bank) is a transfer and is learned as booked; the same object comes back when nothing changes."""
  bank_side = bank_side_of(transaction_amount)
  bank_leg = pair["credit_account"] if bank_side == "credit" else pair["debit_account"]
  counter_leg = pair["debit_account"] if bank_side == "credit" else pair["credit_account"]
  if not is_card_ledger_account(bank_leg) or is_cash_ledger(counter_leg) or is_card_ledger_account(counter_leg):
    return pair
  if bank_side == "credit":
    return {**pair, "credit_account": BANK_LEG_PLACEHOLDER}  # type: ignore[return-value]
  return {**pair, "debit_account": BANK_LEG_PLACEHOLDER}  # type: ignore[return-value]
