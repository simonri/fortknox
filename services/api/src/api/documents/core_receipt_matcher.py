"""Core receipt matcher (port of src/lib/documents/core-receipt-matcher.ts, ported early by documents.api.01): the
pure matching functions extracted from the receipt-ocr extension so the document matching engine can reuse them.

The regular expressions are the TS sources compiled with JS semantics (`js_re`: ASCII `\\w`/`\\b`, JS whitespace),
and string lengths and the edit distance count UTF-16 code units, as JS strings do.

The variances and the confidence are scores, not money: they are computed on the doubles the TS held (`to_double`),
so every threshold (`< 0.01`, `< tolerance`, the 0.8 and 0.9 cut-offs) decides as it did (DECISIONS, documents.api.01).
"""

import math
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal

from api.common.js_regex import js_re
from api.money import equal_ore, js_math_round, to_double

type Number = Decimal | int | float

# How far a receipt's date may sit from the bank's before the date stops counting as agreement. Ten days, not three:
# a card purchase settles days after it happens, an international one routinely a week later, and a forwarded receipt
# carries the date of the purchase while the statement carries the date of the posting.
DATE_TOLERANCE_DAYS = 10
AMOUNT_TOLERANCE_PERCENT = 0.05

# Tolerance for a total that had to be converted into kronor first: Riksbanken publishes a mid rate and a card issuer
# charges its own, typically a point or two away. Measured against real statements, the spread ran 1.2% to 3%.
CONVERTED_AMOUNT_TOLERANCE_PERCENT = 0.09

# Flat discount on a confidence scored from a prominentAmounts fallback (bankintyg, avtal: no invoice-style total). A
# discount FACTOR, deliberately not a reduced amount weight inside calculate_match_confidence: scoring at full weight
# and discounting the result keeps agreement capped below certainty and disagreement at least as damning as it is for
# a real total.
FALLBACK_CONFIDENCE_FACTOR = 0.85

_SPECIAL = js_re(r"[^\w\såäöé]", "g")
_COMPANY_SUFFIX = js_re(r"\b(ab|hb|kb|ek|för|stiftelse)\b", "g")
_WHITESPACE = js_re(r"\s+", "g")
_TRIM = js_re(r"^\s+|\s+$", "g")


def _js_trim(s: str) -> str:
  return _TRIM.sub("", s)


def normalize_merchant_name(name: str) -> str:
  """Normalize a merchant name for comparison: special characters (but not Swedish letters), Swedish company suffixes
  and extra whitespace removed.

  FROZEN. `normalizeCounterpartyName` ends in this function, and its output is PERSISTED as
  `categorization_templates.counterparty_name` under UNIQUE (company_id, counterparty_name), with a hand-written SQL
  mirror `normalize_counterparty_key()`. To improve MATCHING, edit `normalize_for_match`, which nothing persists."""
  s = _SPECIAL.sub("", name.lower())
  s = _COMPANY_SUFFIX.sub("", s)
  s = _WHITESPACE.sub(" ", s)
  return _js_trim(s)


