"""src/lib/invoices/duplicate-payment-guard.ts (ported early by invoicing.api.01): the shared thresholds and the
counterparty needle of the duplicate-payment / SI-match guards.

The TS embeds the needle in a PostgREST filter-DSL string (`counterpartySweepLogic`); here the sweep is plain SQL with
bound parameters, but the needle keeps its letters-and-digits shape so the ILIKE probe cannot widen on a wildcard.
"""

import re

DUPLICATE_AMOUNT_TOLERANCE_PCT = 0.02
"""Acceptable amount drift (±) when matching a bank tx to an invoice amount."""

DUPLICATE_DATE_WINDOW_DAYS = 60
"""Date window (±days) around the payment / invoice date."""

_MAX_LIKE_NEEDLE_LENGTH = 200


def escape_like_pattern(value: str) -> str:
  """Escape LIKE/ILIKE wildcards (`%`, `_`, `\\`) and truncate to 200 characters before embedding the value in an
  ILIKE pattern, so "50% Off AB" does not over-match and long inputs stay bounded."""
  truncated = value[:_MAX_LIKE_NEEDLE_LENGTH] if len(value) > _MAX_LIKE_NEEDLE_LENGTH else value
  return truncated.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def normalize_ocr_reference(value: str | None) -> str:
  """The digits of a Swedish payment reference (OCR / fakturanummer): banks emit "2026-0042", "2026 0042",
  "2026/0042"; the OCR equality is over the digits only. "" for nullish/empty."""
  if not value:
    return ""
  return re.sub(r"\D", "", value)


_LEGAL_FORM_TOKENS = frozenset(
  (
    "ab aktiebolag aktiebolaget publ hb handelsbolag handelsbolaget kb kommanditbolag kommanditbolaget "
    + "ef ek ekonomisk förening föreningen ltd limited llc inc corp co plc "
    + "gmbh ag ug oy oyj as asa aps bv nv sa sarl srl spa the"
  ).split()
)

# Everything that is not a letter or digit, Latin letters incl. åäö and accents.
_NON_NAME_CHARS = re.compile("[^a-z0-9\\u00c0-\\u024f]")

COUNTERPARTY_NEEDLE_SHAPE = re.compile("[a-z0-9\\u00c0-\\u024f]+")
"""The only shape a needle can have: letters and digits."""

_MAX_NEEDLE_LENGTH = 40

# JS String.prototype.split(/\s+/) whitespace (\s in JS covers the Unicode space separators and the BOM).
_JS_WHITESPACE = re.compile("[\\t\\n\\v\\f\\r \\u00a0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000\\ufeff]+")


def _tokens(name: str) -> list[str]:
  return [_NON_NAME_CHARS.sub("", token) for token in _JS_WHITESPACE.split(name.lower())]


def counterparty_needle(name: str | None) -> str | None:
  """The search needle for a counterparty name as a bank feed writes it: lower-case, split on whitespace, strip every
  non-letter/digit, drop legal forms, take the first token of at least two characters (capped at 40). None when
  nothing usable remains ("AB", "3 AB")."""
  if not name:
    return None
  tokens = [t for t in _tokens(name) if len(t) > 0 and t not in _LEGAL_FORM_TOKENS]
  needle = next((t for t in tokens if len(t) >= 2), None)
  if not needle:
    return None
  capped = needle[:_MAX_NEEDLE_LENGTH]
  return capped if COUNTERPARTY_NEEDLE_SHAPE.fullmatch(capped) else None


def counterparty_search_terms(name: str | None) -> list[str]:
  """The tokens of a counterparty name used for ranking a candidate row (same normalisation as the needle, every
  token of three or more characters)."""
  if not name:
    return []
  return [t for t in _tokens(name) if len(t) > 2 and t not in _LEGAL_FORM_TOKENS]


def counterparty_sweep_logic(currency_filter: str, needle: str) -> str:
  """The TS's one PostgREST logic expression per currency sweep. Kept for parity of the guard's shape check; the
  Python sweep binds the needle as a parameter instead of interpolating this string."""
  if not COUNTERPARTY_NEEDLE_SHAPE.fullmatch(needle):
    raise ValueError("counterpartySweepLogic: needle must be letters and digits only")
  return f"and(or({currency_filter}),or(merchant_name.ilike.*{needle}*,description.ilike.*{needle}*))"
