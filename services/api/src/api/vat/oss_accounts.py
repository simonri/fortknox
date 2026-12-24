"""OSS accounts that name their country, unionsordningen (src/lib/vat/oss-accounts.ts).

The OSS declaration is per country of consumption and VAT rate. A webshop order row carries both. A verifikat booked without an
order does not, so the account says it instead: a company that books OSS sales by hand, from invoices or from an imported ledger
keeps one sales account per country and rate, and usually one output VAT account per country (chart_of_accounts.oss_country,
oss_vat_rate).

  - A sales account is a class 3 account with VAT code OSS. It names one other EU country and that country's rate: the pair
    places its sales.
  - A VAT account is a 26xx account other than 2650. It names the country whose OSS output VAT it holds, or every EU country when
    one account is shared. It takes no rate: the VAT follows the sale it is booked with.

The rules here are the ones the write (oss_account_countries.py) and the OSS underlag (lib/webshop-orders/oss-underlag.ts) share.
"""

import re
from decimal import Decimal
from typing import Any, Literal, TypedDict

from api.common.js_json import js_to_number
from api.common.js_regex import js_re
from api.money import from_double, js_math_round, to_double
from api.vat.account_vat_box import is_vat_box_account
from api.vat.eu_countries import EU_COUNTRIES, is_other_eu_country

type OssAccountKind = Literal["sales", "vat"]

# On a VAT account: the account holds the OSS output VAT of every EU country.
OSS_ALL_EU_COUNTRIES = "EU"


def oss_account_kind(account_number: str, default_vat_treatment: str | None = None) -> OssAccountKind | None:
  """ossAccountKind: what an account can be in the OSS underlag, or None when it can name no country. VAT code OSS makes a sales
  account (only a class 3 account can carry that code); a VAT account is any that can feed a momsruta, which leaves out the
  momsredovisning account."""
  if default_vat_treatment == "oss":
    return "sales"
  return "vat" if is_vat_box_account(account_number) else None


def is_oss_account_country(kind: OssAccountKind, country: str) -> bool:
  """isOssAccountCountry: whether `country` is one an account of this kind may name."""
  if kind == "vat" and country == OSS_ALL_EU_COUNTRIES:
    return True
  return country == country.upper() and is_other_eu_country(country)


def is_oss_vat_rate(rate: Any) -> bool:
  """isOssVatRate: a VAT rate in percent with at most two decimals, above 0 and below 100. The slack is what binary floating point
  adds to a two-decimal number (25.55 x 100 is 2554.9999999999995), far below a third decimal: a writer rounds the rate to two
  decimals before it stores it."""
  if isinstance(rate, bool) or not isinstance(rate, int | float | Decimal):
    return False
  value = to_double(rate)
  # A NaN fails the comparison, and so do the infinities.
  return 0 < value < 100 and abs(value * 100 - js_math_round(value * 100)) < 1e-6


# Words that name each other EU country in an account name: Swedish, English and the usual by-names.
_COUNTRY_WORDS: tuple[tuple[str, str], ...] = (
  *((name, country["code"]) for country in EU_COUNTRIES if country["code"] != "SE" for name in (country["name"], country["nameEn"])),
  ("Holland", "NL"),
  ("Czechia", "CZ"),
)

# A country code set in brackets, "(DE)": a bare "DE" or "IT" is a word in too many names.
_BRACKETED_CODE = js_re(r"\(([A-Z]{2})\)")

# A rate stated in the name: "19 %", "25,5%", "7 procent" (no letter after "procent").
_NAMED_RATE = js_re(r"(?<![\d,.])(\d{1,2}(?:[.,]\d{1,2})?)\s*(%|procent)")


class OssAccountSuggestion(TypedDict):
  country: str | None  # ISO 3166-1 alpha-2, or None when the name states no single other EU country.
  vat_rate: Decimal | None  # Percent, or None when the name states no single rate.


def _is_word(match: re.Match[str], text: str) -> bool:
  """Whole words only (no letter, `\\p{L}`, on either side): "Irland" is not in "Nordirland"."""
  before, after = text[: match.start()][-1:], text[match.end() :][:1]
  return not before.isalpha() and not after.isalpha()


def suggest_oss_account(account_name: str) -> OssAccountSuggestion:
  """suggestOssAccount: the country and rate an account's NAME states, for a chart laid out as one account per country:
  "Försäljning enl. OSS (Spanien 21%)", "Utgående moms Tyskland". Each is None when the name states none or more than one. A
  suggestion only: the account names its country when a person or an agent sets it, never because of its name."""
  lower = account_name.lower()
  countries = {code for word, code in _COUNTRY_WORDS if any(_is_word(m, lower) for m in re.finditer(re.escape(word.lower()), lower))}
  countries |= {match[1] for match in _BRACKETED_CODE.finditer(account_name) if is_other_eu_country(match[1])}

  rates = {
    rate
    for match in _NAMED_RATE.finditer(lower)
    if (match[2] == "%" or not lower[match.end() :][:1].isalpha()) and is_oss_vat_rate(rate := js_to_number(match[1].replace(",", ".")))
  }
  return {
    "country": countries.pop() if len(countries) == 1 else None,
    "vat_rate": from_double(rates.pop()) if len(rates) == 1 else None,
  }
