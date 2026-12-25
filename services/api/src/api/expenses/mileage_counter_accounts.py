"""Credit side of a milersättning verifikat: port of lib/mileage/counter-accounts.ts (purchasing.api.08, ported early by
purchasing.delta.02). The körjournal page offers exactly the accounts the service accepts (web copy
apps/web/src/lib/mileage/counter-accounts.ts).
"""

from dataclasses import dataclass, field
from typing import Literal, get_args

from api.companies.entity_type import EntityType, has_owners, owner_settlement_account, uses_personnummer_as_org_number

type MileageCounterAccount = Literal["2820", "2893", "2018", "1930"]
MILEAGE_COUNTER_ACCOUNTS: tuple[MileageCounterAccount, ...] = get_args(MileageCounterAccount.__value__)
"""Every account any legal form may credit: the request enum. Per company, see mileage_counter_accounts."""

# BAS 2820 Kortfristiga skulder till anställda.
_EMPLOYEE_LIABILITY: MileageCounterAccount = "2820"
# The reimbursement already left the company account.
_PAID_FROM_BANK: MileageCounterAccount = "1930"


def mileage_counter_accounts(entity_type: EntityType, owner_trips: bool) -> list[MileageCounterAccount]:
  """Accounts a milersättning verifikat may credit for this company and trip set, the default first. `owner_trips` is
  true when the trips carry no employee: the körjournal counts those as the owner's.

  An enskild firma IS its owner (one fysisk person; its org number is the owner's personnummer). The firm can neither
  employ nor owe its owner, so the owner's own-car milersättning is a business cost paid privately: credit the owner's
  insättning account (2018 Övriga egna insättningar), never 2820 skuld till anställda. Only an employee's trips may sit
  on 2820. An aktiebolag can employ and owe its owner: 2820, the owner settlement account (2893) or 1930. A förening
  has no owner."""
  owner_account = owner_settlement_account(entity_type, "contribution") if has_owners(entity_type) else None
  owner = next((account for account in MILEAGE_COUNTER_ACCOUNTS if account == owner_account), None)

  if uses_personnummer_as_org_number(entity_type):
    return [owner, _PAID_FROM_BANK] if owner_trips and owner else [_EMPLOYEE_LIABILITY, _PAID_FROM_BANK]
  return [_EMPLOYEE_LIABILITY, owner, _PAID_FROM_BANK] if owner else [_EMPLOYEE_LIABILITY, _PAID_FROM_BANK]


def is_owner_deposit(entity_type: EntityType, account: str) -> bool:
  """Whether crediting `account` records the owner's own money put into the business (an enskild firma's 2018), not
  something the business owes."""
  return uses_personnummer_as_org_number(entity_type) and has_owners(entity_type) and owner_settlement_account(entity_type, "contribution") == account


@dataclass(frozen=True, slots=True)
class ResolvedMileageCounterAccount:
  account: MileageCounterAccount | None
  """None is a refusal; `allowed` then names what the company may credit."""
  allowed: list[MileageCounterAccount] = field(default_factory=list)


def resolve_mileage_counter_account(entity_type: EntityType, owner_trips: bool, requested: str | None = None) -> ResolvedMileageCounterAccount:
  """The account to credit: the requested one when the form allows it for these trips, the default when none was
  requested, a refusal otherwise."""
  allowed = mileage_counter_accounts(entity_type, owner_trips)
  if not requested:
    return ResolvedMileageCounterAccount(allowed[0])
  match = next((account for account in allowed if account == requested), None)
  return ResolvedMileageCounterAccount(match) if match else ResolvedMileageCounterAccount(None, allowed)
