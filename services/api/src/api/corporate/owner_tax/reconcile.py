"""The owner loan register against the ledger (port of src/lib/bolaget/owner-tax/reconcile.ts): per BAS account, what the active loans on
it say is owed on a day, and the account's balance in the books on that day. A difference is a warning (a repayment not entered in the
register, a loan booked but not registered, another debt on the same account); nothing is corrected automatically. Read-only and pure:
the balances are read by the caller."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, TypedDict

from api.corporate.owner_tax.loans import loan_active_on
from api.money import round_ore

_TOLERANCE = Decimal("0.005")


class LoanAccountReconciliation(TypedDict):
  account: str
  # Outstanding per the register on the day (sum of the active loans on the account).
  register_amount: Decimal
  # The account's balance in the ledger on the day, as a positive amount owed; None when it could not be read.
  ledger_amount: Decimal | None
  # ledger_amount - register_amount; None when the ledger could not be read.
  difference: Decimal | None
  matches: bool | None
  owner_loan_ids: list[str]


def reconcile_loan_accounts(
  loans: Sequence[Mapping[str, Any]], ledger_debit_balance: Mapping[str, Decimal | None], day: str
) -> list[LoanAccountReconciliation]:
  """`ledger_debit_balance` is debit minus credit per account (the ledger's sign): an asset (the company lends) is owed when it is
  positive, a liability (the company borrows) when it is negative."""
  amounts: dict[str, Decimal] = {}
  loan_ids: dict[str, list[str]] = {}
  registered = [loan for loan in loans if loan["kind"] == "loan" and loan["account"]]
  for loan in registered:
    if loan_active_on(loan, day):
      amounts[loan["account"]] = round_ore(amounts.get(loan["account"], Decimal(0)) + loan["outstanding"])
      loan_ids.setdefault(loan["account"], []).append(loan["id"])
  # An account the register used before (a repaid loan) still reconciles: a balance left on it is worth a look.
  for loan in registered:
    if loan["status"] != "cancelled" and loan["start_date"] <= day:
      amounts.setdefault(loan["account"], Decimal(0))

  def row(account: str) -> LoanAccountReconciliation:
    raw = ledger_debit_balance.get(account)
    ledger = None if raw is None else round_ore(raw if account.startswith("1") else -raw)
    difference = None if ledger is None else round_ore(ledger - amounts[account])
    return {
      "account": account,
      "register_amount": amounts[account],
      "ledger_amount": ledger,
      "difference": difference,
      "matches": None if difference is None else abs(difference) < _TOLERANCE,
      "owner_loan_ids": loan_ids.get(account, []),
    }

  return [row(account) for account in sorted(amounts)]
