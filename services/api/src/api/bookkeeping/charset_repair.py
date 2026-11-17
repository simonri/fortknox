"""Charset repair for chart_of_accounts account names (port of lib/bookkeeping/charset-repair.ts).

The names were corrupted during the 2026-03-30 to 2026-06-12 seeding/import window. These are pure functions only
(no DB), so the logic is unit-testable; the repair script wires them to the live table.

Three distinct corruption signatures, each with its own recovery strategy:

 1. double_encoded: UTF-8 bytes were decoded as Windows-1252 and re-encoded as UTF-8 ("FÃ¶retagskonto",
    "Ã–vriga bankkonton", "Ã…rets resultat"). LOSSLESS to reverse (reverse_mojibake): no canonical name required,
    so it recovers custom account names too.
 2. lost_byte: a CP437/Latin-1 SIE file was decoded as UTF-8, so every diacritic byte became U+FFFD
    ("Ackumulerade nedskrivningar p� bilar"). The byte is GONE, unrecoverable from the string. Restore from a
    known-good sibling name for the same account number, matching with U+FFFD as a 1-char wildcard.
 3. stripped: literals typed without diacritics ("Utgaende moms forsaljning inom Sverige, 25%"). Restore from a
    de-accent-equal sibling that actually carries the diacritics.

The seed function's wording differs slightly from BAS_REFERENCE, so the caller supplies CANDIDATE correct names per
account number (the clean sibling rows already in the table, plus the BAS reference name as a fallback), and we
match per row. Anything ambiguous (not exactly one sibling) is left untouched.

JS semantics kept: strings are iterated by code point where the TS used `for..of` / spread, and the lost-byte
wildcard is the TS's non-`u` RegExp `.`, which matches one UTF-16 code unit other than a line terminator.
"""

import unicodedata
from dataclasses import dataclass
from typing import Literal

REPLACEMENT_CHAR = "�"

# Windows-1252 code point -> byte for the 0x80-0x9F block, where CP1252 diverges from Latin-1 (e.g. 0x96 = U+2013
# "–", 0x85 = U+2026 "…"). Reversing double-encoding requires mapping these back to their original byte; the
# continuation bytes of UPPERCASE Å/Ä/Ö (0x85/0x84/0x96) land in this block.
CP1252_TO_BYTE: dict[int, int] = {
  0x20AC: 0x80,
  0x201A: 0x82,
  0x0192: 0x83,
  0x201E: 0x84,
  0x2026: 0x85,
  0x2020: 0x86,
  0x2021: 0x87,
  0x02C6: 0x88,
  0x2030: 0x89,
  0x0160: 0x8A,
  0x2039: 0x8B,
  0x0152: 0x8C,
  0x017D: 0x8E,
  0x2018: 0x91,
  0x2019: 0x92,
  0x201C: 0x93,
  0x201D: 0x94,
  0x2022: 0x95,
  0x2013: 0x96,
  0x2014: 0x97,
  0x02DC: 0x98,
  0x2122: 0x99,
  0x0161: 0x9A,
  0x203A: 0x9B,
  0x0153: 0x9C,
  0x017E: 0x9E,
  0x0178: 0x9F,
}


def has_lost_byte(s: str) -> bool:
  """True if the name carries the U+FFFD lost-byte signature."""
  return REPLACEMENT_CHAR in s


def has_mojibake_signature(s: str) -> bool:
  """True if the name carries the double-encoded signature (Â/Ã lead byte)."""
  return "Â" in s or "Ã" in s


def _is_letter(c: str | None) -> bool:
  return c is not None and unicodedata.category(c).startswith("L")