# Legal-form tokens that carry no identity. Deliberately wider than the frozen key normalizer's list: a receipt says
# "Adobe Systems Software Ireland Ltd" where the bank says "Adobe", and only the matcher needs to see through that.
_LEGAL_FORM_TOKENS = js_re(
  r"\b(ab|hb|kb|ek|för|stiftelse|inc|llc|ltd|limited|gmbh|oy|oyj|ap|aps|pbc|plc|sarl|bv|nv|corp|corporation|company|filial|int|international)\b",
  "g",
)
# Noise the Swedish card rails staple onto a merchant, observed in production: `Ryde Sweden AB  K8066 Kortköp/uttag`,
# `Kortköp 260612 Prime Video-*NL5EK5W`, `ELGIGANTEN S/25-07-14`.
_CARD_TOKEN = js_re(r"\bk\d{4}\b", "g")
_CARD_VERB = js_re(r"\bkort(kop|kop\/uttag)?\b|\buttag\b", "g")
# Swedish words a bank statement puts around a merchant name that are not part of it ("Utlägg Norwegian" is an expense
# reimbursement for a Norwegian ticket, not a company called Utlägg).
_PAYMENT_NOISE = js_re(r"\butl[aä]gg\b|\b[oö]verf[oö]ring\b|\bvia internet\b|\bbg-?bet\b|\bautogiro\b", "g")
_CARD_DATE_PREFIX = js_re(r"^\s*kortkop\s+\d{6}\s*")
_TRAILING_DATE = js_re(r"\s*\/?\s*\d{2}-\d{2}-\d{2}\s*$")
# Reference numbers, which banks glue straight onto the name ("GOOGLE ADS8047863617"), so no word boundary. Runs of
# three digits or fewer stay: they are often part of the identity ("Rusta Lindingö 135", "7-Eleven").
_LONG_DIGIT_RUN = js_re(r"\d{4,}", "g")
_DOMAIN_TAIL = js_re(r"\.(com|se|io|ai|co|net|org|nu|dk|no|fi|de|uk)\b", "g")
_COMBINING = js_re("[\u0300-\u036f]", "g")
_MANGLED = js_re("\\?{2,}|\ufffd", "g")
_PROCESSOR = js_re(r"[*_]+", "g")
_WWW = js_re(r"\bwww\b", "g")
_PUNCTUATION = js_re(r"[^\w\s]", "g")


def normalize_for_match(name: str) -> str:
  """Fold a merchant string down to the part that identifies it, for SIMILARITY ONLY. Nothing persists this, so it
  can be aggressive where the frozen key normalizer must not be: it is applied to BOTH sides of every comparison."""
  s = name.lower()
  # Banks disagree about diacritics: "kött", "koett" and the mangled "LINDING??" fold to the same base letters.
  s = _COMBINING.sub("", unicodedata.normalize("NFD", s))
  s = _MANGLED.sub(" ", s)
  s = s.replace("oe", "o").replace("ae", "a").replace("aa", "a")
  # A processor marker hides the merchant on one side or the other: GOOGLE*PLAY first, K*IKEA GALLE second.
  s = _PROCESSOR.sub(" ", s)
  s = _CARD_DATE_PREFIX.sub(" ", s, count=1)
  s = _TRAILING_DATE.sub(" ", s, count=1)
  s = _CARD_TOKEN.sub(" ", s)
  s = _CARD_VERB.sub(" ", s)
  s = _PAYMENT_NOISE.sub(" ", s)
  s = _DOMAIN_TAIL.sub(" ", s)
  s = _WWW.sub(" ", s)
  # Punctuation to space rather than nothing, so "Word,and" stays two tokens.
  s = _PUNCTUATION.sub(" ", s)
  s = _LONG_DIGIT_RUN.sub(" ", s)
  s = _LEGAL_FORM_TOKENS.sub(" ", s)
  return _js_trim(_WHITESPACE.sub(" ", s))


def _utf16(s: str) -> list[int]:
  data = s.encode("utf-16-le", errors="surrogatepass")
  return [int.from_bytes(data[i : i + 2], "little") for i in range(0, len(data), 2)]


def levenshtein_distance(str1: str, str2: str) -> int:
  """Levenshtein (edit) distance between two strings, over UTF-16 code units as the TS compared them."""
  a, b = _utf16(str1), _utf16(str2)
  m, n = len(a), len(b)
  previous = list(range(n + 1))
  for i in range(1, m + 1):
    current = [i] + [0] * n
    for j in range(1, n + 1):
      cost = 0 if a[i - 1] == b[j - 1] else 1
      current[j] = min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + cost)
    previous = current
  return previous[n]


def _words(s: str) -> list[str]:
  return [w for w in _WHITESPACE.split(s) if w]


