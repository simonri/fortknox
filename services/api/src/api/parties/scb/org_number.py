"""Which numbers we send to SCB (port of src/lib/parties/scb/org-number.ts, ported early by parties.api.01).

A Swedish organisationsnummer for a juridisk person has 20 or more in positions 3 and 4 (the "month" slot), which is
how it is told apart from a personnummer. A sole trader's org number IS a personnummer, so a lookup would be
personal-data processing with SCB as an independent controller; sole traders stay out of registry enrichment.
"""

import re

_NON_DIGIT = re.compile(r"[^0-9]")


def _digits(s: str | None) -> str:
  return _NON_DIGIT.sub("", s or "")


def is_legal_person_org_number(org_number: str | None) -> bool:
  d = _digits(org_number)
  if len(d) != 10:
    return False
  return int(d[2:4]) >= 20


def to_pe_org_nr(org_number: str) -> str:
  """SCB's PeOrgNr: 16 + the ten-digit org number for legal persons."""
  d = _digits(org_number)
  return f"16{d}" if len(d) == 10 else d
