"""Customer and supplier country: ISO 3166-1 alpha-2 everywhere (src/lib/vat/country-codes.ts).

`customers.country` and `suppliers.country` are read as ISO codes by every consumer that cares (periodisk
sammanställning / SKV 5740, Peppol BIS Billing, the provider importers, the VAT-treatment rules). This module is the
single place that knows how to turn what a user, an agent or an old row says into a code, and which code goes with
which customer type.

getCountryOptions (a picker's order, by Intl.Collator) is read by the forms alone and lives in the web copy,
apps/web/src/lib/vat/country-codes.ts.
"""

import json
import re
import unicodedata
from functools import cache
from pathlib import Path
from typing import Literal, TypedDict

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.vat.eu_countries import EU_COUNTRIES, is_eu_member_country


class CountryOption(TypedDict):
  code: str  # ISO 3166-1 alpha-2
  name: str  # Swedish name
  nameEn: str  # English name


# Non-EU countries offered in the pickers. Not the whole ISO list: the API accepts any well-formed alpha-2 code, this is
# only what the form shows.
NON_EU_COUNTRIES: tuple[CountryOption, ...] = (
  {"code": "NO", "name": "Norge", "nameEn": "Norway"},
  {"code": "GB", "name": "Storbritannien", "nameEn": "United Kingdom"},
  {"code": "CH", "name": "Schweiz", "nameEn": "Switzerland"},
  {"code": "IS", "name": "Island", "nameEn": "Iceland"},
  {"code": "LI", "name": "Liechtenstein", "nameEn": "Liechtenstein"},
  {"code": "US", "name": "USA", "nameEn": "United States"},
  {"code": "CA", "name": "Kanada", "nameEn": "Canada"},
  {"code": "MX", "name": "Mexiko", "nameEn": "Mexico"},
  {"code": "BR", "name": "Brasilien", "nameEn": "Brazil"},
  {"code": "AU", "name": "Australien", "nameEn": "Australia"},
  {"code": "NZ", "name": "Nya Zeeland", "nameEn": "New Zealand"},
  {"code": "JP", "name": "Japan", "nameEn": "Japan"},
  {"code": "CN", "name": "Kina", "nameEn": "China"},
  {"code": "HK", "name": "Hongkong", "nameEn": "Hong Kong"},
  {"code": "KR", "name": "Sydkorea", "nameEn": "South Korea"},
  {"code": "IN", "name": "Indien", "nameEn": "India"},
  {"code": "SG", "name": "Singapore", "nameEn": "Singapore"},
  {"code": "TH", "name": "Thailand", "nameEn": "Thailand"},
  {"code": "AE", "name": "Förenade Arabemiraten", "nameEn": "United Arab Emirates"},
  {"code": "IL", "name": "Israel", "nameEn": "Israel"},
  {"code": "TR", "name": "Turkiet", "nameEn": "Turkey"},
  {"code": "UA", "name": "Ukraina", "nameEn": "Ukraine"},
  {"code": "RS", "name": "Serbien", "nameEn": "Serbia"},
  {"code": "ZA", "name": "Sydafrika", "nameEn": "South Africa"},
  {"code": "CO", "name": "Colombia", "nameEn": "Colombia"},
  {"code": "CW", "name": "Curaçao", "nameEn": "Curaçao"},
  {"code": "KN", "name": "Saint Kitts och Nevis", "nameEn": "Saint Kitts and Nevis"},
)

# Every country the pickers offer: the EU 27 first, then the non-EU list.
COUNTRY_OPTIONS: tuple[CountryOption, ...] = (
  *(CountryOption(code=c["code"], name=c["name"], nameEn=c["nameEn"]) for c in EU_COUNTRIES),
  *NON_EU_COUNTRIES,
)
_OPTION_BY_CODE = {c["code"]: c for c in COUNTRY_OPTIONS}

