"""Column detection and cell readers the register imports share (port of src/lib/import/shared/column-utils.ts)."""

import math
import re
import unicodedata
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from api.common.js_json import js_number
from api.common.zod import js_trim

type MatchTier = Literal["exact", "word", "substring"]

_TIER_RANK: dict[MatchTier, int] = {"exact": 3, "word": 2, "substring": 1}
# Below this a keyword matches a whole word only: 'nr' or 'id' sits inside too many other words.
_MIN_SUBSTRING_KEYWORD_LENGTH = 4
_JS_SPACES = re.compile("[\\s\ufeff]+")


def _split_camel_case(header: str) -> str:
  """`/(\\p{Ll}|\\d)(\\p{Lu})/gu` and `/(\\p{Lu}+)(\\p{Lu}\\p{Ll})/gu`, each match given a space between its groups."""
  categories = [unicodedata.category(c) for c in header]
  out: list[str] = []
  for i, char in enumerate(header):
    if i and categories[i] == "Lu":
      after_lower = categories[i - 1] == "Ll" or header[i - 1] in "0123456789"
      ends_acronym = categories[i - 1] == "Lu" and i + 1 < len(header) and categories[i + 1] == "Ll"
      if after_lower or ends_acronym:
        out.append(" ")
    out.append(char)
  return "".join(out)


def normalize(header: str) -> str:
  """normalize: a header for comparison: CamelCase split, lower case, and `_ - . /` and runs of white space one space."""
  text = js_trim(_split_camel_case(header).lower())
  return js_trim(_JS_SPACES.sub(" ", re.sub(r"[_\-./]", " ", text)))


def _phrase_at_word_edge(haystack: str, needle: str, *, both: bool) -> bool:
  start = haystack.find(needle)
  while start != -1:
    end = start + len(needle)
    before = start == 0 or haystack[start - 1] == " "
    after = end == len(haystack) or haystack[end] == " "
    if (before and after) if both else (before or after):
      return True
    start = haystack.find(needle, start + 1)
  return False


def match_tier(header: str, keywords: Sequence[str]) -> MatchTier | None:
  """matchTier: how well a header matches a field's keywords: the whole header, a whole word in it, or part of a word."""
  normalized = normalize(header)
  if not normalized:
    return None
  # Without its word breaks, so "KundNummer", "Kund nummer" and "Post nr" are exactly 'kundnummer' and 'postnr'.
  joined = normalized.replace(" ", "")
  best: MatchTier | None = None
  for raw in keywords:
    keyword = normalize(raw)
    if not keyword:
      continue
    if normalized == keyword or joined == keyword.replace(" ", ""):
      return "exact"
    if _phrase_at_word_edge(normalized, keyword, both=True):
      best = "word"
    elif best is None and len(keyword) >= _MIN_SUBSTRING_KEYWORD_LENGTH:
      if _phrase_at_word_edge(normalized, keyword, both=False) if " " in keyword else keyword in normalized:
        best = "substring"
  return best


def matches_keywords(header: str, keywords: Sequence[str]) -> bool:
  return match_tier(header, keywords) is not None


# Headers that number a record in the old system: never a name column, however well "Kundnummer" matches 'kund'.
EXTERNAL_NUMBER_KEYWORDS = (
  "number",
  "nummer",
  "nr",
  "no",
  "id",
  "supplier number",
  "supplier no",
  "supplier id",
  "customer number",
  "customer no",
  "customer id",
  "vendor number",
  "vendor no",
  "vendor id",
  "article number",
  "item number",
  "leverantörsnummer",
  "leverantorsnummer",
  "leverantörsnr",
  "leverantorsnr",
  "kundnummer",
  "kundnr",
  "artikelnummer",
  "artikelnr",
  "företagsnummer",
  "foretagsnummer",
)


@dataclass(frozen=True, slots=True)
class ColumnMatch:
  index: int
  tier: MatchTier


def find_column_match(headers: Sequence[str], keywords: Sequence[str], taken: set[int], *, reject: Collection[str] = ()) -> ColumnMatch | None:
  """findColumnMatch: the free column that matches best, the first on a tie, which is then taken. A header matching
  `reject` exactly or as a whole word is out for this field."""
  best: ColumnMatch | None = None
  for i, header in enumerate(headers):
    if i in taken:
      continue
    tier = match_tier(header, keywords)
    if tier is None or (reject and match_tier(header, tuple(reject)) in ("exact", "word")):
      continue
    if best is None or _TIER_RANK[tier] > _TIER_RANK[best.tier]:
      best = ColumnMatch(i, tier)
      if tier == "exact":
        break
  if best is not None:
    taken.add(best.index)
  return best


def find_column(headers: Sequence[str], keywords: Sequence[str], taken: set[int], *, reject: Collection[str] = ()) -> int | None:
  match = find_column_match(headers, keywords, taken, reject=reject)
  return match.index if match else None


def cell_or_null(value: Any) -> str | None:
  """cellOrNull: a cell's trimmed text, None when it is empty."""
  if value is None:
    return None
  if isinstance(value, bool):
    return "true" if value else "false"
  text = js_trim(js_number(value) if isinstance(value, int | float) else str(value))
  return text or None


def parse_payment_terms(value: Any) -> int | None:
  """parsePaymentTerms: the days in "30 dagar netto", None when absent or outside 0 to 365."""
  text = cell_or_null(value)
  match = re.search(r"-?[0-9]+", text) if text else None
  if match is None:
    return None
  days = float(match.group(0))
  return int(days) if math.isfinite(days) and 0 <= days <= 365 else None


def normalize_email(value: str | None) -> str | None:
  return js_trim(value).lower() or None if value else None


def normalize_name_key(value: str | None) -> str | None:
  """normalizeNameKey: what two records' names are compared on."""
  return js_trim(value).lower() or None if value else None
