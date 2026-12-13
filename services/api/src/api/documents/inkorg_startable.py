"""What the Inkorg's answers may start for one company (port of src/lib/inkorg/startable.ts, documents.api.07).

InkorgStartable (inkorg_decision) from the company's resolved capabilities and two company facts, plus the account a
cost paid with the owner's own money is booked against.

A package counts as startable only while its availability is on: off and winding_down are the package switched off,
which the start gate (lib/modules/package-gate.ts) refuses with PACKAGE_OFF; not_in_plan and not_in_country count as
not startable too. Without capabilities (the read failed) every package counts as on, as the start gate lets a start
through when its own read fails. A company without a stored profile or a package switch resolves to every package on,
so it sees the Inkorg it always had.

Pure: the page loads, this decides.
"""

from typing import Any, TypedDict

from api.companies.entity_type import is_entity_type, owner_settlement_account, uses_personnummer_as_org_number
from api.companies.modules.capabilities import CompanyCapabilities
from api.companies.modules.packages import PackageId
from api.documents.inkorg_decision import InkorgStartable


class InkorgCompanyFacts(TypedDict):
  # The stored legal form (company_settings.entity_type, else companies.entity_type); anything else is unknown.
  entity_type: Any
  # company_settings.accounting_method; None when unknown.
  accounting_method: str | None


class InkorgCompany(TypedDict):
  startable: InkorgStartable
  # The account a cost paid with the owner's own money is booked against (an enskild firma: 2018 Egna insättningar),
  # from the legal form's profile. None when the form has no such account (startable.sole_trader is False then).
  owner_account: str | None


def _package_startable(capabilities: CompanyCapabilities | None, package_id: PackageId) -> bool:
  if capabilities is None:
    return True
  pkg = next((p for p in capabilities["packages"] if p["id"] == package_id), None)
  return pkg is None or pkg["availability"] == "on"


def inkorg_company(capabilities: CompanyCapabilities | None, facts: InkorgCompanyFacts) -> InkorgCompany:
  """inkorgCompany."""
  entity_type = facts.get("entity_type")
  form = entity_type if is_entity_type(entity_type) else None
  # A fysisk person (enskild firma): the owner's money and the firm's are one person's, so a cost paid privately is an
  # egen insättning, never a debt to someone. Unknown form: never guessed.
  sole_trader = form is not None and uses_personnummer_as_org_number(form)
  return {
    "startable": {
      "supplier_invoices": _package_startable(capabilities, "supplier-invoices-and-payments"),
      "expenses": _package_startable(capabilities, "expenses"),
      "sole_trader": sole_trader,
      "cash_method": facts.get("accounting_method") == "cash",
    },
    "owner_account": owner_settlement_account(form, "contribution") if form is not None and sole_trader else None,
  }