# Spellings that are neither an ISO code nor one of the two names above but that real rows and real spreadsheets carry.
# Keyed by folded name.
_NAME_ALIASES: dict[str, str] = {
  "sverige": "SE",
  "sweden": "SE",
  "deutschland": "DE",
  "holland": "NL",
  "the netherlands": "NL",
  "nederlanderna": "NL",
  "osterrike": "AT",
  "czech republic": "CZ",
  "czechia": "CZ",
  "tjeckien": "CZ",
  "republic of ireland": "IE",
  "usa": "US",
  "united states of america": "US",
  "u.s.a.": "US",
  "uk": "GB",
  "england": "GB",
  "great britain": "GB",
  "britain": "GB",
  "united kingdom of great britain and northern ireland": "GB",
  "norway": "NO",
  "norge": "NO",
  "schweiz": "CH",
  "switzerland": "CH",
  "suisse": "CH",
  "south korea": "KR",
  "republic of korea": "KR",
  "hong kong": "HK",
  "hong kong sar": "HK",
  "uae": "AE",
  "turkiye": "TR",
  "türkiye": "TR",
  "st kitts & nevis": "KN",
  "st kitts and nevis": "KN",
  "st. kitts and nevis": "KN",
  "saint kitts & nevis": "KN",
}

_WHITESPACE = js_re(r"\s+")
_VAT_NUMBER_SEPARATORS = js_re(r"[\s.\-]")


def _fold_name(value: str) -> str:
  """Lowercase, trimmed, single-spaced, without trailing periods."""
  return _WHITESPACE.sub(" ", js_trim(value).lower()).rstrip(".")


_NAME_TO_CODE: dict[str, str] = {
  **{_fold_name(name): c["code"] for c in COUNTRY_OPTIONS for name in (c["name"], c["nameEn"])},
  **{_fold_name(alias): code for alias, code in _NAME_ALIASES.items()},
}

_ALPHA2 = re.compile(r"[A-Z]{2}")

# The officially assigned ISO 3166-1 alpha-2 codes, plus XI (Northern Ireland: EU VAT area for goods) and XK (Kosovo, the
# customary user-assigned code) because goods are really shipped there.
#
# Customer and supplier country deliberately accept any well-formed code (normalize_country_code). An invoice's
# delivery_country cannot: it decides a 0 % treatment, and every code outside the EU table reads as "outside the EU", so a
# typo or an unassigned code would unlock export (#2906).
_ASSIGNED_COUNTRY_CODES: frozenset[str] = frozenset(
  """
  AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ
  CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO
  FR GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE
  JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO
  MP MQ MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW
  PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM
  TN TO TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW XI XK
  """.split()
)


def is_assigned_country_code(code: str | None) -> bool:
  """isAssignedCountryCode: an assigned ISO 3166-1 alpha-2 code (plus XI and XK), after normalize_country_code."""
  return isinstance(code, str) and code in _ASSIGNED_COUNTRY_CODES


def normalize_country_code(raw: str | None) -> str | None:
  """normalizeCountryCode: user, agent or legacy input as an ISO 3166-1 alpha-2 code.

  Accepts a code in any case ("de", "DE"), the Skatteverket/VIES spelling of Greece ("EL"), the customary "UK", and the
  Swedish and English names of every country in COUNTRY_OPTIONS plus the aliases above. None for anything else (empty
  input included): the caller decides whether that is "unknown, keep the raw text" (reports, backfill) or a 400 (API
  writes)."""
  trimmed = js_trim(raw) if raw is not None else ""
  if not trimmed:
    return None
  upper = trimmed.upper()
  if _ALPHA2.fullmatch(upper):
    return {"EL": "GR", "UK": "GB"}.get(upper, upper)
  return _NAME_TO_CODE.get(_fold_name(trimmed))


def _fold_printed_name(value: str) -> str:
  """_fold_name without accents, so "ESPANA" finds España."""
  return "".join(ch for ch in unicodedata.normalize("NFD", _fold_name(value)) if not unicodedata.category(ch).startswith("M"))


@cache
def _printed_name_to_code() -> dict[str, str]:
  """Every assigned code's name in English, in Swedish, in the country's own main language and in the other large European
  ones, long and short ("Saudi Arabia", "Saudiarabien", "Nederland", "España", "Belgique", "UK"), folded; the first name
  taken for a spelling keeps it. The TS built it from the runtime's CLDR region names (Intl.DisplayNames), which Python
  has not got: recorded from Node by docs/port/tools/parity/record_vat.py."""
  return json.loads((Path(__file__).parent / "printed_country_names.json").read_text(encoding="utf-8"))