def calculate_merchant_similarity(name1: str, name2: str) -> float:
  """Merchant name similarity from Levenshtein distance and word overlap: 0 (no match) to 1 (exact match)."""
  if not name1 or not name2:
    return 0
  # Matching-only folding: sees through card tokens, processor stars, transliterated diacritics and legal forms.
  n1 = normalize_for_match(name1)
  n2 = normalize_for_match(name2)
  if not n1 or not n2:
    return 0
  if n1 == n2:
    return 1
  # One contains the other. Also covers the bank's fixed-width truncation, which is a prefix by nature.
  if n2 in n1 or n1 in n2:
    return 0.9

  words1 = _words(n1)
  words2 = _words(n2)
  set1 = set(words1)
  set2 = set(words2)
  common = [w for w in words1 if w in set2]

  # Every token of the shorter name appears in the longer one ("Adobe" against "Adobe Systems Software Ireland").
  smaller, larger = (set1, set2) if len(set1) <= len(set2) else (set2, set1)
  if smaller and all(w in larger for w in smaller):
    return 0.9

  if common:
    overlap = len(common) / max(len(words1), len(words2))
    if overlap >= 0.5:
      return 0.7 + overlap * 0.2

  distance = levenshtein_distance(n1, n2)
  max_length = max(len(_utf16(n1)), len(_utf16(n2)))
  return 1 - distance / max_length


def amount_variance_for_match(
  receipt_total: Number | None,
  receipt_currency: str,
  receipt_sek: Number | None,
  tx_amount: Number,
  tx_currency: str,
  tx_sek: Number,
) -> float | None:
  """The relative amount variance between a bank transaction and an underlag total, currency-aware.

  None when the amounts cannot be compared: no underlag total, or different currencies with no SEK value for the
  underlag. That drops the amount weight in calculate_match_confidence instead of comparing raw magnitudes across
  currencies (what made a 750 EUR receipt match a 750 SEK transaction). Magnitudes are compared, because a bank
  expense row is negative while an underlag total is positive."""
  if receipt_total is None:
    return None
  abs_total = abs(to_double(receipt_total))
  if abs_total == 0:
    return None
  # Same currency: compare raw magnitudes (most reliable, needs no rate).
  if tx_currency.upper() == receipt_currency.upper():
    return abs(abs(to_double(tx_amount)) - abs_total) / abs_total
  # Different currencies: compare in SEK, but only with an SEK value for both.
  if receipt_sek is not None and abs(to_double(receipt_sek)) > 0:
    sek = abs(to_double(receipt_sek))
    return abs(abs(to_double(tx_sek)) - sek) / sek
  return None


def amount_agrees_for_match(
  receipt_total: Number | None,
  receipt_currency: str,
  receipt_sek: Number | None,
  tx_amount: Number,
  tx_currency: str,
  tx_sek: Number,
) -> bool | None:
  """Whether an underlag's amount is the bank row's own sum, not merely near it: equal to the öre in one currency
  (equal_ore), or, for a total that had to be converted into kronor, within CONVERTED_AMOUNT_TOLERANCE_PERCENT. None
  when the two cannot be compared, on the same terms as amount_variance_for_match.

  AMOUNT_TOLERANCE_PERCENT scores how near a sum is; this says whether it agrees at all. A recurring charge from one
  seller moves by a few kronor from one month to the next, so a sum 2% off is near enough to score well and is still
  the other month's document (crm#1962)."""
  if receipt_total is None or to_double(receipt_total) == 0:
    return None
  if tx_currency.upper() == receipt_currency.upper():
    return equal_ore(abs(to_double(tx_amount)), abs(to_double(receipt_total)))
  variance = amount_variance_for_match(receipt_total, receipt_currency, receipt_sek, tx_amount, tx_currency, tx_sek)
  return None if variance is None else variance <= CONVERTED_AMOUNT_TOLERANCE_PERCENT


@dataclass(frozen=True, slots=True)
class ProminentAmountMatch:
  variance: float
  # The printed amount that produced the variance.
  amount: Number
  # The document's own label for it ("Insatt belopp", "Engångspris").
  label: str | None


@dataclass(frozen=True, slots=True)
class ProminentAmount:
  amount: Number
  label: str | None


