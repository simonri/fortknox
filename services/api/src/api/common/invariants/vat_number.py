"""EU VAT numbers: the national part each member state's number has, by its VIES prefix (Greece is EL), and whether a
value read off a document is one (port of lib/invariants/vat-number.ts, platform.api.10).

One table for the VIES pre-check and for the readers that take a seller's VAT number and country off a document. A
Swedish VAT number is SE followed by twelve digits, the organisationsnummer and 01 (ML 17 kap. 24 § p. 3; Peppol
SE-R-001).
"""

import re
from types import MappingProxyType

from api.common.js_regex import js_re

VAT_FORMAT_PATTERNS: MappingProxyType[str, re.Pattern[str]] = MappingProxyType(
  {
    "AT": js_re(r"^U\d{8}$"),
    "BE": js_re(r"^0\d{9}$"),
    "BG": js_re(r"^\d{9,10}$"),
    "CY": js_re(r"^\d{8}[A-Z]$"),
    "CZ": js_re(r"^\d{8,10}$"),
    "DE": js_re(r"^\d{9}$"),
    "DK": js_re(r"^\d{8}$"),
    "EE": js_re(r"^\d{9}$"),
    "EL": js_re(r"^\d{9}$"),
    "ES": js_re(r"^[A-Z0-9]\d{7}[A-Z0-9]$"),
    "FI": js_re(r"^\d{8}$"),
    "FR": js_re(r"^[A-Z0-9]{2}\d{9}$"),
    "HR": js_re(r"^\d{11}$"),
    "HU": js_re(r"^\d{8}$"),
    "IE": js_re(r"^[0-9A-Z]{8,9}$"),
    "IT": js_re(r"^\d{11}$"),
    "LT": js_re(r"^\d{9,12}$"),
    "LU": js_re(r"^\d{8}$"),
    "LV": js_re(r"^\d{11}$"),
    "MT": js_re(r"^\d{8}$"),
    "NL": js_re(r"^\d{9}B\d{2}$"),
    "PL": js_re(r"^\d{10}$"),
    "PT": js_re(r"^\d{9}$"),
    "RO": js_re(r"^\d{2,10}$"),
    "SE": js_re(r"^\d{12}$"),
    "SI": js_re(r"^\d{8}$"),
    "SK": js_re(r"^\d{10}$"),
  }
)

_SEPARATORS = js_re(r"[\s.\-]")
_DOUBLED_PREFIX = js_re(r"^([A-Z]{2})\1(?=\d)")


def compact_vat_number(value: str) -> str:
  """Letters and digits only, upper case, with a prefix printed twice written once: "SE 5560-1257 9001" and
  "SESE556012579001" are "SE556012579001"."""
  compact = _SEPARATORS.sub("", value).upper()
  return _DOUBLED_PREFIX.sub(r"\1", compact, count=1)


def is_malformed_eu_vat_number(value: str | None) -> bool:
  """True when the value starts with an EU member state's prefix but what follows is not that state's VAT number
  (crm#1411): "SESL000D" is a supplier's internal VAT-code label printed beside its tax line, and "SE5566778899" an
  organisationsnummer with SE in front. Such a value names no VAT registration and no country. A prefix with no
  format here (XI, a state outside the EU) is not judged."""
  if not value:
    return False
  compact = compact_vat_number(value)
  prefix = compact[:2]
  pattern = VAT_FORMAT_PATTERNS.get("EL" if prefix == "GR" else prefix)
  if pattern is None:
    return False
  return not pattern.search(compact[2:])
