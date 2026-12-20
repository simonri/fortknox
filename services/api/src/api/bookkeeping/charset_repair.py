"""Charset signatures of names that went through a wrong decode (port of lib/bookkeeping/charset-repair.ts). Pure
functions only (no DB).

 - double_encoded: UTF-8 bytes were decoded as Windows-1252 and re-encoded as UTF-8 ("FÃ¶retagskonto",
   "Ã–vriga bankkonton", "Ã…rets resultat"). LOSSLESS to reverse (reverse_mojibake); the party resolver's preclean
   repairs counterparty names this way.
 - CP1252 artifact: a CP437/Latin-1 diacritic byte rendered as a Windows-1252 C1 special ("F”rmedlad").
   has_cp1252_artifact detects it; the SIE artifact scan counts such names in an uploaded file.
"""

import unicodedata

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