def has_cp1252_artifact(s: str) -> bool:
  """True if the name contains a Windows-1252 C1 "special" character used IN PLACE OF A LETTER, i.e. a CP437/Latin-1
  diacritic byte mis-decoded as CP1252 (CP437 ö 0x94 -> "”", ä 0x84 -> "„", Ö 0x99 -> "™"). Swedish diacritics always
  sit mid-word, so the tell is letter-adjacency: "F”rmedlad" (corrupt) vs "Periodiseringsfond 2021 – nr 2" (a
  legitimate space-padded en-dash, NOT corrupt). Such a name must never be a repair target for another row."""
  chars = list(s)
  for i, ch in enumerate(chars):
    if ord(ch) not in CP1252_TO_BYTE:
      continue
    before = chars[i - 1] if i > 0 else None
    after = chars[i + 1] if i + 1 < len(chars) else None
    if _is_letter(before) or _is_letter(after):
      return True
  return False


def is_clean(s: str) -> bool:
  """A name with no corruption signature of any kind: safe to treat as canonical."""
  return not has_lost_byte(s) and not has_mojibake_signature(s) and not has_cp1252_artifact(s)


def deaccent(s: str) -> str:
  """Strip combining diacritical marks (å->a, ä->a, ö->o, é->e), preserving case: NFD, then the U+0300-U+036F block
  removed."""
  return "".join(c for c in unicodedata.normalize("NFD", s) if not 0x0300 <= ord(c) <= 0x036F)


def reverse_mojibake(s: str) -> str | None:
  """Reverse a double-encoded (UTF-8-bytes-read-as-CP1252-then-re-UTF-8) string. Returns the recovered string, or
  None when the input can't be a clean double-encoding (a char outside CP1252, or bytes that aren't valid UTF-8),
  which also makes it a no-op on already-correct names. Decodes as `new TextDecoder('utf-8', {fatal: true})` does,
  which drops a leading byte order mark."""
  out = bytearray()
  for ch in s:
    cp = ord(ch)
    if cp <= 0xFF:
      out.append(cp)
    elif cp in CP1252_TO_BYTE:
      out.append(CP1252_TO_BYTE[cp])
    else:
      return None
  raw = bytes(out)
  if raw.startswith(b"\xef\xbb\xbf"):
    raw = raw[3:]
  try:
    return raw.decode("utf-8")
  except UnicodeDecodeError:
    return None


# CP437 high bytes (0x80-0xA5) that decode to Latin letters: the only bytes that can legitimately appear inside a
# Swedish account name. A CP437 SIE file decoded as CP1252 turns these into the C1 specials above; reversing maps the
# char back to its byte, then to the CP437 letter. Bytes outside this set never occur in account names, so we refuse
# to reverse them (return None).
CP437_LETTER: dict[int, str] = {
  0x80: "Ç",
  0x81: "ü",
  0x82: "é",
  0x83: "â",
  0x84: "ä",
  0x85: "à",
  0x86: "å",
  0x87: "ç",
  0x88: "ê",
  0x89: "ë",
  0x8A: "è",
  0x8B: "ï",
  0x8C: "î",
  0x8D: "ì",
  0x8E: "Ä",
  0x8F: "Å",
  0x90: "É",
  0x91: "æ",
  0x92: "Æ",
  0x93: "ô",
  0x94: "ö",
  0x95: "ò",
  0x96: "û",
  0x97: "ù",
  0x98: "ÿ",
  0x99: "Ö",
  0x9A: "Ü",
  0xA0: "á",
  0xA1: "í",
  0xA2: "ó",
  0xA3: "ú",
  0xA4: "ñ",
  0xA5: "Ñ",
}


def reverse_cp437_mojibake(s: str) -> str | None:
  """Reverse a CP437-decoded-as-CP1252 name ("F”rmedlad" -> "Förmedlad", "™vriga" -> "Övriga"). Each char is mapped
  back to the byte CP1252 would have produced, then re-interpreted as CP437. Returns None when any high byte isn't a
  known CP437 letter (so it's a no-op on clean names and refuses to guess on symbols)."""
  out: list[str] = []
  changed = False
  for ch in s:
    cp = ord(ch)
    byte = cp if cp <= 0xFF else CP1252_TO_BYTE.get(cp, -1)
    if byte < 0:
      return None
    if byte < 0x80:
      out.append(ch)
    elif byte in CP437_LETTER:
      out.append(CP437_LETTER[byte])
      changed = True
    else:
      return None
  return "".join(out) if changed else None


