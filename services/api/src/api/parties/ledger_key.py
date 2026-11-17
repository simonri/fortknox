# ruff: noqa: E501 (the rule regexes are kept whole, as in the TS)
"""Legibility key for a voucher description: the identity string an observed party is grouped and displayed by (port
of src/lib/parties/ledger-key.ts, ported early by parties.api.01).

Built on top of normalize_counterparty_name() (the TS mirror of SQL normalize_counterparty_key) and adds the stages
the AP registers of Fortnox, Visma and BL make necessary: "Levfakt BEIJER BYGGMATERIAL AB (2089)" and "Levfakt Beijer
Byggmaterial AB, 097" must land on one key, "Leverantörsfaktura från 18 Loopia" on "loopia".

Accounted mirrored this in SQL as public.ledger_key(); Fortknox has no SQL copy, so get_observed_parties keys its
descriptions with this function (api.parties.observed).

"inköp" is deliberately not a stripped prefix: it turns the generic "inköp av varor" into a vendor-looking "varor".
"""

from api.bookkeeping.counterparty_templates import TRAILING_MONTH_TOKENS, normalize_counterparty_name
from api.common.js_regex import js_re
from api.common.zod import js_trim

_AP_PREFIX = js_re(r"^(levfakt|levfkt|leverantörsfaktura från|leverantörsfaktura|levbet|faktura|kvitto|utgift)\s+")
_LEADING_SUPPLIER_NUMBER = js_re(r"^\d{1,5}\s+")
_TRAILING_SHORT_DIGITS = js_re(r"(\s+\d{1,3})+$")
_BANK_METHOD = js_re(r"(kortköp\/uttag|kortkp\/uttag|överföring via internet|bg-bet\.? via internet|pg-bet\.? via internet|bg-bet\.?|autogiro)", "gi")
_GIRO_REFERENCE = js_re(r"\b(bg|pg)\s*\d{5,}\b", "gi")
_CARD_REFERENCE = js_re(r"\bk\d{3,6}\b", "gi")
_LONG_DIGITS = js_re(r"\b\d{6,}\b", "g")
_SPACES = js_re(r"\s+", "g")


def has_letter(s: str) -> bool:
  """`/\\p{L}/u.test(s)`: str.isalpha() is exactly the Unicode letter categories (Lu, Ll, Lt, Lm, Lo)."""
  return any(c.isalpha() for c in s)


def pre_clean(raw: str) -> str:
  """What our own booking flows write: "<counterpart> · <note>", bank method tokens and long references. Keep the head
  before " · " (or, when the head has no letters, the text after it up to the first comma), drop the tokens."""
  pre = raw
  sep = pre.find(" · ")
  if sep >= 0:
    head = pre[:sep]
    if not has_letter(head):
      head = pre[sep + 3 :].split(",")[0]
    pre = head
  pre = _BANK_METHOD.sub(" ", pre)
  pre = _GIRO_REFERENCE.sub(" ", pre)
  pre = _CARD_REFERENCE.sub(" ", pre)
  return _LONG_DIGITS.sub(" ", pre)


def _strip_key(k: str, prefix: object, leading: object, trailing: object) -> str:
  stripped = prefix.sub("", k, count=1)  # type: ignore[attr-defined]
  stripped = leading.sub("", stripped, count=1)  # type: ignore[attr-defined]
  stripped = trailing.sub("", stripped, count=1)  # type: ignore[attr-defined]
  stripped = js_trim(_SPACES.sub(" ", stripped))
  return k if stripped == "" else stripped


def ledger_key(raw: str | None) -> str:
  k = normalize_counterparty_name(pre_clean(raw or ""))
  if not k:
    return ""
  return _strip_key(k, _AP_PREFIX, _LEADING_SUPPLIER_NUMBER, _TRAILING_SHORT_DIGITS)


_CORE_AP_PREFIX = js_re(r"^(levfakt|levfkt|lev\.?fakt\.?|leverantörsfaktura från|leverantörsfaktura|levbet\.?|kvitto|faktura|utgift|inköp)\s+")
_CORE_DIGITS = js_re(r"\b\d+\b", "g")
_CORE_LEGAL_FORM = js_re(r"\b(ab|aktiebolag|hb|kb|sverige|sweden|ltd|limited|oy|gmbh|inc|sarl|publ|filial)\b", "g")
_CORE_NON_LETTERS = js_re(r"[^a-zåäöé ]+", "g")


def core_key(key: str) -> str:
  """The "core" of a key: what is left when AP prefixes, digit runs and legal form suffixes are gone. Two keys with
  one core are the same trade name, which is NOT the same party (Fortnox AB and Fortnox Finans AB share one), so the
  core only ever ranks or annotates candidates; it never merges."""
  s = _CORE_AP_PREFIX.sub("", key.lower(), count=1)
  s = _CORE_DIGITS.sub("", s)
  s = _CORE_LEGAL_FORM.sub("", s)
  s = _CORE_NON_LETTERS.sub(" ", s)
  return " ".join(t for t in _SPACES.split(s) if t)


