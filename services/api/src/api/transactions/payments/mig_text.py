"""Free text in a pain.001 file (names, towns, the giro message), restricted to the bank MIG character set (port of
src/lib/payments/mig-text.ts). Shared by the supplier and salary generators so a name reads the same in every file.

MIG character-set restriction (Validex PFH_pain_001_001_03_214): Swedish letters pass through, other accented Latin letters
transliterate to their base letter, and anything still outside the allowed set becomes '?', the same substitution the
Bankgirot LB generator uses. Sanitize BEFORE escape_xml so entity-encoded characters are never mangled.
"""

import unicodedata

_TRANSLITERATIONS = {
  "é": "e", "è": "e", "ê": "e", "ë": "e", "É": "E", "È": "E", "Ê": "E", "Ë": "E",
  "á": "a", "à": "a", "â": "a", "ã": "a", "Á": "A", "À": "A", "Â": "A", "Ã": "A",
  "í": "i", "ì": "i", "î": "i", "ï": "i", "Í": "I", "Ì": "I", "Î": "I", "Ï": "I",
  "ó": "o", "ò": "o", "ô": "o", "õ": "o", "Ó": "O", "Ò": "O", "Ô": "O", "Õ": "O",
  "ú": "u", "ù": "u", "û": "u", "ü": "u", "Ú": "U", "Ù": "U", "Û": "U", "Ü": "U",
  "ý": "y", "ÿ": "y", "Ý": "Y", "ñ": "n", "Ñ": "N", "ç": "c", "Ç": "C",
  "ø": "o", "Ø": "O", "æ": "a", "Æ": "A", "ß": "ss",
  "š": "s", "Š": "S", "ž": "z", "Ž": "Z", "đ": "d", "Đ": "D",
  # '+' is in the allowed set and reads naturally where Swedish names use '&'.
  "&": "+",
}  # fmt: skip

_ALLOWED_TEXT = frozenset("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyzåäöÅÄÖ/-?:().,'+ ")


def sanitize_mig_text(value: str, *, apostrophe: bool = True) -> str:
  """`apostrophe=False` drops apostrophes: Swedbank MIG 2.0 lists the Latin set as a-z, A-Z, 0-9 and / - ? : ( ) . , + space,
  without the apostrophe its MIG 1.0 allowed, so "Kalle's Bygg" is written "Kalles Bygg" there."""
  # NFC first: decomposed input (base letter + combining mark, common in text pasted from PDFs) must fold to the
  # precomposed forms the map knows.
  transliterated = "".join(_TRANSLITERATIONS.get(ch, ch) for ch in unicodedata.normalize("NFC", value))
  # The TS regex has no `u` flag, so it replaces UTF-16 code units: a character outside the BMP becomes '??'.
  sanitized = "".join(ch if ch in _ALLOWED_TEXT else ("??" if ord(ch) > 0xFFFF else "?") for ch in transliterated)
  return sanitized if apostrophe else sanitized.replace("'", "")
