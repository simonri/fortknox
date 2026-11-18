# ruff: noqa: E501 (the rail and noise regexes are kept whole, as in the TS)
"""Counterpart resolver, step one: the deterministic pre-pass (port of src/lib/parties/resolver/preclean.ts, ported
early by parties.api.01).

Everything a parser can settle is settled here, before the directory and long before a model reads anything. What
comes out is the text a reader should see (rail split off, method words and card suffixes gone, mojibake repaired),
the stable alias key the mapping engine already uses, and every anchor the string carries: a giro number, a domain, a
legal-form name, a VAT number, a country.

The TS regexes have no `u` flag; api.common.js_regex compiles them with JS semantics.
"""

from dataclasses import dataclass
from typing import Any, Literal

from api.bookkeeping.charset_repair import has_mojibake_signature, reverse_mojibake
from api.bookkeeping.counterparty_templates import normalize_counterparty_name
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.parties.classify import PartyLabel, classify_key
from api.parties.name_extract import extract_name_candidates, extract_vat_numbers


@dataclass(frozen=True, slots=True)
class Giro:
  scheme: Literal["bg", "pg"]
  value: str


@dataclass(frozen=True, slots=True)
class LegalName:
  name: str
  legal_form: str | None = None
  country: str | None = None


@dataclass(frozen=True, slots=True)
class Precleaned:
  raw: str
  # What a reader should see: repaired, rail and noise removed, trimmed.
  text: str
  # Bank-side identity of the string; the counterparty-template key.
  alias_key: str
  label: PartyLabel
  # Payment facilitator when the string is FACILITATOR*SUBMERCHANT.
  rail: str | None
  # The sub-merchant part of such a string, as written.
  sub_merchant: str | None
  giro: Giro | None
  domain: str | None
  # Payee read out of a Bankgiro/LB payment-file line.
  lb_payee: str | None
  # A company named with its legal form in the text.
  legal_name: LegalName | None
  vat_number: str | None
  # ISO 3166-1 alpha-2 written in the memo (",STOCKHOLM,SE Kortköp").
  country: str | None

  def to_dict(self) -> dict[str, Any]:
    return {
      "raw": self.raw,
      "text": self.text,
      "aliasKey": self.alias_key,
      "label": self.label,
      "rail": self.rail,
      "subMerchant": self.sub_merchant,
      "giro": {"scheme": self.giro.scheme, "value": self.giro.value} if self.giro else None,
      "domain": self.domain,
      "lbPayee": self.lb_payee,
      "legalName": {"name": self.legal_name.name, "legalForm": self.legal_name.legal_form, "country": self.legal_name.country} if self.legal_name else None,
      "vatNumber": self.vat_number,
      "country": self.country,
    }


# ── Charset ─────────────────────────────────────────────────────────────

# ISO 646-SE: the seven-bit Swedish set older bank feeds still emit, where the brace and bracket code points carry å ä
# ö. Only applied when the text has braces and no proper Swedish letters, so JSON-ish strings stay intact.
_ISO646_SE = {"{": "ä", "}": "å", "|": "ö", "[": "Ä", "]": "Å", "\\": "Ö", "¦": "ö"}
_ISO646_CHARS = js_re(r"[{}|[\]\\¦]")
_SWEDISH_LETTERS = js_re(r"[åäöÅÄÖ]")


def repair_charset(raw: str) -> str:
  s = raw
  if has_mojibake_signature(s):
    repaired = reverse_mojibake(s)
    s = repaired if repaired is not None else s
  if _ISO646_CHARS.search(s) and not _SWEDISH_LETTERS.search(s):
    s = "".join(_ISO646_SE.get(c, c) for c in s)
  return s


# ── Bankgiro / LB payment-file lines ────────────────────────────────────

# DBT. opens the payee (optionally its giro number first); the numbered fields 144, 240 and 350 open reference, amount
# and payer blocks. The payee is often cut at twelve characters, so it is a fragment, not a name.
_LB_LINE = js_re(r"\bDBT\.\s*(\d{3,4}-\d{4}|\d{7,10})?\s*([^\n]*?)\s+(?:144|240|350|Fnr)\b", "i")
_SPACES = js_re(r"\s+", "g")


