"""Customer and supplier country, ISO 3166-1 alpha-2 (port of the parts of src/lib/vat/country-codes.ts that read a
country: the pickers' countries, normalizeCountryCode, isAssignedCountryCode, countryCodeOfPrintedName, getCountryName
and vatNumberCountryPrefix).

Ported ahead by banking.delta.17 for the seller's country (stubs/banking.csv); the country rules of a customer type
(checkCountryConsistency and its neighbours) and getCountryOptions wait for the vat chunk that owns the file.

printed_country_names.json is printedNameToCode's map (every assigned code's name in English, Swedish, the country's own
main language and the other large European ones, folded, the first taken kept), which the TS builds from the runtime's
CLDR data and Python has none of: written by Node 22 (ICU 78.3).
"""

import json
import unicodedata
from functools import cache
from pathlib import Path
from typing import Literal, NamedTuple

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.vat.eu_countries import EU_COUNTRIES


class CountryOption(NamedTuple):
  code: str
  name: str
  name_en: str


# Non-EU countries offered in the pickers; the API accepts any well-formed alpha-2 code.
NON_EU_COUNTRIES: tuple[CountryOption, ...] = (
  CountryOption("NO", "Norge", "Norway"),
  CountryOption("GB", "Storbritannien", "United Kingdom"),
  CountryOption("CH", "Schweiz", "Switzerland"),
  CountryOption("IS", "Island", "Iceland"),
  CountryOption("LI", "Liechtenstein", "Liechtenstein"),
  CountryOption("US", "USA", "United States"),
  CountryOption("CA", "Kanada", "Canada"),
  CountryOption("MX", "Mexiko", "Mexico"),
  CountryOption("BR", "Brasilien", "Brazil"),
  CountryOption("AU", "Australien", "Australia"),
  CountryOption("NZ", "Nya Zeeland", "New Zealand"),
  CountryOption("JP", "Japan", "Japan"),
  CountryOption("CN", "Kina", "China"),
  CountryOption("HK", "Hongkong", "Hong Kong"),
  CountryOption("KR", "Sydkorea", "South Korea"),
  CountryOption("IN", "Indien", "India"),
  CountryOption("SG", "Singapore", "Singapore"),
  CountryOption("TH", "Thailand", "Thailand"),
  CountryOption("AE", "Förenade Arabemiraten", "United Arab Emirates"),
  CountryOption("IL", "Israel", "Israel"),
  CountryOption("TR", "Turkiet", "Turkey"),
  CountryOption("UA", "Ukraina", "Ukraine"),
  CountryOption("RS", "Serbien", "Serbia"),
  CountryOption("ZA", "Sydafrika", "South Africa"),
  CountryOption("CO", "Colombia", "Colombia"),
  CountryOption("CW", "Curaçao", "Curaçao"),
  CountryOption("KN", "Saint Kitts och Nevis", "Saint Kitts and Nevis"),
)

COUNTRY_OPTIONS: tuple[CountryOption, ...] = (*(CountryOption(c.code, c.name, c.name_en) for c in EU_COUNTRIES), *NON_EU_COUNTRIES)

_OPTION_BY_CODE = {c.code: c for c in COUNTRY_OPTIONS}

# Spellings that are neither a code nor one of the two names above, by folded name.
_NAME_ALIASES = {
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

_SPACES = js_re(r"\s+")
_TRAILING_PERIODS = js_re(r"\.+$")


def _fold_name(value: str) -> str:
  """Lowercase, trimmed, single-spaced, without trailing periods."""
  return _TRAILING_PERIODS.sub("", _SPACES.sub(" ", js_trim(value).lower()))


_NAME_TO_CODE = {
  **{_fold_name(name): c.code for c in COUNTRY_OPTIONS for name in (c.name, c.name_en)},
  **{_fold_name(alias): code for alias, code in _NAME_ALIASES.items()},
}

# The assigned ISO 3166-1 alpha-2 codes, plus XI (Northern Ireland) and XK (Kosovo).
_ASSIGNED_COUNTRY_CODES = frozenset(
  (
    "AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ "
    + "CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR "
    + "GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP "
    + "KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT "
    + "MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW "
    + "SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ "
    + "UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW XI XK"
  ).split(" ")
)

_ALPHA2 = js_re(r"^[A-Z]{2}$")
_VAT_SEPARATORS = js_re(r"[\s.\-]")
_VAT_PREFIX = js_re(r"^([A-Z]{2})")


def is_assigned_country_code(code: str | None) -> bool:
  """isAssignedCountryCode: an assigned ISO 3166-1 alpha-2 code (plus XI and XK), after normalize_country_code."""
  return isinstance(code, str) and code in _ASSIGNED_COUNTRY_CODES


def normalize_country_code(raw: str | None) -> str | None:
  """normalizeCountryCode: user, agent or legacy input as an alpha-2 code: a code in any case, EL, UK, and the Swedish
  and English names of COUNTRY_OPTIONS plus the aliases. None for anything else."""
  if raw is None:
    return None
  trimmed = js_trim(raw)
  if not trimmed:
    return None
  upper = trimmed.upper()
  if _ALPHA2.search(upper):
    return {"EL": "GR", "UK": "GB"}.get(upper, upper)
  return _NAME_TO_CODE.get(_fold_name(trimmed))


def _fold_printed_name(value: str) -> str:
  """_fold_name without accents, so "ESPANA" finds España."""
  return "".join(ch for ch in unicodedata.normalize("NFD", _fold_name(value)) if not unicodedata.category(ch).startswith("M"))


@cache
def _printed_name_to_code() -> dict[str, str]:
  return json.loads((Path(__file__).parent / "printed_country_names.json").read_text(encoding="utf-8"))


def country_code_of_printed_name(name: str | None) -> str | None:
  """countryCodeOfPrintedName: the country a name printed on a document names, or None. Wider than
  normalize_country_code, which an API write refuses on. Only an assigned code is answered."""
  if not name or not js_trim(name):
    return None
  known = normalize_country_code(name)
  if known and is_assigned_country_code(known):
    return known
  return _printed_name_to_code().get(_fold_printed_name(name))


def get_country_name(code: str | None, locale: Literal["sv", "en"] | str = "sv") -> str:
  """getCountryName: the display name; the code itself outside COUNTRY_OPTIONS, the raw value when it is no code."""
  if not code:
    return ""
  normalized = normalize_country_code(code)
  option = _OPTION_BY_CODE.get(normalized) if normalized else None
  if option is None:
    return normalized if normalized is not None else code
  return option.name_en if locale == "en" else option.name


def vat_number_country_prefix(vat_number: str | None) -> str | None:
  """vatNumberCountryPrefix: the two-letter prefix a VAT number starts with, whitespace, dots and hyphens ignored."""
  if not vat_number:
    return None
  match = _VAT_PREFIX.search(_VAT_SEPARATORS.sub("", vat_number).upper())
  return match.group(1) if match else None
