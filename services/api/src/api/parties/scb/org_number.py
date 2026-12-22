"""SCB's spelling of an org number (port of src/lib/parties/scb/org-number.ts, ported early by parties.api.01). Which
numbers may be sent there at all is api.common.invariants.is_legal_person_org_number."""

from api.common.invariants import org_number_key


def to_pe_org_nr(org_number: str) -> str:
  """SCB's PeOrgNr: 16 + the ten-digit org number for legal persons."""
  return f"16{org_number_key(org_number) or org_number}"