def parse_lb_line(text: str) -> tuple[str, Giro | None] | None:
  m = _LB_LINE.search(text)
  if not m:
    return None
  payee = js_trim(_SPACES.sub(" ", m.group(2) or ""))
  if not payee:
    return None
  giro_raw = m.group(1)
  giro = Giro("bg", giro_raw) if giro_raw and "-" in giro_raw else None
  return payee, giro


# ── Payment rails ───────────────────────────────────────────────────────

# Visa's descriptor standard for facilitators is FACILITATOR*SUBMERCHANT. The rail is who the bank saw; the
# sub-merchant is who the money reached.
_RAILS = tuple(
  (js_re(source, flags), rail)
  for source, flags, rail in (
    (r"^PAYPAL\s*\*\s*(.+)$", "i", "PayPal"),
    (r"^PP\s*\*\s*(.+)$", "i", "PayPal"),
    (r"^KLARNA\s*\*\s*(.+)$", "i", "Klarna"),
    (r"^K\s*\*\s*(.+)$", "", "Klarna"),
    (r"^SP\s+([A-ZÅÄÖ][^\n]+)$", "", "Shopify Payments"),
    (r"^PADDLE\.NET\s*\*\s*(.+)$", "i", "Paddle"),
    (r"^FSP\s*\*\s*(.+)$", "i", "FastSpring"),
    (r"^GOOGLE\s*\*\s*(.+)$", "i", "Google Play"),
    (r"^SQ\s*\*\s*(.+)$", "i", "Square"),
    (r"^TST\s*\*\s*(.+)$", "i", "Toast"),
    (r"^(?:IZ|ZETTLE)[\s*_]*(.+)$", "i", "Zettle"),
    (r"^SUMUP\s*\*\s*(.+)$", "i", "SumUp"),
    (r"^NYX\s*\*\s*(.+)$", "i", "Svenska Betalsystem"),
    # Accounted's own Stripe descriptions: the payment names the payer.
    (r"^Stripe-betalning\s+(.+)$", "i", "Stripe"),
  )
)

# Strings where the star part is a reference, not a sub-merchant: the facilitator is the counterpart.
_RAIL_IS_COUNTERPART = tuple(
  (js_re(source, "i"), name)
  for source, name in (
    (r"^FACEBK\s*\*", "Meta"),
    (r"^AMZN\s*MKTP|^AMAZONMKTPLC|^AmazonMktplc", "Amazon"),
    (r"^APPLE\.COM\/BILL", "Apple"),
    (r"^BKG\s*\*?\s*BOOKING\.COM|^BKG\s+HOTEL\s+AT\s+BOOKING", "Booking.com"),
    # Stripe's own fees, refunds and settlement lines.
    (r"^Stripe-avgift|^Stripe-återbetalning|^Stripe:\s", "Stripe"),
  )
)
_BARE_REFERENCE = js_re(r"^[\d\s-]+$")


def split_rail(text: str) -> tuple[str | None, str | None, str | None]:
  """(rail, sub_merchant, rail_counterpart)."""
  for re_, name in _RAIL_IS_COUNTERPART:
    if re_.search(text):
      return None, None, name
  for re_, rail in _RAILS:
    m = re_.search(text)
    if m and m.group(1):
      sub = js_trim(m.group(1))
      # A bare reference after the star ("SHOPIFY* 54983") names nothing.
      if _BARE_REFERENCE.search(sub):
        return rail, None, None
      return rail, sub, None
  return None, None, None


# ── Noise ───────────────────────────────────────────────────────────────

_METHOD_WORDS = js_re(
  r"\b(?:kortköp\/uttag|kortköp|kortkop|kortkp|uttag|överföring via internet|bg-bet\. via internet|pg-bet\. via internet|bg-bet|pg-bet|via internet|autogiro|swish skickad|swish|card transaction of [\d.,]+ [A-Z]{3} issued by)\b",
  "gi",
)
_CARD_SUFFIX = js_re(r"\bK\d{4}\b:?", "g")
_LEADING_DATE = js_re(r"^(?:kortköp|kortkop)?\s*\d{6}\s+", "i")
_DATE_FRAGMENT = js_re(r"\/?\b\d{2}-\d{2}-\d{2}\b", "g")
_CARD_NUMBER = js_re(r"\b\d{4}\s\d{2}XX\sXXXX\s\d{4}\b", "g")
_PURCHASE_DATE = js_re(r"\bPurchase Date\b.*$", "i")
_WISE_CARD_PREFIX = js_re(r"^(?:FEE-)?CARD-\d+\s*", "i")
_TRAILING_REF = js_re(r"\s+(?:\d{5,}|[A-Z]\d{6,}|[A-Z0-9]{8,})$")
# ",SAN FRANCISCO,US", ",4029357733,US" and ",US": the memo's location tail.
_CITY_COUNTRY = js_re(r",\s*(?:[A-ZÅÄÖa-zåäö][A-ZÅÄÖa-zåäö .'-]{1,30}|[\d+\s-]{5,}),\s*([A-Z]{2})\s*$")
_COUNTRY_ONLY = js_re(r",\s*([A-Z]{2})\s*$")
_TRAILING_DIGIT_SEGMENT = js_re(r",\s*[\d+\s-]{5,}\s*$")
_PUNCT_EDGES = js_re(r"^[\s,:;.*-]+|[\s,:;.*-]+$", "g")