_DISPLAY_PREFIX = js_re(
  r"^(levfakt|levfkt|lev\.?fakt\.?|leverantörsfaktura från\s+\d*|leverantörsfaktura|levbet\.?|kundbet\.?|kundfaktura|kundfakt|inbetalning från|inbetalning|utbetalning till|utbetalning|betalning till|betalning|faktura från|faktura|kvitto|utgift)\s+",
  "i",
)
_DISPLAY_SUFFIX = js_re(r"(\s*[,(]\s*\d{1,6}\s*\)?|\s+\d{1,4})+$")
_DISPLAY_LEADING_NUMBER = js_re(r"^\d{6,10}[,\s]+")
_DISPLAY_EDGES = js_re(r"^[,\s]+|[,\s]+$", "g")


def _utf16_len(s: str) -> int:
  return len(s.encode("utf-16-le", "surrogatepass")) // 2


def display_name_from_voucher_text(raw: str) -> str:
  """A display name from raw voucher text: the AP/AR prefix and the supplier number go, the casing and the legal form
  stay. "Levfakt BEIJER BYGGMATERIAL AB (2089)" reads "BEIJER BYGGMATERIAL AB"; "Kundbet Acme Konsult AB" reads
  "Acme Konsult AB". Used only when no document carries a printed name; nothing here is generated, only removed."""
  cleaned = js_trim(pre_clean(raw))
  cleaned = _DISPLAY_PREFIX.sub("", cleaned, count=1)
  cleaned = _DISPLAY_LEADING_NUMBER.sub("", cleaned, count=1)
  cleaned = _DISPLAY_SUFFIX.sub("", cleaned, count=1)
  cleaned = _SPACES.sub(" ", cleaned)
  cleaned = js_trim(_DISPLAY_EDGES.sub("", cleaned))
  named = strip_trailing_when_and_who(cleaned)
  if _utf16_len(named) >= 2:
    return named
  return cleaned if _utf16_len(cleaned) >= 2 else js_trim(raw)


# Legal forms that look like initials but name the company: never stripped.
LEGAL_FORM_TOKENS = frozenset({"AB", "HB", "KB", "EF", "AS", "SA", "NV", "BV", "SE", "OY", "AG", "SL", "SP", "SRL", "SPA"})

# Legal forms that are words in their own right, matched in any case.
LEGAL_FORM_WORDS = frozenset(
  {
    *("ab", "aktiebolag", "hb", "kb", "ltd", "limited", "oy", "gmbh", "inc", "sarl", "publ", "filial"),
    *("pbc", "llc", "plc", "corp", "corporation", "aps", "srl", "spa", "sas", "bv", "nv", "ag"),
  }
)

_LEGAL_FORM_PUNCT = js_re(r"[.,()]", "g")


def has_legal_form(name: str) -> bool:
  """Whether a name carries a legal form: "Anthropic, PBC", "Visma Spcs AB", "Anthropic Ireland Limited". A name that
  does is a legal entity, not a brand; the short ambiguous forms (AS, SE, EF, SA, SP) count only written in capitals."""
  for raw in _SPACES.split(name):
    t = _LEGAL_FORM_PUNCT.sub("", raw)
    if t.lower() in LEGAL_FORM_WORDS or (t == t.upper() and t in LEGAL_FORM_TOKENS):
      return True
  return False


_INITIALS_UPPER = js_re(r"^[A-ZÅÄÖ]{1,2}$")
_INITIAL_LOWER = js_re(r"^[a-zåäö]$")


def strip_trailing_when_and_who(s: str) -> str:
  """ "KjellCo Oktober", "Resend Jul", "Supabase JW Maj", "Kontorsplatser j": a trailing month or a one- or two-letter
  initial says when and who, not which company. Same rule as the bank-side key, minus the legal forms ("Visma Spcs
  AB" keeps its AB). Always keeps at least one token."""
  tokens = [t for t in _SPACES.split(js_trim(s)) if t]
  while len(tokens) > 1:
    last = tokens[-1]
    if last.upper().replace(".", "") in LEGAL_FORM_TOKENS:
      break
    is_month = last.lower() in TRAILING_MONTH_TOKENS
    is_initials = bool(_INITIALS_UPPER.search(last)) or bool(_INITIAL_LOWER.search(last))
    if not is_month and not is_initials:
      break
    tokens.pop()
  return " ".join(tokens)


_LEGACY_AP_PREFIX = js_re(r"^(levfakt|levfkt|leverantörsfaktura från|leverantörsfaktura|levbet|faktura|kvitto|utgift)\s+")


def legacy_ledger_key(raw: str | None) -> str:
  """The ledger key as it was computed before 2026-09-04: the whole description normalised, with only the AP prefix
  and short numbers stripped. Parties confirmed under that key keep it as an alias; build_suggestions asks this for
  every voucher text and attaches the new key to the party that already owns the old one."""
  k = normalize_counterparty_name(raw or "")
  if not k:
    return ""
  return _strip_key(k, _LEGACY_AP_PREFIX, _LEADING_SUPPLIER_NUMBER, _TRAILING_SHORT_DIGITS)