def country_code_of_printed_name(name: str | None) -> str | None:
  """countryCodeOfPrintedName: the country a name printed on a document names, or None. Wider than
  normalize_country_code, which an API write refuses on: what that reads (a code, the pickers' names, the aliases), then
  any assigned country's name in English, Swedish or its own language. Only an assigned code is answered."""
  if not name or not js_trim(name):
    return None
  known = normalize_country_code(name)
  if known and is_assigned_country_code(known):
    return known
  return _printed_name_to_code().get(_fold_printed_name(name))


def get_country_name(code: str | None, locale: str = "sv") -> str:
  """getCountryName: the display name for a code in the locale; the code itself when the country is not in
  COUNTRY_OPTIONS, and the raw value when it is not a code at all (an unmapped legacy row)."""
  if not code:
    return ""
  normalized = normalize_country_code(code)
  option = _OPTION_BY_CODE.get(normalized) if normalized else None
  if option is None:
    return normalized if normalized is not None else code
  return option["nameEn"] if locale == "en" else option["name"]


# Country vs customer type

type CountryConsistencyIssue = Literal[
  "SWEDISH_BUSINESS_REQUIRES_SE",
  "EU_BUSINESS_COUNTRY_IS_SE",
  "EU_BUSINESS_REQUIRES_EU_COUNTRY",
  "NON_EU_BUSINESS_REQUIRES_NON_EU_COUNTRY",
  "VAT_PREFIX_COUNTRY_MISMATCH",
]

COUNTRY_CONSISTENCY_MESSAGES: dict[str, dict[str, str]] = {
  "SWEDISH_BUSINESS_REQUIRES_SE": {
    "sv": "Ett svenskt företag måste ha landet Sverige. Välj kundtypen EU-företag eller Företag utanför EU för en utländsk kund.",
    "en": "A Swedish business must have country SE. Choose EU business or Non-EU business for a foreign customer.",
  },
  "EU_BUSINESS_COUNTRY_IS_SE": {
    "sv": "Ett EU-företag kan inte ha landet Sverige. Välj kundens land, eller kundtypen Svenskt företag om kunden är svensk.",
    "en": "An EU business cannot have country SE. Pick the customer's country, or choose Swedish business if the customer is Swedish.",
  },
  "EU_BUSINESS_REQUIRES_EU_COUNTRY": {
    "sv": "Ett EU-företag måste ha ett land inom EU, eller ett VAT-nummer registrerat i ett annat EU-land. Välj annars kundtypen Företag utanför EU.",
    "en": "An EU business must have an EU country, or a VAT number registered in another EU country. Otherwise choose Non-EU business.",
  },
  "NON_EU_BUSINESS_REQUIRES_NON_EU_COUNTRY": {
    "sv": "Ett företag utanför EU kan inte ha ett EU-land. Välj kundtypen EU-företag, eller Svenskt företag för Sverige.",
    "en": "A non-EU business cannot have an EU country. Choose EU business, or Swedish business for Sweden.",
  },
  "VAT_PREFIX_COUNTRY_MISMATCH": {
    "sv": "VAT-numrets landsprefix stämmer inte med kundens land.",
    "en": "The VAT number's country prefix does not match the customer's country.",
  },
}

# VIES prefixes that name an EU VAT registration: the 27 members (EL for Greece) plus XI, Northern Ireland, which stays in
# the EU goods VAT area under the Protocol and appears with that prefix in VIES and SKV 5740.
_EU_TRADE_VAT_PREFIXES = frozenset({c["vatPrefix"] for c in EU_COUNTRIES} | {"XI"})

# Territories inside another member's VAT area: a customer there carries that member's prefix (Monaco is French for VAT,
# Article 7 of the VAT Directive) and is an EU customer for reverse charge and SKV 5740.
_VAT_TERRITORY_OF: dict[str, str] = {"MC": "FR"}


def vat_prefix_for_country(code: str) -> str:
  """vatPrefixForCountry: the VIES/Skatteverket prefix for an ISO code (Greece is EL, Monaco is FR)."""
  member = _VAT_TERRITORY_OF.get(code, code)
  return "EL" if member == "GR" else member


