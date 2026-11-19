"""Swish number normalisation + validation (port of src/lib/payments/swish.ts).

Two accepted shapes:
  - Swish Företag: `123XXXXXXX` (10 digits starting with `123`)
  - Swedish mobile: `07XXXXXXXX` (10 digits starting with `07`)

Whitespace and hyphens are stripped before validation so users can paste formatted numbers (`123 456 78 90` or
`070-123 45 67`) and have them canonicalised.
"""

from api.common.js_error import js_slice
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.money import Number, to_double
from api.transactions.payments._js import ore_fixed

_SWISH_FORETAG = js_re(r"^123\d{7}$")
_SWEDISH_MOBILE = js_re(r"^07\d{8}$")
_SPACE_OR_HYPHEN = js_re(r"[\s-]")


def normalise_swish(value: str | None) -> str:
  if not value:
    return ""
  return _SPACE_OR_HYPHEN.sub("", value)


def is_valid_swish(normalised: str) -> bool:
  return normalised == "" or _SWISH_FORETAG.search(normalised) is not None or _SWEDISH_MOBILE.search(normalised) is not None


def build_swish_qr_payload(swish_number: str | None, amount: Number, message: str | None) -> str | None:
  """The Swish "Type C" QR payload: `C<payee>;<amount>;<message>;<editmask>`.

  editmask 0 locks payee, amount and message, so the Swish app opens prefilled and uneditable. This is the documented
  format the Swish app scans directly, so the QR can be generated entirely offline (no call to Swish's QR API). Works
  for both Swish-företag (123XXXXXXX) and mobile (07XXXXXXXX) payees.

  None when the number is missing/invalid or the amount is not positive.
  Spec: Swish QR Code Design Specification (Getswish AB).
  """
  number = normalise_swish(swish_number)
  if not number or not is_valid_swish(number):
    return None
  value = to_double(amount)
  if not (value > 0):
    return None
  # Amount uses a dot decimal with at most two decimals. The message must not contain the ';' field delimiter; cap
  # its length to keep the QR scannable.
  amt = ore_fixed(value)
  msg = js_slice(js_trim((message or "").replace(";", " ")), 50)
  return f"C{number};{amt};{msg};0"
