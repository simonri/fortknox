"""Who paid for an underlag: port of src/lib/expenses/payer.ts.

'company' -> the bank line is matched (or the supplier invoice is registered and marked paid against a picked
transaction); 'unpaid' -> a supplier invoice on 2440 with a due date; 'owner' / 'employee' -> an utlägg: cost + moms are
booked at once against that person's liability account and an expense_claims row keeps the debt open until it is
repaid.
"""

import math
from collections.abc import Iterable, Mapping
from typing import Any, Literal

from api.auth.dates import js_date_parse
from api.common.zod import js_trim
from api.companies.entity_type import ENTITY_TYPES, is_entity_type, legal_form_glossary, owner_settlement_account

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


# The labels a claim gets when nobody typed a name: every form's glossary noun, the shared constant, and the English one the
# Utlägg page writes (expense_claims.owner_fallback_name in en.json). Lowercased.
_FALLBACK_LABELS = frozenset(label.lower() for label in (*(legal_form_glossary(form).owner for form in ENTITY_TYPES), OWNER_FALLBACK_NAME, "Owner"))


def last_owner_claimant_name(claims: Iterable[Mapping[str, Any]]) -> str | None:
  """The name "Jag, privat" opens with: the one the company's most recently registered owner claim was typed under. Claims
  group by name (there is no employee row for the owner), so a receipt left on the fallback label would make one owner two
  people to pay. None when no owner claim has a typed name."""
  latest: tuple[str, float] | None = None
  for claim in claims:
    if claim.get("employee_id"):
      continue
    name = js_trim(claim.get("claimant_name") or "")
    if not name or name.lower() in _FALLBACK_LABELS:
      continue
    at = js_date_parse(claim["created_at"]) if claim.get("created_at") else None
    when = -math.inf if at is None else at
    if latest is None or when > latest[1]:
      latest = (name, when)
  return latest[0] if latest else None


def resolve_expense_liability_account(entity_type: str | None, payer: ExpensePayer) -> str:
  """Liability account for an utlägg: an employee is always 2820; the owner's follows the entity type (AB 2893, EF
  2018, ideell förening 2890); an unknown form previews the AB account."""
  if payer == "employee":
    return "2820"
  if not is_entity_type(entity_type):
    return "2893"
  return owner_settlement_account(entity_type, "contribution")
