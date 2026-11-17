"""Parties: the name a register gives, as the register shows it (port of src/lib/parties/registry-name.ts, ported early
by parties.api.01).

Bolagsverket registers many company names in capitals, and SCB returns them that way ("WEBHALLEN SVERIGE AB"). An
all-capitals name is set in title case with the legal-form tokens kept as they are written. A name with any lowercase
letter is a name someone typed deliberately and is left alone. legal_name and the fact keep the registry's own
spelling; only the display name is set this way.
"""

import unicodedata

from api.common.js_regex import js_re
from api.common.zod import js_trim

_KEEP_UPPER = frozenset(
  {
    *("AB", "HB", "KB", "AS", "ASA", "OY", "OYJ", "BV", "NV", "SA", "AG", "LLC", "PLC", "KG", "GMBH", "USA", "UK", "EU", "IKEA"),
    *("SJ", "SL", "SEB", "ICA", "SCB", "KPMG", "PWC", "EY", "BDO", "ABB", "SKF", "SSAB", "SAS", "NCC", "JM", "HSB", "LRF", "ATG"),
  }
)
_KEEP_LOWER = frozenset({"AV", "OCH", "I", "FÖR", "MED", "PÅ", "TILL", "FRÅN", "DE", "DEL", "VON", "VAN", "DER", "DEN", "OF", "THE", "AND"})
_SPACES = js_re(r"\s+", "g")
_SEPARATORS = "-'’/&("


def _is_all_caps(s: str) -> bool:
  cats = [unicodedata.category(c) for c in s]
  return "Lu" in cats and "Ll" not in cats


def _title_word(word: str, first: bool) -> str:
  upper = word.upper()
  if upper == "(PUBL)":
    return "(publ)"
  if upper in _KEEP_UPPER:
    return "GmbH" if upper == "GMBH" else upper
  if not first and upper in _KEEP_LOWER:
    return word.lower()
  # Hyphenated and apostrophe parts each get a capital: "SVENSK-DANSKA" -> "Svensk-Danska".
  lower = word.lower()
  out: list[str] = []
  for i, ch in enumerate(lower):
    prev = lower[i - 1] if i > 0 else None
    out.append(ch.upper() if ch.isalpha() and (prev is None or prev in _SEPARATORS) else ch)
  return "".join(out)


def display_name_from_registry(legal_name: str) -> str:
  """The display form of a registry name: title case when the register wrote it in capitals."""
  trimmed = js_trim(_SPACES.sub(" ", legal_name))
  if not trimmed or not _is_all_caps(trimmed):
    return trimmed
  return " ".join(_title_word(w, i == 0) for i, w in enumerate(trimmed.split(" ")))


def _norm(s: str | None) -> str:
  return js_trim(_SPACES.sub(" ", s or "")).lower()


def same_name(a: str | None, b: str | None) -> bool:
  """Same company name, spelling and case aside."""
  return _norm(a) != "" and _norm(a) == _norm(b)
