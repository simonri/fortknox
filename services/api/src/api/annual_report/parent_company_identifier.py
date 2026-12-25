"""Validation of the moderföretag identifier in the årsredovisning note (ÅRL 5 kap. 21 §: namn, organisationsnummer/motsvarande
och säte) (src/lib/bokslut/arsredovisning/parent-company-identifier.ts).

Two shapes are accepted:

1. Swedish organisationsnummer, NNNNNN-NNNN or the 12-digit 16NNNNNNNNNN form, dash optional. The third digit must be 2-9: that is
   what separates legal-entity numbers from personnummer (whose third digit is part of a month, 0-1). Personnummer are out of
   scope for the disclosure and a GDPR Art. 5(1)(c) data-minimisation concern if persisted, so both the 10-digit and the
   century-prefixed 12-digit personnummer shapes are rejected.
2. A foreign registration identifier as written in the home register: CHE-123.456.789 (Switzerland), 923 609 016 (Norway),
   HRB 12345 (Germany), 1234567-8 (Finland), 12345678 (UK CRN, DK CVR) and so on. Letters, digits, space, dot, comma, dash and
   slash, 2-40 characters. A foreign 10- or 12-digit all-numeric value is treated as Swedish-shaped and falls under rule 1; that
   false negative is accepted in exchange for never storing a personnummer.
"""

import re

from api.common.invariants.org_number import is_legal_person_org_number
from api.common.zod import js_trim

_FOREIGN_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9 .,\-/]{1,39}")
_SPACES_AND_DASHES = re.compile(r"[\s\ufeff-]")

PARENT_COMPANY_IDENTIFIER_ERROR = (
  "Ogiltigt organisationsnummer (svenskt NNNNNN-NNNN, ej personnummer). Utländskt moderföretag: ange registreringsnumret som det står "
  + "i hemlandets register, t.ex. CHE-123.456.789."
)


def is_valid_parent_company_identifier(raw: str) -> bool:
  value = js_trim(raw)
  if re.fullmatch(r"[0-9]{10}(?:[0-9]{2})?", _SPACES_AND_DASHES.sub("", value)):
    return is_legal_person_org_number(value)
  return _FOREIGN_IDENTIFIER.fullmatch(value) is not None
