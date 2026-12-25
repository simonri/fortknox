"""EU member states reference data (src/lib/vat/eu-countries.ts).

Used by core VAT logic and the export modules for filtering EU and non-EU customers, VIES VAT number validation
(country prefix), Intrastat partner countries and EC Sales List country grouping."""

from typing import TypedDict


class EUCountry(TypedDict):
  code: str  # ISO 3166-1 alpha-2
  name: str  # Swedish name
  nameEn: str  # English name
  vatPrefix: str  # VIES VAT number prefix
  currency: str  # Primary currency


# All 27 EU member states (as of 2025). Sweden (SE) is included but should be filtered out for intra-community checks.
EU_COUNTRIES: tuple[EUCountry, ...] = (
  {"code": "AT", "name": "Österrike", "nameEn": "Austria", "vatPrefix": "AT", "currency": "EUR"},
  {"code": "BE", "name": "Belgien", "nameEn": "Belgium", "vatPrefix": "BE", "currency": "EUR"},
  {"code": "BG", "name": "Bulgarien", "nameEn": "Bulgaria", "vatPrefix": "BG", "currency": "BGN"},
  {"code": "HR", "name": "Kroatien", "nameEn": "Croatia", "vatPrefix": "HR", "currency": "EUR"},
  {"code": "CY", "name": "Cypern", "nameEn": "Cyprus", "vatPrefix": "CY", "currency": "EUR"},
  {"code": "CZ", "name": "Tjeckien", "nameEn": "Czech Republic", "vatPrefix": "CZ", "currency": "CZK"},
  {"code": "DK", "name": "Danmark", "nameEn": "Denmark", "vatPrefix": "DK", "currency": "DKK"},
  {"code": "EE", "name": "Estland", "nameEn": "Estonia", "vatPrefix": "EE", "currency": "EUR"},
  {"code": "FI", "name": "Finland", "nameEn": "Finland", "vatPrefix": "FI", "currency": "EUR"},
  {"code": "FR", "name": "Frankrike", "nameEn": "France", "vatPrefix": "FR", "currency": "EUR"},
  {"code": "DE", "name": "Tyskland", "nameEn": "Germany", "vatPrefix": "DE", "currency": "EUR"},
  {"code": "GR", "name": "Grekland", "nameEn": "Greece", "vatPrefix": "EL", "currency": "EUR"},
  {"code": "HU", "name": "Ungern", "nameEn": "Hungary", "vatPrefix": "HU", "currency": "HUF"},
  {"code": "IE", "name": "Irland", "nameEn": "Ireland", "vatPrefix": "IE", "currency": "EUR"},
  {"code": "IT", "name": "Italien", "nameEn": "Italy", "vatPrefix": "IT", "currency": "EUR"},
  {"code": "LV", "name": "Lettland", "nameEn": "Latvia", "vatPrefix": "LV", "currency": "EUR"},
  {"code": "LT", "name": "Litauen", "nameEn": "Lithuania", "vatPrefix": "LT", "currency": "EUR"},
  {"code": "LU", "name": "Luxemburg", "nameEn": "Luxembourg", "vatPrefix": "LU", "currency": "EUR"},
  {"code": "MT", "name": "Malta", "nameEn": "Malta", "vatPrefix": "MT", "currency": "EUR"},
  {"code": "NL", "name": "Nederländerna", "nameEn": "Netherlands", "vatPrefix": "NL", "currency": "EUR"},
  {"code": "PL", "name": "Polen", "nameEn": "Poland", "vatPrefix": "PL", "currency": "PLN"},
  {"code": "PT", "name": "Portugal", "nameEn": "Portugal", "vatPrefix": "PT", "currency": "EUR"},
  {"code": "RO", "name": "Rumänien", "nameEn": "Romania", "vatPrefix": "RO", "currency": "RON"},
  {"code": "SK", "name": "Slovakien", "nameEn": "Slovakia", "vatPrefix": "SK", "currency": "EUR"},
  {"code": "SI", "name": "Slovenien", "nameEn": "Slovenia", "vatPrefix": "SI", "currency": "EUR"},
  {"code": "ES", "name": "Spanien", "nameEn": "Spain", "vatPrefix": "ES", "currency": "EUR"},
  {"code": "SE", "name": "Sverige", "nameEn": "Sweden", "vatPrefix": "SE", "currency": "SEK"},
)

_EU_COUNTRY_CODES = frozenset(c["code"] for c in EU_COUNTRIES)


def is_eu_member_country(code: str) -> bool:
  """isEuMemberCountry: an EU member state, case insensitive. Sweden counts as a member: callers that need "another EU
  country" test SE separately first."""
  return code.upper() in _EU_COUNTRY_CODES


def is_other_eu_country(code: str) -> bool:
  """isOtherEuCountry: a member state other than Sweden, the countries a sale to a consumer can be taxed in through the
  one-stop shop (OSS), where Sweden is the state the seller is identified in. Case insensitive."""
  country = code.upper()
  return country != "SE" and country in _EU_COUNTRY_CODES
