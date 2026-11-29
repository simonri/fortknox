"""Who paid for an underlag: port of src/lib/expenses/payer.ts (ported early by purchasing.api.01 for the
supplier-invoice create service).

'company' -> the bank line is matched (or the supplier invoice is registered and marked paid against a picked
transaction); 'unpaid' -> a supplier invoice on 2440 with a due date; 'owner' / 'employee' -> an utlägg: cost + moms are
booked at once against that person's liability account and an expense_claims row keeps the debt open until it is
repaid.
"""

from typing import Literal

from api.companies.entity_type import is_entity_type, legal_form_glossary, owner_settlement_account

ExpensePayer = Literal["owner", "employee"]
PayerChoice = Literal["company", "unpaid", "owner", "employee"]

# Display order of the answers in the "Vem betalade?" select.
PAYER_ORDER: tuple[PayerChoice, ...] = ("company", "owner", "employee", "unpaid")

# The owner's claims are grouped by name on Hem, so every writer that lets the name default must default to the same
# string or one person shows up as two.
OWNER_FALLBACK_NAME = "Ägare"


def is_person_payer(choice: str | None) -> bool:
  return choice in ("owner", "employee")


def owner_fallback_name(entity_type: str | None) -> str:
  """The claimant label for "Jag, privat" when no name is typed: the form's glossary noun (AB and EF "Ägare", ideell
  förening "Medlem"); an unknown form keeps the shared constant."""
  return legal_form_glossary(entity_type).owner if is_entity_type(entity_type) else OWNER_FALLBACK_NAME


def resolve_expense_liability_account(entity_type: str | None, payer: ExpensePayer) -> str:
  """Liability account for an utlägg: an employee is always 2820; the owner's follows the entity type (AB 2893, EF
  2018, ideell förening 2890); an unknown form previews the AB account."""
  if payer == "employee":
    return "2820"
  if not is_entity_type(entity_type):
    return "2893"
  return owner_settlement_account(entity_type, "contribution")