def is_eu_trade_vat_prefix(prefix: str | None) -> bool:
  """isEuTradeVatPrefix: the prefix names a VAT registration in an EU country other than Sweden."""
  return bool(prefix) and prefix != "SE" and prefix in _EU_TRADE_VAT_PREFIXES


def is_eu_vat_area_country(code: str) -> bool:
  """isEuVatAreaCountry: the country is in the EU VAT area, a member or a territory of one."""
  return is_eu_member_country(code) or code in _VAT_TERRITORY_OF


def is_eu_goods_destination(code: str) -> bool:
  """isEuGoodsDestination: goods delivered to this country stay inside the EU goods VAT area, the EU VAT area above plus
  Northern Ireland (XI), which stays in it for goods under the Protocol. Goods transported anywhere else leave the EU (an
  export). Sweden is included: callers that need "another member state" test SE first."""
  return is_eu_vat_area_country(code) or code == "XI"


def vat_number_country_prefix(vat_number: str | None) -> str | None:
  """vatNumberCountryPrefix: the two-letter prefix a VAT number starts with, when it starts with one. Whitespace, dots and
  dashes are ignored; "811234567" (no prefix) gives None."""
  if not vat_number:
    return None
  match = _ALPHA2.match(_VAT_NUMBER_SEPARATORS.sub("", vat_number).upper())
  return match.group(0) if match else None


def default_country_for_party(party_type: str, vat_number: str | None = None) -> str | None:
  """defaultCountryForParty: the country a NEW row gets when the caller did not supply one.

  Swedish business and individual: SE (the column default). EU business: the country the VAT number's prefix names, when
  it names an EU member other than Sweden; without a usable prefix there is nothing to derive from and the caller has to
  say. Non-EU business: always the caller's to say. None means "required, not supplied"."""
  if party_type == "eu_business":
    prefix = vat_number_country_prefix(vat_number)
    if not prefix:
      return None
    code = "GR" if prefix == "EL" else prefix
    return code if code != "SE" and is_eu_member_country(code) else None
  if party_type == "non_eu_business":
    return None
  return "SE"


def check_country_consistency(*, party_type: str, country: str | None, vat_number: str | None = None) -> CountryConsistencyIssue | None:
  """checkCountryConsistency: does the country agree with the party type (and the VAT number's prefix)?

  - swedish_business: country must be SE.
  - eu_business: country must not be SE. Inside the EU VAT area (a member, or Monaco) a VAT number that carries a prefix
    must carry that country's prefix. Outside it the customer counts as EU only through an EU VAT registration: a Swiss
    company registered in Germany, or Northern Ireland with its XI prefix.
  - non_eu_business: country must not be an EU member (SE included).
  - individual: no rule. A private person abroad is still a customer taxed with Swedish VAT (or OSS).

  A country that is missing or not recognisable as a code gives None: there is nothing to compare."""
  code = normalize_country_code(country)
  if not code:
    return None
  if party_type == "swedish_business":
    return None if code == "SE" else "SWEDISH_BUSINESS_REQUIRES_SE"
  if party_type == "eu_business":
    if code == "SE":
      return "EU_BUSINESS_COUNTRY_IS_SE"
    prefix = vat_number_country_prefix(vat_number)
    if is_eu_vat_area_country(code):
      return "VAT_PREFIX_COUNTRY_MISMATCH" if prefix and prefix != vat_prefix_for_country(code) else None
    return None if is_eu_trade_vat_prefix(prefix) else "EU_BUSINESS_REQUIRES_EU_COUNTRY"
  if party_type == "non_eu_business":
    return "NON_EU_BUSINESS_REQUIRES_NON_EU_COUNTRY" if is_eu_member_country(code) else None
  return None


def country_permits_reverse_charge(country: str | None) -> bool:
  """countryPermitsReverseCharge: does this country allow the reverse-charge (0%, ruta 39) treatment an EU-business
  customer with a validated VAT number gets?

  Only Sweden refuses it: a buyer established here owes Swedish VAT whatever foreign number it also holds (#2025). Any
  other country keeps it, because the VIES-validated number is the stronger evidence of an EU registration than the
  address. An unknown or unmapped country does not block either: refusing reverse charge on a genuine German customer
  whose row still says "Deutschland" would put Swedish VAT on a correct invoice, which is the worse error."""
  return normalize_country_code(country) != "SE"
