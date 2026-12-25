"""What in the ledger means an aktiebolag (or ekonomisk förening) has to file kontrolluppgifter on 31 January that the
arbetsgivardeklaration never covers, and which postings say so. Port of src/lib/tax/ku-signal.ts.

- Ränta to a private lender. A loan from the owner or another närstående person sits on 2393 (långfristig) or 2893
  (kortfristig). The loan itself reports nothing: principal in and out is no income, and an interest-free loan has no
  kontrolluppgift at all. Interest paid or credited on it does (SFL 17 kap. 1-3 §§), unless the person's interest for the year
  is under 100 kr (SFL 17 kap. 4 § 2) (swedish-daily-bookkeeping, references/skattekonto-and-owner.md, 2.4). The company books
  it on the 8400-8429 räntekostnader in the same verifikat as the loan account: interest added to the loan (D 84xx / K 2393),
  paid with an amortisation (D 2393 + D 84xx / K 1930), or accrued beside a loan movement. Interest paid in a verifikat of its
  own (D 84xx / K 1930) cannot be told from interest to a bank and is not counted.
- Utdelning, any posting on 2898 Outtagen vinstutdelning (KU31).

Interest is summed per calendar year (the inkomstår a kontrolluppgift covers). The caller passes posted verifikat only, without
stornos: a reversed verifikat and its storno are no event. The 100 kr floor is per person; the ledger does not say how many
lenders there are, so the company total is compared, which can only fire in a case the floor would have let pass, never miss one.
"""

import re
from collections.abc import Sequence, Set
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal, TypedDict

from api.money import round_ore

# Lån från närstående personer: långfristig and kortfristig del.
OWNER_LOAN_ACCOUNTS: tuple[str, ...] = ("2393", "2893")
# Outtagen vinstutdelning.
DIVIDEND_ACCOUNT = "2898"
# Interest below this per year needs no kontrolluppgift (SFL 17 kap. 4 § 2).
KU_INTEREST_FLOOR = 100


class KuSignalLine(TypedDict):
  journal_entry_id: str
  account_number: str
  debit_amount: Decimal
  credit_amount: Decimal
  # entry_date of the verifikat, YYYY-MM-DD.
  entry_date: str


class OwnerLoanInterestTrigger(TypedDict):
  kind: Literal["owner_loan_interest"]
  year: int
  amount: Decimal
  interest_accounts: list[str]
  loan_accounts: list[str]


class DividendTrigger(TypedDict):
  kind: Literal["dividend"]
  account_number: str
  amount: Decimal


type KuSignalTrigger = OwnerLoanInterestTrigger | DividendTrigger


@dataclass(slots=True)
class _InterestYear:
  amount: Decimal = Decimal(0)
  interest: set[str] = field(default_factory=set)
  loans: set[str] = field(default_factory=set)


def is_owner_loan_interest_account(account_number: str) -> bool:
  """Räntekostnader 8400-8429, without tax interest (8423) and supplier late interest (8422)."""
  return re.fullmatch(r"84[0-2][0-9]", account_number) is not None and account_number not in ("8422", "8423")


def ku_signal_triggers(lines: Sequence[KuSignalLine], excluded_entry_ids: Set[str] = frozenset()) -> list[KuSignalTrigger]:
  """The triggers in these lines, interest years with the most recent first. `excluded_entry_ids` are verifikat that are no
  business event (the bokslutsverifikat that moves the year's result)."""
  by_entry: dict[str, list[KuSignalLine]] = {}
  for line in lines:
    if line["journal_entry_id"] not in excluded_entry_ids:
      by_entry.setdefault(line["journal_entry_id"], []).append(line)

  interest_by_year: dict[int, _InterestYear] = {}
  dividend_debit = dividend_credit = Decimal(0)
  for group in by_entry.values():
    for line in group:
      if line["account_number"] == DIVIDEND_ACCOUNT:
        dividend_debit += line["debit_amount"]
        dividend_credit += line["credit_amount"]
    loans = {line["account_number"] for line in group if line["account_number"] in OWNER_LOAN_ACCOUNTS}
    interest = [line for line in group if is_owner_loan_interest_account(line["account_number"])]
    if not loans or not interest:
      continue
    bucket = interest_by_year.setdefault(int(group[0]["entry_date"][:4]), _InterestYear())
    for line in interest:
      bucket.amount += line["debit_amount"] - line["credit_amount"]
      bucket.interest.add(line["account_number"])
    bucket.loans |= loans

  triggers: list[KuSignalTrigger] = []
  for year, bucket in sorted(interest_by_year.items(), key=lambda item: item[0], reverse=True):
    amount = round_ore(bucket.amount)
    if amount < KU_INTEREST_FLOOR:
      continue
    triggers.append(
      {
        "kind": "owner_loan_interest",
        "year": year,
        "amount": amount,
        "interest_accounts": sorted(bucket.interest),
        "loan_accounts": sorted(bucket.loans),
      }
    )
  # The utdelning paid out (debit) is what a KU31 reports; a dividend only decided so far (credit) still announces one.
  dividend = round_ore(dividend_debit if dividend_debit > 0 else dividend_credit)
  if dividend > 0:
    triggers.append({"kind": "dividend", "account_number": DIVIDEND_ACCOUNT, "amount": dividend})
  return triggers
