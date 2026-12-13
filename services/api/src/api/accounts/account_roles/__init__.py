"""Account roles: which account a company books a given meaning on (port of src/lib/bookkeeping/account-roles/index.ts,
ledger.api.09).

The registry maps each jurisdiction pack to its accounts per role (Sweden: se_bas.py). Dependency-free: no database
read. The only per-company input is the jurisdiction. Company overrides (the primary cash account,
company_settings.skattekonto_account) keep their own resolvers until a site that honours them moves onto a role.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from api.accounts.account_roles import se_bas
from api.accounts.account_roles.roles import ACCOUNT_ROLES, AccountRole, AccountRoleAccounts, is_account_role

__all__ = [
  "ACCOUNT_ROLES",
  "PINNED_JURISDICTION",
  "AccountRole",
  "AccountRoleAccounts",
  "AccountRoleError",
  "AccountRoleErrorCode",
  "AccountRoleScope",
  "is_account_role",
  "resolve_account_role",
]


def _account_role_packs() -> Mapping[str, AccountRoleAccounts]:
  """ACCOUNT_ROLE_PACKS, one pack per CompanyJurisdiction. Read at call time, so a test can swap the SE pack the way
  the TS's vi.mock of se-bas did."""
  return {"SE": se_bas.SE_BAS_ACCOUNT_ROLES}


@dataclass(frozen=True, slots=True)
class AccountRoleScope:
  """What the resolver needs from a company: companies.jurisdiction (ISO 3166-1 alpha-2)."""

  jurisdiction: str


# The scope for a call site that does not hold the company yet. companies.jurisdiction is CHECK-pinned to 'SE', so this
# is the value every company row carries today. Each use marks a site a later slice hands the company's own row
# instead: search for PINNED_JURISDICTION to find them.
PINNED_JURISDICTION = AccountRoleScope(jurisdiction="SE")

type AccountRoleErrorCode = Literal["ACCOUNT_ROLE_UNKNOWN_JURISDICTION", "ACCOUNT_ROLE_UNKNOWN_ROLE", "ACCOUNT_ROLE_NOT_IN_PACK"]


def _json_string(value: str) -> str:
  """JSON.stringify of a string."""
  return json.dumps(value, ensure_ascii=False)


class AccountRoleError(Exception):
  """A role the company's pack cannot answer. Raised, never papered over with a Swedish default: a booking on another
  country's books must fail before it lands on a BAS number that means something else there."""

  def __init__(self, code: AccountRoleErrorCode, jurisdiction: str, role: str) -> None:
    if code == "ACCOUNT_ROLE_UNKNOWN_JURISDICTION":
      reason = f"no account role pack for jurisdiction {_json_string(jurisdiction)}"
    elif code == "ACCOUNT_ROLE_UNKNOWN_ROLE":
      reason = f"unknown account role {_json_string(role)}"
    else:
      reason = f"the {jurisdiction} pack has no account for role {_json_string(role)}"
    self.message = f"Account role: {reason}"
    super().__init__(self.message)
    self.name = "AccountRoleError"
    self.code: AccountRoleErrorCode = code
    self.jurisdiction = jurisdiction
    self.role = role


def resolve_account_role(company: AccountRoleScope, role: AccountRole) -> str:
  """The account `company` books `role` on: its jurisdiction pack's account. Raises AccountRoleError for a jurisdiction
  without a pack, a string that is not a role, or a role the pack leaves out. Always a string: accounts are
  identifiers, never numbers."""
  jurisdiction = company.jurisdiction
  packs = _account_role_packs()
  if jurisdiction not in packs:
    raise AccountRoleError("ACCOUNT_ROLE_UNKNOWN_JURISDICTION", str(jurisdiction), str(role))
  if not is_account_role(role):
    raise AccountRoleError("ACCOUNT_ROLE_UNKNOWN_ROLE", jurisdiction, str(role))
  account = packs[jurisdiction].get(role)
  if account is None:
    raise AccountRoleError("ACCOUNT_ROLE_NOT_IN_PACK", jurisdiction, role)
  return account