def best_prominent_amount_variance(
  amounts: Iterable[ProminentAmount | dict[str, object]],
  receipt_currency: str,
  tx_amount: Number,
  tx_currency: str,
  tx_sek: Number,
) -> ProminentAmountMatch | None:
  """Fallback amount variance for documents with no invoice-style total but one or more prominent amounts: the
  closest amount with its variance and label, or None when none is comparable. Same-currency only by construction
  (prominent amounts never carry an SEK value). Callers multiply the confidence by FALLBACK_CONFIDENCE_FACTOR."""
  best: ProminentAmountMatch | None = None
  for raw in amounts:
    candidate = raw if isinstance(raw, ProminentAmount) else ProminentAmount(amount=raw["amount"], label=raw.get("label"))  # type: ignore[arg-type]
    if not math.isfinite(to_double(candidate.amount)):
      continue
    variance = amount_variance_for_match(candidate.amount, receipt_currency, None, tx_amount, tx_currency, tx_sek)
    if variance is not None and (best is None or variance < best.variance):
      best = ProminentAmountMatch(variance=variance, amount=candidate.amount, label=candidate.label)
  return best


@dataclass(frozen=True, slots=True)
class MatchConfidence:
  confidence: float
  match_reasons: list[str] = field(default_factory=list)


def _js_int(v: float) -> str:
  """`${Math.round(v)}`: an integral double as JS prints it."""
  return str(int(js_math_round(v)))


def calculate_match_confidence(
  date_variance: float,
  amount_variance: float | None,
  merchant_similarity: float,
  date_tolerance: float = DATE_TOLERANCE_DAYS,
  amount_tolerance: float = AMOUNT_TOLERANCE_PERCENT,
) -> MatchConfidence:
  """A weighted match confidence from date (25%), amount (40%) and merchant (35%). The merchant weight is left out
  when the similarity is 0, and the amount weight when the amounts are not comparable (None), so the confidence is
  normalized over the active signals only."""
  reasons: list[str] = []
  total_weight = 0.0
  weighted = 0.0

  # A NaN variance stays NaN, as in Math.max (Python's max answers the 0.0): a document date that does not parse gives a NaN confidence.
  date_score = math.nan if math.isnan(date_variance) else max(0.0, 1 - date_variance / date_tolerance)
  if date_score >= 0.8:
    reasons.append("Exakt datum" if date_variance == 0 else f"Datum ±{_js_int(date_variance)} dagar")
  weighted += date_score * 0.25
  total_weight += 0.25

  if amount_variance is not None:
    amount_score = max(0.0, 1 - amount_variance / amount_tolerance)
    if amount_variance < 0.01:
      reasons.append("Exakt belopp")
    elif amount_variance < amount_tolerance:
      reasons.append(f"Belopp ±{_js_int(amount_variance * 100)}%")
    weighted += amount_score * 0.4
    total_weight += 0.4

  if merchant_similarity > 0:
    if merchant_similarity >= 0.9:
      reasons.append("Handlare matchar")
    elif merchant_similarity >= 0.6:
      reasons.append("Trolig handlarmatch")
    weighted += merchant_similarity * 0.35
    total_weight += 0.35

  confidence = weighted / total_weight if total_weight > 0 else 0.0
  return MatchConfidence(confidence=js_math_round(confidence * 100) / 100, match_reasons=reasons)


__all__ = [
  "AMOUNT_TOLERANCE_PERCENT",
  "CONVERTED_AMOUNT_TOLERANCE_PERCENT",
  "DATE_TOLERANCE_DAYS",
  "FALLBACK_CONFIDENCE_FACTOR",
  "MatchConfidence",
  "ProminentAmount",
  "ProminentAmountMatch",
  "amount_agrees_for_match",
  "amount_variance_for_match",
  "best_prominent_amount_variance",
  "calculate_match_confidence",
  "calculate_merchant_similarity",
  "levenshtein_distance",
  "normalize_for_match",
  "normalize_merchant_name",
]
