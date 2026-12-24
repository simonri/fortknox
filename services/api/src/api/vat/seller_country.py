"""Where the seller of a purchase is, read off its document: Sweden, another EU country or outside the EU (port of
src/lib/vat/seller-country.ts). It decides how the purchase's VAT is booked (Swedish input VAT, or omvänd
betalningsskyldighet with the basis in ruta 21 or 22) and which supplier type a new supplier card gets.

Deterministic, the first that answers wins:
  1. the VAT number's prefix (EL is Greece; XI is the United Kingdom, right for the services this decides), when the
     number has its member state's format, except a Swedish number beside an address that names another country
     (swedish_vat_number_abroad), which decides nothing;
  2. the IBAN's country;
  3. a Swedish organisationsnummer (ten digits, the hyphen optional);
  4. a country named in the address, by the pickers' names in Swedish and English, the last one named winning, and a US
     state, by name or by its two letters, before a ZIP code.
An unknown seller stays unknown; looks_foreign says apart whether it looks foreign, so the caller can ask the person.

A seller identity is a mapping with the extraction's supplier keys: vatNumber, iban, orgNumber, address. Ported ahead by
banking.delta.17 (stubs/banking.csv).
"""

import re
from collections.abc import Callable, Iterator, Mapping
from typing import Any, Literal, NamedTuple, TypedDict

from api.common.invariants.vat_number import is_malformed_eu_vat_number
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.currency.currency_utils import is_kronor_currency
from api.vat.country_codes import COUNTRY_OPTIONS, country_code_of_printed_name, vat_number_country_prefix
from api.vat.eu_countries import is_eu_member_country

type SellerRegion = Literal["se", "eu", "non_eu"]
type SellerCountrySource = Literal["vat_number", "iban", "org_number", "address"]
type SupplierTypeForRegion = Literal["swedish_business", "eu_business", "non_eu_business"]
type SellerIdentity = Mapping[str, Any]


class SellerCountry(TypedDict):
  country: str | None
  region: SellerRegion | None
  source: SellerCountrySource | None


_SWEDEN = "SE"


def region_of_country(country: str) -> SellerRegion:
  code = country.upper()
  if code == _SWEDEN:
    return "se"
  return "eu" if is_eu_member_country(code) else "non_eu"


def supplier_type_for_region(region: SellerRegion) -> SupplierTypeForRegion:
  """supplierTypeForRegion: the supplier type each region registers as (suppliers.supplier_type)."""
  if region == "se":
    return "swedish_business"
  return "eu_business" if region == "eu" else "non_eu_business"


# Ten digits, the hyphen before the last four optional (16 prefix allowed).
_SWEDISH_ORG_NUMBER = js_re(r"^(?:16)?\d{6}-?\d{4}$")
_DIGIT = js_re(r"\d")
_SPACE = js_re(r"\s")
_SPACES = js_re(r"\s+")
_IBAN = js_re(r"^([A-Z]{2})\d{2}[A-Z0-9]{8,30}$")


def _field(identity: SellerIdentity | None, key: str) -> str | None:
  value = (identity or {}).get(key)
  return value if isinstance(value, str) else None


def _vat_number_country(vat_number: str | None) -> str | None:
  """The country a VAT number's prefix names. A prefix with no digits after it is no VAT number, and neither is an EU
  prefix whose national part is not that state's number ("SESL000D", crm#1411): the next source decides then."""
  prefix = vat_number_country_prefix(vat_number)
  if not prefix or not _DIGIT.search(vat_number or "") or is_malformed_eu_vat_number(vat_number):
    return None
  return {"EL": "GR", "XI": "GB"}.get(prefix, prefix)


def _iban_country(iban: str | None) -> str | None:
  match = _IBAN.search(_SPACE.sub("", iban).upper()) if iban else None
  return match.group(1) if match else None


# Country names as an address prints them. "Island" (Iceland in Swedish) is an English word in addresses (Rhode Island).
_COUNTRY_NAMES: tuple[tuple[str, str], ...] = (
  *((name, c["code"]) for c in COUNTRY_OPTIONS for name in (c["nameEn"], c["name"]) if name != "Island"),
  ("Northern Ireland", "GB"),
  ("Nordirland", "GB"),
  ("United States of America", "US"),
  ("U.S.A.", "US"),
  ("Förenta staterna", "US"),
  ("Great Britain", "GB"),
  ("England", "GB"),
  ("Scotland", "GB"),
  ("Skottland", "GB"),
  ("Wales", "GB"),
  ("Deutschland", "DE"),
  ("Czechia", "CZ"),
  ("Holland", "NL"),
)