def strip_noise(text: str) -> tuple[str, str | None]:
  """(text, country)."""
  s = _WISE_CARD_PREFIX.sub("", text, count=1)
  s = _LEADING_DATE.sub("", s, count=1)
  country: str | None = None
  s = _METHOD_WORDS.sub(" ", s)
  s = _CARD_SUFFIX.sub(" ", s)
  s = _CARD_NUMBER.sub(" ", s)
  s = _PURCHASE_DATE.sub(" ", s, count=1)
  s = _DATE_FRAGMENT.sub(" ", s)
  s = js_trim(_SPACES.sub(" ", s))
  cc = _CITY_COUNTRY.search(s) or _COUNTRY_ONLY.search(s)
  if cc:
    country = cc.group(1)
    s = s[: cc.start()]
  s = _TRAILING_DIGIT_SEGMENT.sub("", s, count=1)
  s = _TRAILING_REF.sub("", s, count=1)
  s = _PUNCT_EDGES.sub("", s)
  s = js_trim(_SPACES.sub(" ", s))
  return s, country


# ── Anchors ─────────────────────────────────────────────────────────────

_DOMAIN = js_re(r"\b((?:[a-z0-9-]+\.)+(?:com|se|io|net|org|co|ai|app|dev|eu|nl|de|uk|dk|no|fi|us|shop|store|me|tv|info))\b(?:\/[a-z0-9]*)?", "i")
_GIRO_IN_TEXT = js_re(r"\b(BG|PG)\s*0*(\d{3,4})-?(\d{4})\b", "i")
_WWW = js_re(r"^www\.")


def extract_domain(text: str) -> str | None:
  m = _DOMAIN.search(text)
  if not m:
    return None
  # "apple.combill" is a broken "apple.com/bill"; keep the host part only.
  return _WWW.sub("", m.group(1).lower(), count=1)


def extract_giro(text: str) -> Giro | None:
  m = _GIRO_IN_TEXT.search(text)
  if not m:
    return None
  return Giro("bg" if m.group(1).lower() == "bg" else "pg", f"{m.group(2)}-{m.group(3)}")


# ── The pass ────────────────────────────────────────────────────────────


def preclean(raw: str) -> Precleaned:
  repaired = repair_charset(js_trim(raw))
  lb = parse_lb_line(repaired)
  after_lb = lb[0] if lb else repaired
  rail, sub_merchant, rail_counterpart = split_rail(after_lb)
  for_noise = rail_counterpart if rail_counterpart is not None else sub_merchant if sub_merchant is not None else after_lb
  stripped, country = strip_noise(for_noise)
  text = stripped or js_trim(for_noise) or repaired
  alias_key = normalize_counterparty_name(raw) or js_trim(raw).lower()
  label = classify_key(alias_key)
  legal = next((c for c in extract_name_candidates(text) if c.source in ("legal_form", "country")), None)
  vats = extract_vat_numbers(repaired)
  vat = vats[0] if vats else None
  return Precleaned(
    raw=raw,
    text=text,
    alias_key=alias_key,
    label=label,
    rail=rail,
    sub_merchant=sub_merchant,
    giro=(lb[1] if lb and lb[1] else None) or extract_giro(repaired),
    domain=extract_domain(repaired),
    lb_payee=lb[0] if lb else None,
    legal_name=LegalName(legal.name, legal.legal_form, legal.country) if legal else None,
    vat_number=vat.vat if vat else None,
    country=country or (legal.country if legal else None) or (vat.country if vat else None),
  )
