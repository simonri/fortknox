"""Display forms of customers.personal_number, and the one regex that recognizes them (port of
src/lib/customers/mask-personal-number.ts).

Free of any crypto import, so the request schemas and the read paths can share it; the decrypting half is
protect_personal_number.
"""

from typing import Any

from api.common.js_regex import js_re
from api.customers.personal_number_shape import org_number_is_personal_identifier, vat_number_holds_personal_number

# Placeholder for a stored personal_number that cannot be decrypted. Recognizably a mask (no fabricated digits) and
# never null: null would render as "no personnummer", and a client that PATCHes back what it read would clear the
# stored ciphertext.
UNDECRYPTABLE_PERSONAL_NUMBER_MASK = "********-????"

# Every masked display form the read paths emit: '********-1234' for a value that decrypted, '********-????' for one
# that did not. To a write path both mean "the client echoes what it read: leave the stored value alone".
PERSONAL_NUMBER_MASK_RE = r"^\*{8}-(?:\d{4}|\?{4})$"

# What an edit surface may submit for personal_number: a plaintext personnummer in any of the four accepted forms, or
# a mask meaning "unchanged" (UpdateCustomerSchema). The JS source, compiled with js_re where it is matched.
PERSONAL_NUMBER_INPUT_RE = r"^(?:(?:\d{6}|\d{8})[-+]?\d{4}|\*{8}-(?:\d{4}|\?{4}))$"

# The plaintext half alone (YYMMDD-XXXX, YYMMDD+XXXX, YYYYMMDD-XXXX, or the 10/12 digits): what a create path accepts.
PERSONAL_NUMBER_PLAINTEXT_RE = r"^(?:\d{6}|\d{8})[-+]?\d{4}$"

_MASK = js_re(PERSONAL_NUMBER_MASK_RE)
_NON_DIGIT = js_re(r"\D")


def is_masked_personal_number(value: Any) -> bool:
  """True when `value` is a masked display form rather than a real personnummer."""
  return isinstance(value, str) and _MASK.search(value) is not None


def mask_customer_personal_number(value: str | None) -> str | None:
  """A personal identity number without birth date or full ID. Already-masked input is returned unchanged."""
  if not value:
    return None
  if is_masked_personal_number(value):
    return value
  last4 = _NON_DIGIT.sub("", value)[-4:]
  return f"********-{last4}" if len(last4) == 4 else None


def customer_list_identifier(row: dict[str, Any]) -> str:
  """The identifier a customer LIST may show for a row, never a raw personnummer: org_number for business rows
  (masked when it is an enskild firma's personnummer), the masked personal_number for individuals."""
  customer_type = row.get("customer_type")
  personal_number = row.get("personal_number")
  if customer_type == "individual" and personal_number:
    return mask_customer_personal_number(personal_number) or ""
  org_number = row.get("org_number") or ""
  if org_number_is_personal_identifier(org_number):
    return mask_customer_personal_number(org_number) or ""
  if customer_type != "individual":
    return org_number or personal_number or ""
  return org_number


def agent_customer_identifiers(*, org_number: str | None, vat_number: str | None, masked_personal_number: str | None) -> dict[str, str | None]:
  """A customer's identifier fields as an agent reads them over MCP. Every MCP read, the list and the drill-in alike,
  goes into a model's context, so no natural person's identity number leaves in full: an org_number that is a
  personnummer is nulled and shown masked as personal_number_masked, and a Swedish VAT number built on one is nulled.
  Null rather than a mask in org_number, so an agent that echoes the record back into an update cannot write a mask
  over the real number.

  `masked_personal_number` is the row's personal_number already in display form (mask_stored_customer_personal_number,
  or a record read through mask_customer_row)."""
  org_number_is_personal = org_number_is_personal_identifier(org_number)
  if masked_personal_number is None and org_number_is_personal:
    masked_personal_number = mask_customer_personal_number(org_number)
  return {
    "org_number": None if org_number_is_personal else org_number,
    "vat_number": None if vat_number_holds_personal_number(vat_number) else vat_number,
    "personal_number_masked": masked_personal_number,
  }