_US_STATE_NAMES = (
  "Alabama",
  "Alaska",
  "Arizona",
  "Arkansas",
  "California",
  "Colorado",
  "Connecticut",
  "Delaware",
  "Florida",
  "Georgia",
  "Hawaii",
  "Idaho",
  "Illinois",
  "Indiana",
  "Iowa",
  "Kansas",
  "Kentucky",
  "Louisiana",
  "Maine",
  "Maryland",
  "Massachusetts",
  "Michigan",
  "Minnesota",
  "Mississippi",
  "Missouri",
  "Montana",
  "Nebraska",
  "Nevada",
  "New Hampshire",
  "New Jersey",
  "New Mexico",
  "New York",
  "North Carolina",
  "North Dakota",
  "Ohio",
  "Oklahoma",
  "Oregon",
  "Pennsylvania",
  "Rhode Island",
  "South Carolina",
  "South Dakota",
  "Tennessee",
  "Texas",
  "Utah",
  "Vermont",
  "Virginia",
  "Washington",
  "West Virginia",
  "Wisconsin",
  "Wyoming",
)

_US_STATE_CODES = (
  "AL|AK|AZ|AR|CA|CO|CT|DE|DC|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY"
)

# What may follow a US ZIP: the end, a comma or line break, or the country's name.
_AFTER_ZIP = r"(?=\s*(?:$|[,\n]|USA\b|U\.S\.A\.|United States))"

# "San Francisco, CA 94107". The ZIP ending it keeps a European postcode with its country prefix ("DE 10117 Berlin") from
# reading as one.
_US_STATE_ZIP = js_re(rf",\s*(?:{_US_STATE_CODES})\.?\s+\d{{5}}(?:-\d{{4}})?{_AFTER_ZIP}")

# A state named in full before a ZIP code: "Austin, Texas 78701".
_US_STATE_NAME_ZIP = js_re(rf"\b(?:{'|'.join(_US_STATE_NAMES)})\s*,?\s+\d{{5}}(?:-\d{{4}})?{_AFTER_ZIP}", "i")

_NAME_PATTERNS = tuple((re.compile(re.escape(name), re.IGNORECASE), code) for name, code in _COUNTRY_NAMES)


class _NamedCountry(NamedTuple):
  at: int
  end: int
  code: str


def _whole_names(pattern: re.Pattern[str], text: str) -> Iterator[re.Match[str]]:
  r"""`text.matchAll(/(?<![\p{L}])name(?![\p{L}])/giu)`: str.isalpha() is the Unicode letter categories."""
  pos = 0
  while match := pattern.search(text, pos):
    if text[match.start() - 1 : match.start()].isalpha() or text[match.end() : match.end() + 1].isalpha():
      pos = match.start() + 1
      continue
    yield match
    pos = match.end()


def _named_countries(address: str | None) -> list[_NamedCountry]:
  """Every country the address names on its own, where it stands. A US state before its ZIP counts like the country's
  name; a name inside a longer one (Ireland in Northern Ireland) is never counted on its own."""
  text = js_trim(address or "")
  if not text:
    return []
  found = [_NamedCountry(m.start(), m.end(), code) for pattern, code in _NAME_PATTERNS for m in _whole_names(pattern, text)]
  found += [_NamedCountry(m.start(), m.end(), "US") for pattern in (_US_STATE_ZIP, _US_STATE_NAME_ZIP) for m in pattern.finditer(text)]
  return [one for one in found if not any(o.at <= one.at and o.end >= one.end and o.end - o.at > one.end - one.at for o in found)]


def country_from_address(address: str | None) -> str | None:
  """countryFromAddress: the country an address names, or None. The last name in the text wins (an address ends with its
  country, and a street can be called Ireland Road)."""
  named = _named_countries(address)
  return max(named, key=lambda one: one.at).code if named else None


def swedish_vat_number_abroad(identity: SellerIdentity | None) -> str | None:
  """swedishVatNumberAbroad: the country the address names when the VAT number is Swedish and the address is abroad, else
  None. A business established abroad can register for VAT in Sweden; whether it is established here for the sale (ML
  2023:200 16 kap. 4 §) decides whether it owes the VAT or the buyer does (16 kap. 9 §), and the document does not tell.
  The caller asks the person."""
  if _vat_number_country(_field(identity, "vatNumber")) != _SWEDEN:
    return None
  return _country_ending_address(_field(identity, "address"))


# What may follow an address's country, then the end: digits and punctuation, or one postcode of up to ten letters, digits,
# spaces or hyphens with a digit among them ("SW1A 1AA"). Prose after the name is no postcode.
_AFTER_COUNTRY = js_re(r"^(?:[\s\d.,-]*|[\s.,-]*(?=[A-Za-z0-9 -]*\d)[A-Za-z0-9][A-Za-z0-9 -]{0,9}[\s.,]*)$")

# A phone number with its label, to the end of its part: "Tel +65 6123 4567".
_LABELLED_PHONE = js_re(r"\b(?:tel|tfn|telefon|phone|ph|fax|mob|mobile)\b\.?\s*:?\s*[+(\d][^,\n]*", "i")

