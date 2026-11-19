"""Display forms of customers.personal_number, and the one regex that recognizes them (port of
src/lib/customers/mask-personal-number.ts).

Free of any crypto import, so the request schemas and the read paths can share it; the decrypting half is
protect_personal_number.
"""

from typing import Any

from api.common.js_regex import js_re
from api.customers.personal_number_shape import org_number_is_personal_identifier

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
  if org_number_is_personal_identifier(customer_type, org_number):
    return mask_customer_personal_number(org_number) or ""
  if customer_type != "individual":
    return org_number or personal_number or ""
  return org_number