def _utf16_units(s: str) -> list[int]:
  data = s.encode("utf-16-le", "surrogatepass")
  return [int.from_bytes(data[i : i + 2], "little") for i in range(0, len(data), 2)]


# JS `.` (no `s` or `u` flag) matches any UTF-16 code unit except these line terminators.
_JS_LINE_TERMINATORS = frozenset({0x0A, 0x0D, 0x2028, 0x2029})


def _lost_byte_matches(corrupted: str, candidate: str) -> bool:
  """`lostByteRegex(corrupted).test(candidate)`: the anchored pattern of the escaped name with each U+FFFD a single
  `.`. Every other character is a literal, so this compares UTF-16 code units position by position."""
  pattern = _utf16_units(corrupted)
  units = _utf16_units(candidate)
  if len(pattern) != len(units):
    return False
  for p, u in zip(pattern, units, strict=True):
    if p == 0xFFFD:
      if u in _JS_LINE_TERMINATORS:
        return False
    elif p != u:
      return False
  return True


def _uniq(xs: list[str]) -> list[str]:
  return list(dict.fromkeys(xs))


@dataclass(frozen=True, slots=True)
class RepairResult:
  corrected: str
  method: Literal["reverse", "reverse_cp437", "sibling_stripped", "sibling_lostbyte"]


def resolve_correct_name(corrupted: str, candidates: list[str]) -> RepairResult | None:
  """Resolve the correct name for a (possibly) corrupted account name.

  `candidates` = known names for the SAME account number from elsewhere (clean sibling rows + the BAS reference
  name). Corrupt candidates are ignored. Returns None when the name is already clean, or when no confident,
  unambiguous correction exists: the caller leaves the row untouched and reports it.
  """
  # Only genuinely-clean names are eligible repair targets, never another corrupted variant (e.g. a CP437-as-CP1252
  # "F”rmedlad frakt" must not be the target for the lost-byte "F�rmedlad frakt").
  clean = _uniq([c for c in candidates if c and is_clean(c)])

  # 1. Lost-byte: the byte is gone; match a sibling treating each U+FFFD as one wildcard char. Require exactly one
  #    distinct sibling so we never guess.
  if has_lost_byte(corrupted):
    matches = _uniq([c for c in clean if _lost_byte_matches(corrupted, c)])
    return RepairResult(matches[0], "sibling_lostbyte") if len(matches) == 1 else None

  # 2. Double-encoded (UTF-8-as-CP1252): reverse losslessly; recovers customs.
  if has_mojibake_signature(corrupted):
    rev = reverse_mojibake(corrupted)
    if rev and rev != corrupted and is_clean(rev):
      return RepairResult(rev, "reverse")
    return None

  # 3. CP437-as-CP1252 (a SIE file's diacritic byte rendered as a C1 special): also lossless. Only fires on a mid-word
  #    artifact (has_cp1252_artifact).
  if has_cp1252_artifact(corrupted):
    rev = reverse_cp437_mojibake(corrupted)
    if rev and rev != corrupted and is_clean(rev):
      return RepairResult(rev, "reverse_cp437")
    return None

  # 4. Stripped diacritics: restore from a de-accent-equal sibling that carries the diacritics this row lost.
  #    DIRECTIONAL GUARD: only act when the input is itself fully de-accented (no diacritics), so a CORRECT name is
  #    never "fixed" down to a stripped sibling. Require a unique clean sibling.
  if deaccent(corrupted) != corrupted:
    return None
  matches = _uniq([c for c in clean if c != corrupted and deaccent(c) == corrupted])
  return RepairResult(matches[0], "sibling_stripped") if len(matches) == 1 else None
