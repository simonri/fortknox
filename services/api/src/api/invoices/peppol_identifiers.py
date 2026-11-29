"""src/lib/invoices/peppol-identifiers.ts: what a Peppol participant identifier looks like once the transport noise is
stripped, shared by the document reader (EndpointID as the sender wrote it), the recipient resolver (what our
registrations hold) and any comparison between the two. Mirrors the hosted connector's rules (accounted-connect), so
both sides route the same document to the same registration.

- 0007 (Swedish organisation number): digits only; the twelve-digit form some senders use (16 + orgnr) is reduced to
  the ten-digit number.
- every other scheme: whitespace removed, nothing else assumed about the alphabet (0088 GLN is digits, 0192 NO:ORGNR is
  digits, 9915 AT:GOV is alphanumeric).
"""

from api.common.js_regex import js_re
from api.common.zod import js_trim

_NON_DIGIT = js_re(r"\D")
_WHITESPACE = js_re(r"\s")
_DIGITS = js_re(r"^\d+$")


def normalize_peppol_identifier(scheme: str, identifier: str) -> str:
  if js_trim(scheme) == "0007":
    digits = _NON_DIGIT.sub("", identifier)
    return digits[2:] if len(digits) == 12 and digits.startswith("16") else digits
  return _WHITESPACE.sub("", identifier)


def is_peppol_scheme(scheme: str) -> bool:
  """A Peppol participant scheme is a four-digit ICD code (0007, 0088, 0192): the contract's
  `peppolParticipantSchema.shape.scheme` (packages/connect-contract: `z.string().length(4).regex(/^\\d+$/)`), applied to
  the trimmed scheme, so the archive's CHECK, the hosted proxy and the document reader agree on what a scheme is."""
  trimmed = js_trim(scheme)
  return len(trimmed) == 4 and _DIGITS.search(trimmed) is not None
