"""EU member states reference data (port of src/lib/vat/eu-countries.ts).

Ported ahead by banking.delta.17 for the reverse-charge box of a categorized purchase (stubs/banking.csv).
"""

from typing import NamedTuple


class EUCountry(NamedTuple):
  """`code` is ISO 3166-1 alpha-2, `name` Swedish, `name_en` English, `vat_prefix` the VIES prefix (Greece is EL)."""

  code: str
  name: str
  name_en: str
  vat_prefix: str
  currency: str


# All 27 member states (as of 2025). Sweden is included: intra-community checks filter it out.
EU_COUNTRIES: tuple[EUCountry, ...] = (
  EUCountry("AT", "Österrike", "Austria", "AT", "EUR"),
  EUCountry("BE", "Belgien", "Belgium", "BE", "EUR"),
  EUCountry("BG", "Bulgarien", "Bulgaria", "BG", "BGN"),
  EUCountry("HR", "Kroatien", "Croatia", "HR", "EUR"),
  EUCountry("CY", "Cypern", "Cyprus", "CY", "EUR"),
  EUCountry("CZ", "Tjeckien", "Czech Republic", "CZ", "CZK"),
  EUCountry("DK", "Danmark", "Denmark", "DK", "DKK"),
  EUCountry("EE", "Estland", "Estonia", "EE", "EUR"),
  EUCountry("FI", "Finland", "Finland", "FI", "EUR"),
  EUCountry("FR", "Frankrike", "France", "FR", "EUR"),
  EUCountry("DE", "Tyskland", "Germany", "DE", "EUR"),
  EUCountry("GR", "Grekland", "Greece", "EL", "EUR"),
  EUCountry("HU", "Ungern", "Hungary", "HU", "HUF"),
  EUCountry("IE", "Irland", "Ireland", "IE", "EUR"),
  EUCountry("IT", "Italien", "Italy", "IT", "EUR"),
  EUCountry("LV", "Lettland", "Latvia", "LV", "EUR"),
  EUCountry("LT", "Litauen", "Lithuania", "LT", "EUR"),
  EUCountry("LU", "Luxemburg", "Luxembourg", "LU", "EUR"),
  EUCountry("MT", "Malta", "Malta", "MT", "EUR"),
  EUCountry("NL", "Nederländerna", "Netherlands", "NL", "EUR"),
  EUCountry("PL", "Polen", "Poland", "PL", "PLN"),
  EUCountry("PT", "Portugal", "Portugal", "PT", "EUR"),
  EUCountry("RO", "Rumänien", "Romania", "RO", "RON"),
  EUCountry("SK", "Slovakien", "Slovakia", "SK", "EUR"),
  EUCountry("SI", "Slovenien", "Slovenia", "SI", "EUR"),
  EUCountry("ES", "Spanien", "Spain", "ES", "EUR"),
  EUCountry("SE", "Sverige", "Sweden", "SE", "SEK"),
)

_EU_COUNTRY_CODES = frozenset(c.code for c in EU_COUNTRIES)


def is_eu_member_country(code: str) -> bool:
  """isEuMemberCountry: an EU member state's ISO code, case-insensitively. Sweden counts: a caller that needs another EU
  country tests SE first."""
  return code.upper() in _EU_COUNTRY_CODES


def is_other_eu_country(code: str) -> bool:
  """isOtherEuCountry: an EU member state other than Sweden, the countries a consumer sale can be taxed in through the
  one-stop shop (OSS)."""
  return code.upper() != "SE" and is_eu_member_country(code)
