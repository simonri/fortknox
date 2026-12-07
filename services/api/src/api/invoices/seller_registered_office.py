"""The säte the seller's invoice documents print (crm#1604): the PDF footer line and the invoice e-mail footer, next to
the org.nr. Port of src/lib/invoices/seller-registered-office.ts (invoicing.api.26), ported early by platform.delta.04
for the invoice email.

Säte belongs to a legal person (aktiebolag, förening); a form whose org number is the owner's personnummer (enskild
firma) has none, the same rule the settings form uses to show the field. Only the stored `registered_office` prints,
never the postal town (`city`): a company that has not set its säte prints nothing rather than a guess.
"""

from collections.abc import Mapping
from typing import Any

from api.common.zod import js_trim
from api.companies.entity_type import is_entity_type, uses_personnummer_as_org_number


def seller_registered_office(company: Mapping[str, Any]) -> str | None:
  entity_type = company.get("entity_type")
  if is_entity_type(entity_type) and uses_personnummer_as_org_number(entity_type):
    return None
  office = company.get("registered_office")
  office = js_trim(office) if isinstance(office, str) else ""
  return office or None
