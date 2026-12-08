"""Swedish payment references (OCR / fakturanummer) for matching (port of lib/invariants/reference-number.ts,
platform.api.10)."""

import re

from api.common.js_error import js_str
from api.common.js_regex import js_re

_NON_DIGIT = js_re(r"\D")
_WHITESPACE = js_re(r"\s+")
_REGEX_SPECIAL = re.compile(r"[.*+?^${}()|\[\]\\/-]")
# The JS-semantics pieces of the per-reference pattern, translated once: js_re caches every source it compiles, and
# the reference differs per call, so the whole pattern goes through re's own bounded cache instead.
_JS_SPACES = js_re(r"\s*").pattern
_NOT_AFTER_DIGIT = js_re(r"(?<!\d)").pattern
_NOT_BEFORE_DIGIT = js_re(r"(?!\d)").pattern


def normalize_ocr_reference(value: str | None) -> str:
  """The digits of a payment reference, for equality: banks emit references with varying separators ("2026-0042",
  "2026 0042", "2026/0042"); the OCR-spec equality is over the digits only. "" for nullish/empty so callers can
  short-circuit without branching."""
  if not value:
    return ""
  return _NON_DIGIT.sub("", value)


def description_mentions_reference(description: str | None, reference: str | int | float | None) -> bool:
  """True when `reference` occurs in `description` as a whole number, never as part of a longer digit run.
  Whitespace inside the reference does not count, so an OCR string typed in groups ("1234 5678") still matches;
  whitespace next to it does, so "Faktura 1234 2026-03-01" names 1234. That keeps ankomstnummer 14 out of "Levbet
  Tele2 (1814)" and invoice 26 out of "2026-05-11" (desk crm#64, 2026-09-16)."""
  if not description or reference is None:
    return False
  needle = _WHITESPACE.sub("", js_str(reference)).lower()
  if len(needle) < 2:
    return False
  # The cheap no first: a matcher asks this for every invoice of a pool.
  if needle not in _WHITESPACE.sub("", description).lower():
    return False
  spaced = _JS_SPACES.join(_REGEX_SPECIAL.sub(lambda m: "\\" + m.group(), ch) for ch in needle)
  return re.compile(f"{_NOT_AFTER_DIGIT}{spaced}{_NOT_BEFORE_DIGIT}", re.IGNORECASE).search(description) is not None