# A part that is no place: an e-mail, a web address, or a labelled e-mail, web address or registration number (and, tested
# apart, one without any letter).
_NOT_A_PLACE = js_re(r"^(?:.*@.*|(?:www\.|https?:\/\/).*|(?:e-?mail|e-?post|web(?:site)?|webb|vat|tax|gst|org|reg|momsreg)\b.*[\d.].*)$", "i")
_PART = js_re(r"[,\n]")
_CODE_PART = js_re(r"^[A-Za-z]{2}$")
_DOTTED_CODE_PART = js_re(r"^(?:[A-Za-z]\.){2,3}$")
_PIECE = js_re(r"\s*[/()]\s*|\s+-\s+")


def _is_no_place(part: str) -> bool:
  return not any(ch.isalpha() for ch in part) or _NOT_A_PLACE.search(part) is not None


def _without_trailing_contact(text: str) -> str:
  parts = _PART.split(_LABELLED_PHONE.sub("", text))
  while parts and _is_no_place(js_trim(parts[-1])):
    parts.pop()
  return js_trim(",".join(parts))


def _without_postcode(text: str) -> str:
  """A name without the postcode words before or after it, in any script's digits: "Malaysia" of "50000 Malaysia"."""
  words = _SPACES.split(js_trim(text))
  has_digit: Callable[[str], bool] = lambda word: any(ch.isdecimal() for ch in word)  # noqa: E731
  while words and has_digit(words[0]):
    words.pop(0)
  while words and has_digit(words[-1]):
    words.pop()
  return " ".join(words)


def _country_of_last_part(text: str) -> str | None:
  """The country an address's last part names, or None. A code counts only as the whole part ("..., DE", "..., U.K."); a
  name of three letters or more counts with a postcode beside it, or as one side of a slash, a dash or brackets."""
  part = js_trim(_PART.split(text)[-1])
  if _CODE_PART.search(part) or _DOTTED_CODE_PART.search(part):
    return country_code_of_printed_name(part.replace(".", ""))
  for piece in (part, *_PIECE.split(part)):
    name = _without_postcode(piece)
    if sum(ch.isalpha() for ch in name) < 3:
      continue
    if code := country_code_of_printed_name(name):
      return code
  return None


def _country_ending_address(address: str | None) -> str | None:
  """The country other than Sweden that ends an address, or None. Stricter than country_from_address, since it overrules a
  Swedish VAT number: the name must close the address (a postcode, a phone number, an e-mail or a web address may follow),
  an address that names Sweden anywhere is Swedish, and a last part that is a country's code or any name a document prints
  for it counts. A wrong country here only makes the caller ask; a missed one lets Swedish VAT be deducted."""
  text = _without_trailing_contact(js_trim(address or ""))
  if not text:
    return None
  named = _named_countries(text)
  if any(one.code == _SWEDEN for one in named):
    return None
  if named:
    last = max(named, key=lambda one: one.at)
    if _AFTER_COUNTRY.search(text[last.end :]):
      return last.code
  printed = _country_of_last_part(text)
  return printed if printed and printed != _SWEDEN else None


def seller_country(identity: SellerIdentity | None) -> SellerCountry:
  """sellerCountry: the seller's country, by the order in the module docstring."""
  unknown: SellerCountry = {"country": None, "region": None, "source": None}
  if swedish_vat_number_abroad(identity):
    return unknown
  if from_vat := _vat_number_country(_field(identity, "vatNumber")):
    return {"country": from_vat, "region": region_of_country(from_vat), "source": "vat_number"}
  if from_iban := _iban_country(_field(identity, "iban")):
    return {"country": from_iban, "region": region_of_country(from_iban), "source": "iban"}
  org = _SPACE.sub("", _field(identity, "orgNumber") or "")
  if org and _SWEDISH_ORG_NUMBER.search(org):
    return {"country": _SWEDEN, "region": "se", "source": "org_number"}
  if from_address := country_from_address(_field(identity, "address")):
    return {"country": from_address, "region": region_of_country(from_address), "source": "address"}
  return unknown


_SWEDISH_SIGNS = (
  js_re(r"\b\d{3} \d{2}\b"),
  js_re(r"\bSE-?\s?\d{3}\s?\d{2}\b", "i"),
  js_re(r"(?:gatan|vägen|väg|torget|gränd|allén|plan|backe)\b", "i"),
  js_re(r"[åäöÅÄÖ]"),
)


def looks_foreign(currency: str | None, address: str | None) -> bool:
  """looksForeign: whether the document looks like a foreign seller's although no country could be read: a foreign currency,
  or an address that does not read as Swedish. The caller asks the person then; it never decides the country."""
  if not is_kronor_currency(currency):
    return True
  text = js_trim(address or "")
  return bool(text) and not any(sign.search(text) for sign in _SWEDISH_SIGNS)
