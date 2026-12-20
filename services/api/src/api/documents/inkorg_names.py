"""A counterpart's name as a person reads it (src/lib/inkorg/names.ts, documents.api.07): the server half, which
portal_service names a supplier portal by (through inkorg_missing.purchase_display). The whole file is also on the web,
apps/web/src/lib/inkorg/names.ts.

Banks write names in capitals ("TELIA SVERIGE AB"); a name with no lower-case letter at all is set in title case, and a
name someone already cased is left alone. A known vendor keeps its own spelling, a company form keeps its form, and a
word with a digit or of one or two letters stays as written. Letters are Unicode letters (JS \\p{L}, \\p{Lu}, \\p{Ll}).
"""

import unicodedata

from api.common.zod import compile_js_regex
from api.parties import vendor_marks

# Company forms and the like, lower case -> how they are written.
FORMS: dict[str, str] = {
  "ab": "AB",
  "hb": "HB",
  "kb": "KB",
  "co": "Co",
  "gmbh": "GmbH",
  "ltd": "Ltd",
  "inc": "Inc",
  "llc": "LLC",
  "plc": "PLC",
  "oy": "Oy",
  "oyj": "Oyj",
  "asa": "ASA",
  "aps": "ApS",
  "bv": "BV",
  "nv": "NV",
  "sas": "SAS",
}

_SPACES = compile_js_regex(r"\s+")
_SPACE_RUNS = compile_js_regex(r"(\s+)")
_ONLY_SPACE = compile_js_regex(r"^\s+$")
_DIGIT = compile_js_regex(r"\d")

_vendor_words: dict[str, str] | None = None


def _is_letter(ch: str) -> bool:
  return unicodedata.category(ch).startswith("L")


def _known_spellings() -> dict[str, str]:
  """Every word of every known vendor's own name, lower case -> its spelling there."""
  global _vendor_words
  if _vendor_words is not None:
    return _vendor_words
  words: dict[str, str] = {}
  for key in vendor_marks.VENDOR_KEYS:
    look = vendor_marks.vendor_look(key)
    for word in _SPACES.split(look["title"]) if look else []:
      # A vendor written in plain title case teaches nothing title case would not do.
      if len(word) > 2 and word != _title_word(word):
        words[word.lower()] = word
  _vendor_words = words
  return words


def _title_word(word: str) -> str:
  """ "NORD-OST" -> "Nord-Ost", "B&B" -> "B&B": capital first, and after each hyphen or ampersand."""
  out: list[str] = []
  after_break = True
  for ch in word.lower():
    out.append(ch.upper() if after_break and _is_letter(ch) else ch)
    after_break = ch in "-&"
  return "".join(out)


def _readable_word(word: str) -> str:
  if _DIGIT.search(word):
    return word
  # Punctuation around a word ("(SVERIGE)", "AB,", "*CHATGPT") stays where it is.
  letters = [i for i, ch in enumerate(word) if _is_letter(ch)]
  if not letters:
    return word
  lead, core, trail = word[: letters[0]], word[letters[0] : letters[-1] + 1], word[letters[-1] + 1 :]
  lower = core.lower()
  spelled = FORMS.get(lower) or _known_spellings().get(lower)
  if spelled:
    return lead + spelled + trail
  if len(core) <= 2 and all(_is_letter(ch) for ch in core):
    return word
  return lead + _title_word(core) + trail


def readable_name(name: str | None) -> str | None:
  """The name with capitals only where they mean something; None and blank stay as they are."""
  if not name:
    return name
  # Only a name with letters and no lower-case letter is a bank's capitals.
  categories = {unicodedata.category(ch) for ch in name}
  if "Lu" not in categories or "Ll" in categories:
    return name
  return "".join(part if _ONLY_SPACE.search(part) else _readable_word(part) for part in _SPACE_RUNS.split(name))
