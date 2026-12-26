"""Provider DTOs mapped to our rows (port of src/extensions/general/arcim-migration/lib/entity-mapper.ts).

A DTO is a dict under its TS keys (src/lib/providers/dto.ts); a mapped row is a dict of our columns, amounts as Decimal."""

import math
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Final, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.invariants.account_number import account_class, is_account_number
from api.common.invariants.org_number import (
  is_legal_person_org_number,
  is_org_number_shaped,
  is_valid_org_number,
  org_number_key,
  strip_org_number_formatting,
  swedish_number_kind,
)
from api.common.js_json import js_number
from api.common.js_regex import js_re
from api.common.shared_types import CURRENCIES, ExchangeRate
from api.common.zod import js_trim
from api.currency import riksbanken
from api.customers.personal_number_shape import looks_like_swedish_personal_number
from api.customers.protect_personal_number import encrypt_customer_personal_number
from api.migration_providers.amounts import line_vat_from_percent, sum_line_vat
from api.migration_providers.settlement import NOTHING_SETTLED, resolve_invoice_settlement
from api.money import Number, from_double, round_ore, sum_ore, to_double
from api.transactions.payments.payment_details import clean_supplier_payment_details
from api.transactions.payments.supplier_payee import FREE_TEXT_BANK_ACCOUNT
from api.vat.country_codes import normalize_country_code
from api.vat.vat_rate_unit import normalize_vat_rate_to_fraction

CREDIT_NOTE_TYPE_CODE: Final = "381"
"""UNCL1001 document type of a kreditfaktura: the value `invoiceTypeCode` is read for."""

_ZERO: Final = Decimal(0)


def _dec(value: Number) -> Decimal:
  return from_double(to_double(value))


# ── Parties: country, number and type ─────────────────────────────────────────────────────────────────────────────

type BusinessType = Literal["swedish_business", "eu_business", "non_eu_business"]


def _utf16_length(value: str) -> int:
  return len(value.encode("utf-16-le", "surrogatepass")) // 2


def party_country(raw: str | None) -> str | None:
  """A party's country, read once for the stored column and the type: a code or a Swedish or English name as ISO 3166-1
  alpha-2. A value nothing maps is kept as written (foreign to the type, visible to the periodisk report)."""
  trimmed = js_trim(raw or "")
  if not trimmed:
    return None
  return normalize_country_code(trimmed) or ("SE" if trimmed.upper() == "SWE" else trimmed)


def _format_address(address: Mapping[str, Any] | None) -> dict[str, str | None]:
  address = address or {}
  return {
    "address_line1": " ".join(part for part in (address.get("streetName"), address.get("buildingNumber")) if part) or None,
    "address_line2": address.get("additionalStreetName") or None,
    "postal_code": address.get("postalZone") or None,
    "city": address.get("cityName") or None,
    "country": party_country(address.get("countryCode")),
  }


def _get_org_number(party: Mapping[str, Any]) -> str | None:
  """The SE:ORGNR identification first, then the legal entity's company id."""
  for identification in party.get("identifications") or []:
    if identification.get("schemeId") == "SE:ORGNR":
      return identification.get("id")
  return (party.get("legalEntity") or {}).get("companyId") or None


_EU_COUNTRIES: Final = frozenset("AT BE BG CY CZ DE DK EE EL ES FI FR GR HR HU IE IT LT LU LV MT NL PL PT RO SI SK".split())
_LEADING_SE: Final = js_re(r"^SE", "i")
_SWEDISH_VAT_DIGITS: Final = js_re(r"^\d{10}01$")
_NUMBER_SEPARATORS: Final = js_re(r"[-+\s]", "g")
_VAT_SCHEME: Final = js_re(r"(^|:)VAT$", "i")


def _is_swedish_vat_digits(org_number: str | None) -> bool:
  """A Swedish VAT number in the org number field, with its SE or without: the ten digits of a real number and 01.
  Foreign by shape alone, and a party typed non_eu_business is invoiced as an export."""
  digits = _LEADING_SE.sub("", strip_org_number_formatting(org_number or ""))
  if not _SWEDISH_VAT_DIGITS.search(digits):
    return False
  ten = digits[:10]
  return is_valid_org_number(ten) and swedish_number_kind(ten) != "none"


_FOREIGN_SUFFIXES: Final[tuple[tuple[str, Literal["eu", "non_eu"]], ...]] = (
  # German
  ("gmbh", "eu"),
  ("ag", "eu"),
  ("e.v.", "eu"),
  ("ohg", "eu"),
  ("kg", "eu"),
  ("ug", "eu"),
  # French
  ("sarl", "eu"),
  ("s.a.r.l.", "eu"),
  ("sas", "eu"),
  # Dutch/Belgian
  ("b.v.", "eu"),
  ("n.v.", "eu"),
  ("bv", "eu"),
  ("nv", "eu"),
  # Spanish/Italian
  ("s.l.", "eu"),
  ("s.r.l.", "eu"),
  # Finnish
  ("oy", "eu"),
  ("oyj", "eu"),
  # Danish/Norwegian
  ("a/s", "eu"),
  ("aps", "eu"),
  # Anglo (could be UK, US, etc.: treated as non-EU since the UK left)
  ("ltd", "non_eu"),
  ("limited", "non_eu"),
  ("llc", "non_eu"),
  ("inc", "non_eu"),
  ("corp", "non_eu"),
  ("plc", "non_eu"),
  # Irish (EU)
  ("dac", "eu"),
)


def _infer_region_from_name(name: str | None) -> Literal["eu", "non_eu"] | None:
  """The company form a name ends with, as a word of its own: "Acme GmbH", not "Gmbhsson"."""
  if not name:
    return None
  lower = js_trim(name.lower())
  for suffix, region in _FOREIGN_SUFFIXES:
    if lower.endswith((suffix, f"{suffix}.")):
      position = lower.rfind(suffix)
      if position == 0 or lower[position - 1] == " ":
        return region
  return None


def _infer_business_type(vat_number: str | None, country_code: str | None, org_number: str | None, name: str | None) -> BusinessType:
  """In descending strength: the VAT number's prefix, the country as the column stores it, the number's shape, the
  company form in the name. With no signal at all, Swedish: the most common in Swedish systems."""
  if vat_number:
    prefix = vat_number[:2].upper()
    return "swedish_business" if prefix == "SE" else "eu_business" if prefix in _EU_COUNTRIES else "non_eu_business"

  country = (party_country(country_code) or "").upper()
  if country:
    return "swedish_business" if country == "SE" else "eu_business" if country in _EU_COUNTRIES else "non_eu_business"

  if is_legal_person_org_number(org_number) or _is_swedish_vat_digits(org_number):
    return "swedish_business"
  region = _infer_region_from_name(name)
  # Any form org_number_key reads is Swedish, so a domestic personnummer like 19121212-1212 is not foreign.
  if org_number and _NUMBER_SEPARATORS.sub("", org_number) and not is_org_number_shaped(org_number):
    return "eu_business" if region == "eu" else "non_eu_business"
  return "eu_business" if region == "eu" else "non_eu_business" if region == "non_eu" else "swedish_business"


def _country_code(party: Mapping[str, Any]) -> str | None:
  return (party.get("postalAddress") or {}).get("countryCode")


def is_untyped_private_person(party: Mapping[str, Any], vat_number: str | None = None) -> bool:
  """Whether a customer the source did not type is a private person: its number is personnummer-shaped, which a legal
  person's never is, and nothing signals a business (a VAT number, a country other than Sweden). It is a privatperson
  or the owner of an enskild firma; with nothing to tell the two apart, a privatperson, whose personnummer is then
  stored encrypted."""
  number = _get_org_number(party)
  if not number or not looks_like_swedish_personal_number(number):
    return False
  if vat_number and js_trim(vat_number):
    return False
  if any(_VAT_SCHEME.search(i.get("schemeId") or "") and js_trim(i.get("id") or "") for i in party.get("identifications") or []):
    return False
  return normalize_country_code(_country_code(party)) in (None, "SE")


def infer_type_from_party(party: Mapping[str, Any], vat_number: str | None = None) -> BusinessType:
  """The customer or supplier type of a party taken from invoice data."""
  return _infer_business_type(vat_number, _country_code(party), _get_org_number(party), party.get("name"))


def invoice_stub_customer_type(party: Mapping[str, Any], vat_number: str | None = None) -> str:
  """The type of the customer stub the migration creates for an invoice's customer, which no register record typed."""
  return "individual" if is_untyped_private_person(party, vat_number) else infer_type_from_party(party, vat_number)


def fits_personal_number_column(value: str) -> bool:
  """Whether the encrypted form satisfies customers_personal_number_check (`^[0-9a-f]{76,255}$`): AES-256-GCM hex is 56
  characters plus two per plaintext character, so 10 to 99 of them. Every personnummer-like value, mistyped or not, fits."""
  return 10 <= _utf16_length(js_trim(value)) <= 99


def customer_identity_columns(customer_type: str, number: str | None) -> dict[str, str | None]:
  """A business keeps its number in org_number, a privatperson in personal_number, encrypted. A value that column cannot
  hold is omitted, never written to a plaintext field."""
  if customer_type != "individual":
    return {"org_number": number, "personal_number": None}
  storable = number if number and fits_personal_number_column(number) else None
  return {"org_number": None, "personal_number": encrypt_customer_personal_number(storable)}


# ── Customers and suppliers ───────────────────────────────────────────────────────────────────────────────────────


def _payment_terms_days(days: Any) -> int:
  """The stated terms when they are whole days 0-365 (what the forms accept), else 30. A stated 0 is betalning direkt."""
  if isinstance(days, bool) or not isinstance(days, int | float | Decimal):
    return 30
  value = to_double(days)
  return int(value) if value.is_integer() and 0 <= value <= 365 else 30


_CUSTOMER_NUMBER_MAX_LENGTH: Final = 32


def provider_customer_number(provider: str | None, dto: Mapping[str, Any]) -> str | None:
  """The kundnummer the user knows the customer by at the source (crm#1744), only from a provider whose record names it:
  Björn Lundén and WINT hand over an id not known to be that number. One the customer form could not save is left out,
  not cut."""
  raw = dto.get("_raw") or {}
  stated: Any = None
  if provider in ("fortnox", "visma"):
    stated = dto.get("customerNumber")
  elif provider == "briox":
    stated = raw.get("customer_number")
    stated = raw.get("customernumber") if stated is None else stated
  elif provider == "bokio":
    stated = raw.get("customerNumber")
  number = ""
  if isinstance(stated, str):
    number = js_trim(stated)
  elif isinstance(stated, int | float | Decimal) and not isinstance(stated, bool) and math.isfinite(stated):
    number = js_number(to_double(stated))
  return number if number and _utf16_length(number) <= _CUSTOMER_NUMBER_MAX_LENGTH else None


def proposed_expense_account(dto: Mapping[str, Any]) -> str | None:
  """The account the provider proposes for the supplier's invoices, when it is one the supplier form offers: class 4-7.
  Whether the company's chart holds it is the caller's read (map_supplier's `active_accounts`)."""
  account = js_trim(dto.get("defaultExpenseAccount") or "")
  return account if account_class(account) in (4, 5, 6, 7) else None


def map_customer(dto: Mapping[str, Any], user_id: str, company_id: str, provider: str | None = None) -> dict[str, Any]:
  """mapCustomer: a CustomerDto as a customers row. Without a `provider` it carries no customer number."""
  party = dto["party"]
  vat_number = dto.get("vatNumber")
  if dto.get("type") == "private" or (dto.get("type") is None and is_untyped_private_person(party, vat_number)):
    customer_type = "individual"
  else:
    customer_type = infer_type_from_party(party, vat_number)
  contact = party.get("contact") or {}
  return {
    "user_id": user_id,
    "company_id": company_id,
    "name": party.get("name"),
    "customer_type": customer_type,
    "customer_number": provider_customer_number(provider, dto),
    "contact_person": contact.get("name") or None,
    "email": contact.get("email") or None,
    "phone": contact.get("telephone") or None,
    "invoice_email_cc_addresses": dto.get("invoiceEmailCcAddresses"),
    "invoice_email_bcc_addresses": dto.get("invoiceEmailBccAddresses"),
    **_format_address(party.get("postalAddress")),
    **customer_identity_columns(customer_type, _get_org_number(party)),
    "vat_number": vat_number or None,
    "vat_number_validated": False,
    "default_payment_terms": _payment_terms_days(dto.get("defaultPaymentTermsDays")),
    "notes": dto.get("note") or None,
  }


def supplier_bank_account(dto: Mapping[str, Any]) -> dict[str, str | None]:
  """The clearing and account fields the supplier form shows and payments read. An account typed with its clearing
  number in front ("8327-9 123 456 789") is split the way the payee resolver splits a free-text account."""
  account = js_trim(dto.get("bankAccount") or "")
  if not account:
    return {"clearing_number": None, "account_number": None}
  clearing = js_trim(dto.get("clearingNumber") or "")
  if clearing:
    return {"clearing_number": clearing, "account_number": account}
  typed = FREE_TEXT_BANK_ACCOUNT.search(account)
  if typed:
    return {"clearing_number": typed[1], "account_number": js_trim(typed[2])}
  return {"clearing_number": None, "account_number": account}


def _supplier_currency(code: str | None) -> str:
  stated = js_trim(code or "").upper()
  return stated if stated in CURRENCIES else "SEK"


def map_supplier(dto: Mapping[str, Any], user_id: str, company_id: str, active_accounts: Collection[str] = ()) -> dict[str, Any]:
  """mapSupplier: a SupplierDto as a suppliers row. `active_accounts`: the accounts the company's chart holds active, as
  far as the caller read them; a proposed account outside them would be refused at booking, so it is left out."""
  party = dto["party"]
  contact = party.get("contact") or {}
  proposed = proposed_expense_account(dto)
  # Each validated on its own: a malformed IBAN is left out rather than stored or failing the row.
  foreign = clean_supplier_payment_details({"iban": dto.get("iban"), "bic": dto.get("bic")})
  org_number = _get_org_number(party)
  return {
    "user_id": user_id,
    "company_id": company_id,
    "name": party.get("name"),
    "supplier_type": infer_type_from_party(party, dto.get("vatNumber")),
    "email": contact.get("email") or None,
    "phone": contact.get("telephone") or None,
    **_format_address(party.get("postalAddress")),
    # suppliers.org_number holds the 10-digit key (#2391); a provider sends its own spelling.
    "org_number": (org_number_key(org_number) or org_number) if org_number else None,
    "vat_number": dto.get("vatNumber") or None,
    "bankgiro": dto.get("bankGiro") or None,
    "plusgiro": dto.get("plusGiro") or None,
    **supplier_bank_account(dto),
    "iban": foreign.get("iban"),
    "bic": foreign.get("bic"),
    "default_expense_account": proposed if proposed in active_accounts else None,
    "default_payment_terms": _payment_terms_days(dto.get("defaultPaymentTermsDays")),
    "default_currency": _supplier_currency(dto.get("currencyCode")),
    "notes": dto.get("note") or None,
  }


# ── VAT of an imported invoice ────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _InvoiceVat:
  subtotal: Decimal
  vat_amount: Decimal
  rate: int | None
  """Percent (25 / 12 / 6 / 0), or None when no evidence established it."""
  treatment: str
  unresolved: bool
  """True when neither a VAT total, line VAT, nor a net could be found."""


_SWEDISH_VAT_RATES: Final = (25, 12, 6, 0)


def _snap_to_swedish_rate(ratio: Decimal) -> int | None:
  """An observed ratio (25 or 0.25, with the provider's rounding) as a statutory rate, or None for one matching none: a
  foreign invoice may legitimately carry 19 %."""
  percent = ratio if ratio > 1 else ratio * 100
  return next((rate for rate in _SWEDISH_VAT_RATES if abs(percent - rate) < Decimal("0.5")), None)


def _treatment_for_rate(rate: Number, currency_code: str | None) -> str:
  """A 0 % rate is ambiguous in the source (momsfritt, omvänd skattskyldighet, export); currency is the only signal
  here, so a non-SEK invoice reads as export and a SEK one as exempt."""
  named = {25: "standard_25", 12: "reduced_12", 6: "reduced_6"}.get(rate)  # type: ignore[call-overload]
  return named or ("export" if currency_code and currency_code != "SEK" else "exempt")


def _value(amount: Mapping[str, Any] | None) -> Any:
  return None if amount is None else amount.get("value")


def _carries_no_money(line: Mapping[str, Any]) -> bool:
  return not line.get("quantity") and not _value(line.get("unitPrice")) and _value(line.get("lineExtensionAmount")) == 0


def _is_text_line(line: Mapping[str, Any]) -> bool:
  """A free-text row: the provider's own row kind where it states one, else a row with no quantity, amount or unit
  price (Fortnox ships text rows as ordinary rows of 0)."""
  return line["lineType"] == "text" if line.get("lineType") else _carries_no_money(line)


def _resolve_invoice_vat(dto: Mapping[str, Any]) -> _InvoiceVat:
  """Subtotal, VAT and rate from evidence only, in descending authority: the provider's VAT total, the per-line VAT, the
  gap between a stated net and the gross. With none of them the invoice keeps its gross and a None rate, so no reader
  mistakes silence for 25 %."""
  totals = dto["legalMonetaryTotal"]
  total = round_ore(totals["payableAmount"]["value"])
  stated_net = _value(totals.get("lineExtensionAmount"))
  net = round_ore(stated_net) if stated_net is not None else None
  lines: Sequence[Mapping[str, Any]] = dto["lines"]

  vat_amount: Decimal | None
  if dto.get("taxTotal") is not None:
    vat_amount = round_ore(dto["taxTotal"]["taxAmount"]["value"])
  else:
    vat_amount = sum_line_vat(lines)
    if vat_amount is None and net is not None:
      vat_amount = round_ore(total - net)
  if vat_amount is None:
    # The None rate is the signal the UI and the repair read; the treatment column keeps its default.
    return _InvoiceVat(subtotal=total, vat_amount=_ZERO, rate=None, treatment="standard_25", unresolved=True)

  subtotal = net if net is not None else round_ore(total - vat_amount)
  # A rate stated on a line beats one divided out of the totals, which for a mixed invoice is a blend matching no
  # statutory rate. A row that carries no money states no rate.
  stated_rates: list[Decimal] = []
  for line in lines:
    if line.get("taxPercent") is None or _is_text_line(line) or _carries_no_money(line):
      continue
    percent = _dec(line["taxPercent"])
    snapped = _snap_to_swedish_rate(percent)
    rate_of_line = percent if snapped is None else Decimal(snapped)
    if rate_of_line not in stated_rates:
      stated_rates.append(rate_of_line)

  # Mixed rates store a None rate beside a treatment, as a natively created mixed invoice does; the highest stated rate
  # decides the treatment.
  mixed = len(stated_rates) > 1
  rate: int | None = None
  if len(stated_rates) == 1:
    rate = _snap_to_swedish_rate(stated_rates[0])
  elif not mixed and subtotal > 0:
    rate = _snap_to_swedish_rate(vat_amount / subtotal)
  treatment_rate: Number | None = max(stated_rates) if mixed else rate
  return _InvoiceVat(
    subtotal=subtotal,
    vat_amount=vat_amount,
    rate=rate,
    treatment=_treatment_for_rate(treatment_rate, dto.get("currencyCode")) if treatment_rate is not None else "standard_25",
    unresolved=False,
  )


# ── Currency conversion ───────────────────────────────────────────────────────────────────────────────────────────
# A DTO carries no exchange rate and no SEK amount, so a foreign document's SEK value is established at the rate of its
# own date. It is räkenskapsinformation (BFL 7 kap): never today's rate, never a fabricated 1:1.

type FxRateIndex = Mapping[str, ExchangeRate]
"""Pre-resolved rates, keyed by fx_rate_key."""


@dataclass(frozen=True, slots=True)
class FxUnresolved:
  currency: str
  date: str
  """The document's own date, the date a rate was needed for."""
  reason: Literal["unsupported_currency", "rate_unavailable"]


@dataclass(frozen=True, slots=True)
class _Fx:
  rate: Decimal | None = None
  rate_date: str | None = None
  sek_factor: Decimal | None = None
  """1 for a SEK document, the rate for a converted one, None when no conversion could be established."""
  unresolved: FxUnresolved | None = None


def fx_rate_key(currency_code: str, iso_date: str) -> str:
  return f"{currency_code.upper()}|{iso_date}"


def _iso_day(value: str | None) -> str | None:
  return value[:10] if value and re.match(r"\d{4}-\d{2}-\d{2}", value, re.ASCII) else None


def _instant_day(iso_day: str) -> date | None:
  """The UTC day of `new Date("YYYY-MM-DD")`: 2024-02-30 rolls over to 1 March, a month or day no calendar has is none."""
  year, month, day = (int(part) for part in iso_day.split("-"))
  if not 1 <= day <= 31:
    return None
  try:
    return date(year, month, 1) + timedelta(days=day - 1)
  except ValueError:
    return None


async def build_fx_rate_index(session: AsyncSession, documents: Iterable[Mapping[str, Any]]) -> dict[str, ExchangeRate]:
  """The rate valid on each document's own date, one fetch per unique (currency, date) pair, through the shared
  exchange_rates cache. The TS fired four at a time; one session runs them one after another. A pair that cannot be
  fetched stays out of the index, so its documents are reported as unresolved: never a made-up rate."""
  pairs: dict[str, tuple[str, date | None]] = {}
  for document in documents:
    currency = (document.get("currencyCode") or "").upper()
    if currency == "SEK" or currency not in CURRENCIES:
      continue
    day = _iso_day(document.get("issueDate"))
    if day:
      pairs.setdefault(fx_rate_key(currency, day), (currency, _instant_day(day)))

  index: dict[str, ExchangeRate] = {}
  for key, (currency, instant) in pairs.items():
    if instant is None:
      continue
    try:
      async with session.begin_nested():
        rate = await riksbanken.fetch_exchange_rate(currency, instant, session)
    except Exception:
      continue
    if rate and rate["rate"] > 0:
      index[key] = rate
  return index


def _resolve_fx(currency_code: str | None, issue_date: str | None, rates: FxRateIndex | None) -> _Fx:
  """Without an index a foreign document is reported as rate_unavailable, never converted 1:1."""
  code = (currency_code or "SEK").upper()
  if code == "SEK":
    return _Fx(sek_factor=Decimal(1))
  day = _iso_day(issue_date)
  if code not in CURRENCIES:
    return _Fx(unresolved=FxUnresolved(code, day or "", "unsupported_currency"))
  if not day:
    return _Fx(unresolved=FxUnresolved(code, issue_date or "", "rate_unavailable"))
  hit = (rates or {}).get(fx_rate_key(code, day))
  if hit is None or not hit["rate"] > 0:
    return _Fx(unresolved=FxUnresolved(code, day, "rate_unavailable"))
  return _Fx(rate=hit["rate"], rate_date=hit["date"], sek_factor=hit["rate"])


def _to_sek(amount: Decimal, sek_factor: Decimal | None) -> Decimal | None:
  return None if sek_factor is None else round_ore(to_double(amount) * to_double(sek_factor))


# ── Invoices ──────────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class MappedInvoice:
  invoice: dict[str, Any]
  items: list[dict[str, Any]]
  fx_unresolved: FxUnresolved | None
  """Set only for a foreign document whose SEK value could not be established: imported with a null rate, so every
  booking path refuses it, and reported."""
  vat_unresolved: bool
  """The payload established no VAT at all."""
  credit_note_unlinked: bool
  """An imported kreditfaktura: the row as mapped carries no pointer at the invoice it credits."""
  credited_invoice_ref: dict[str, Any] | None
  """The credited invoice as the provider named it, for the importer's pairing pass."""
  rows_mismatch: bool = False
  """map_supplier_invoice: the provider's rows contradict the invoice the same payload states, so `items` is empty."""
  rows_unaccounted: bool = False
  """map_supplier_invoice: a row carried no account, so `items` is empty; no account is guessed."""


def _negate(value: Decimal) -> Decimal:
  return _ZERO if value == 0 else -value


def _with_absolute_amounts(dto: Mapping[str, Any]) -> dict[str, Any]:
  """A kreditfaktura stated in magnitudes: what it would read as if it were the invoice it reverses. Fortnox and Visma
  report one with negative amounts, Bokio with magnitudes beside type 381; both land on one convention.

  The rows flip together, by the one factor that makes their net non-negative, and keep their sign relative to each
  other: a credit note can credit goods and charge a return fee. The unit price stays a magnitude, the quantity carries
  the row's sign. The header flips as one unit too, by the sign of its total: its VAT need not share it. A zero total
  states no direction, so its figures keep their absolute values."""

  def with_value(amount: Mapping[str, Any], value: Decimal) -> dict[str, Any]:
    return {**amount, "value": value}

  def absolute(amount: Mapping[str, Any]) -> dict[str, Any]:
    return with_value(amount, abs(_dec(amount["value"])))

  def flipped(amount: Mapping[str, Any], factor: int) -> dict[str, Any]:
    value = _dec(amount["value"])
    return with_value(amount, _ZERO if value == 0 else value * factor)

  totals = dto["legalMonetaryTotal"]
  row_net = sum_ore(line["lineExtensionAmount"]["value"] for line in dto["lines"])
  payable = _dec(totals["payableAmount"]["value"])
  factor = -1 if (row_net < 0 if row_net != 0 else payable < 0) else 1
  header_total = round_ore(payable)

  def header_oriented(amount: Mapping[str, Any]) -> dict[str, Any]:
    return absolute(amount) if header_total == 0 else flipped(amount, -1 if header_total < 0 else 1)

  lines = []
  for line in dto["lines"]:
    extension = flipped(line["lineExtensionAmount"], factor)
    quantity = line.get("quantity")
    lines.append(
      {
        **line,
        "quantity": abs(_dec(quantity)) * (-1 if extension["value"] < 0 else 1) if quantity is not None else None,
        "unitPrice": absolute(line["unitPrice"]) if line.get("unitPrice") else None,
        "lineExtensionAmount": extension,
        "taxAmount": flipped(line["taxAmount"], factor) if line.get("taxAmount") else None,
      }
    )
  tax_total = dto.get("taxTotal")
  net = totals.get("lineExtensionAmount")
  return {
    **dto,
    "lines": lines,
    "taxTotal": {**tax_total, "taxAmount": header_oriented(tax_total["taxAmount"])} if tax_total else None,
    "legalMonetaryTotal": {
      **totals,
      "lineExtensionAmount": header_oriented(net) if net else None,
      "payableAmount": absolute(totals["payableAmount"]),
    },
  }


_SALES_STATUS: Final = {
  "draft": "draft",
  "sent": "sent",
  "booked": "sent",
  "paid": "paid",
  "overdue": "overdue",
  "cancelled": "cancelled",
  "credited": "credited",
}


def map_sales_invoice(dto: Mapping[str, Any], user_id: str, company_id: str, customer_id: str, fx_rates: FxRateIndex | None = None) -> MappedInvoice:
  """mapSalesInvoice: a SalesInvoiceDto as an invoices row and its invoice_items."""
  is_credit_note = dto.get("invoiceTypeCode") == CREDIT_NOTE_TYPE_CODE
  amounts = _with_absolute_amounts(dto) if is_credit_note else dto

  def sign(value: Decimal) -> Decimal:
    return _negate(value) if is_credit_note else value

  total = sign(round_ore(amounts["legalMonetaryTotal"]["payableAmount"]["value"]))
  vat = _resolve_invoice_vat(amounts)
  subtotal, vat_amount = sign(vat.subtotal), sign(vat.vat_amount)

  # A kreditfaktura is never an open or paid receivable, so it gets a terminal status whatever the provider's lifecycle
  # says. A draft the source never issued and one it voided reduced nothing: those two are kept.
  source_status = dto["status"]
  if is_credit_note:
    lifecycle_status = source_status if source_status in ("draft", "cancelled") else "credited"
  else:
    lifecycle_status = _SALES_STATUS.get(source_status, "sent")
  settlement = NOTHING_SETTLED if is_credit_note else resolve_invoice_settlement(dto["paymentStatus"], source_status, total)
  fx = _resolve_fx(dto.get("currencyCode"), dto.get("issueDate"), fx_rates)

  invoice: dict[str, Any] = {
    "user_id": user_id,
    "company_id": company_id,
    "customer_id": customer_id,
    # '' would collide on the partial unique index over (company_id, invoice_number).
    "invoice_number": dto.get("invoiceNumber") or None,
    "invoice_date": dto["issueDate"],
    "due_date": dto.get("dueDate") or dto["issueDate"],
    "status": settlement.status or lifecycle_status,
    "currency": dto.get("currencyCode") or "SEK",
    "exchange_rate": fx.rate,
    "exchange_rate_date": fx.rate_date,
    "subtotal": subtotal,
    "subtotal_sek": _to_sek(subtotal, fx.sek_factor),
    "vat_amount": vat_amount,
    "vat_amount_sek": _to_sek(vat_amount, fx.sek_factor),
    "total": total,
    "total_sek": _to_sek(total, fx.sek_factor),
    "vat_treatment": vat.treatment,
    "vat_rate": vat.rate,
    "your_reference": None,
    "our_reference": None,
    "notes": _credit_note_note(dto.get("note"), dto.get("creditedInvoiceRef")) if is_credit_note else (dto.get("note") or None),
    # A kreditfaktura is an invoice row with reversed amounts, not a document type of its own.
    "document_type": "invoice",
    "paid_at": settlement.paid_at,
    "paid_amount": settlement.paid_amount,
    "remaining_amount": settlement.remaining_amount,
  }
  return MappedInvoice(
    invoice=invoice,
    items=[_map_sales_invoice_line(line, index, vat.rate, is_credit_note) for index, line in enumerate(amounts["lines"])],
    fx_unresolved=fx.unresolved,
    vat_unresolved=vat.unresolved,
    credit_note_unlinked=is_credit_note,
    credited_invoice_ref=dto.get("creditedInvoiceRef") if is_credit_note else None,
  )


def _credit_note_note(provider_note: str | None, ref: Mapping[str, Any] | None) -> str:
  """The durable note of a migrated kreditfaktura: ML 17 kap 22-23 § and BFL 5 kap 6-7 § require a legible reference to
  the original, so the credited number is written on the record, or its absence disclosed, below the provider's note."""
  credited_number = js_trim((ref or {}).get("invoiceNumber") or "")
  if credited_number:
    disclosure = f"Kreditfaktura importerad vid systembyte. Krediterar faktura {credited_number} i källsystemet."
  else:
    disclosure = "Kreditfaktura importerad vid systembyte. Referens till ursprungsfakturan saknas: källsystemet skickade ingen sådan referens vid migreringen."
  existing = js_trim(provider_note or "")
  return f"{existing}\n\n{disclosure}" if existing else disclosure


def _map_sales_invoice_line(line: Mapping[str, Any], index: int, invoice_rate: int | None, is_credit_note: bool) -> dict[str, Any]:
  """One invoice_items row; vat_rate is a percent here, unlike supplier_invoice_items'. `invoice_rate` is used only when
  the line states none. A kreditfaktura reverses quantity, line total and VAT and keeps the unit price and rate positive."""
  description = line.get("description") or line.get("itemName") or ""
  if _is_text_line(line):
    return {
      "sort_order": index + 1,
      "description": description,
      "quantity": _ZERO,
      "unit": line.get("unitCode") or "st",
      "unit_price": _ZERO,
      "line_total": _ZERO,
      "vat_rate": 0,
      "vat_amount": _ZERO,
      "line_type": "text",
    }

  def sign(value: Decimal) -> Decimal:
    return _negate(value) if is_credit_note else value

  extension = line["lineExtensionAmount"]["value"]
  line_total = round_ore(extension)
  rate = _snap_to_swedish_rate(_dec(line["taxPercent"])) if line.get("taxPercent") is not None else invoice_rate
  stated_vat = _value(line.get("taxAmount"))
  vat_amount = stated_vat if stated_vat is not None else line_vat_from_percent(line_total, rate)
  unit_price = _value(line.get("unitPrice"))
  unit = line.get("unitCode")
  return {
    "sort_order": index + 1,
    "description": description,
    "quantity": sign(_dec(line.get("quantity") or 1)),
    # An empty unit is a stated "no unit"; the default only when the source said nothing.
    "unit": unit if unit is not None else "st",
    "unit_price": round_ore(unit_price if unit_price is not None else extension),
    "line_total": sign(line_total),
    "vat_rate": rate if rate is not None else 0,
    "vat_amount": sign(round_ore(vat_amount if vat_amount is not None else 0)),
    "line_type": "product",
  }


def _supplier_invoice_rows(dto: Mapping[str, Any]) -> Mapping[str, Any]:
  """A supplier invoice's own rows: its kontering without the voucher legs the booking engine writes itself.

  Visma and Fortnox send the registration voucher's rows, cost and VAT against the payable, while every reader of
  supplier_invoice_items books each item as a cost line and writes the payable leg itself. So the payable leg (244x)
  always goes, and the VAT leg (26xx) goes when the provider also states a non-zero VAT elsewhere. When the rows are the
  only record of the VAT they stay, reverse-charge pairs included. Rows without an account are never touched."""

  def account(line: Mapping[str, Any]) -> str:
    return line.get("accountNumber") or ""

  without_payable = [line for line in dto["lines"] if not account(line).startswith("244")]
  stated = _resolve_invoice_vat({**dto, "lines": without_payable})
  vat_stated_elsewhere = not stated.unresolved and stated.vat_amount != 0
  lines = [line for line in without_payable if not account(line).startswith("26")] if vat_stated_elsewhere else without_payable
  return dto if len(lines) == len(dto["lines"]) else {**dto, "lines": lines}


ROWS_TOLERANCE_KR: Final = 1
"""How far rows may disagree with their header, net and VAT each, before none of them are stored: öresavrundning and
per-row VAT rounding stay inside it, a row set off by a leg of the voucher does not."""


def rows_total(items: Sequence[Mapping[str, Any]], column: str) -> Decimal:
  return sum((item[column] for item in items), _ZERO)


def rows_contradict_header(items: Sequence[Mapping[str, Any]], subtotal: Decimal, vat_amount: Decimal) -> bool:
  return abs(rows_total(items, "line_total") - subtotal) > ROWS_TOLERANCE_KR or abs(rows_total(items, "vat_amount") - vat_amount) > ROWS_TOLERANCE_KR


_SUPPLIER_STATUS: Final = {
  "draft": "registered",
  "sent": "registered",
  "booked": "registered",
  "paid": "paid",
  "overdue": "overdue",
  "cancelled": "credited",
  "credited": "credited",
}


def map_supplier_invoice(dto: Mapping[str, Any], user_id: str, company_id: str, supplier_id: str, fx_rates: FxRateIndex | None = None) -> MappedInvoice:
  """mapSupplierInvoice: a SupplierInvoiceDto as a supplier_invoices row and its supplier_invoice_items. A supplier
  kreditfaktura is stored in magnitudes beside is_credit_note, as Kreditera writes one: the flag carries the sign."""
  is_credit_note = dto.get("invoiceTypeCode") == CREDIT_NOTE_TYPE_CODE
  rows = _supplier_invoice_rows(dto)
  amounts = _with_absolute_amounts(rows) if is_credit_note else rows

  total = round_ore(amounts["legalMonetaryTotal"]["payableAmount"]["value"])
  vat = _resolve_invoice_vat(amounts)
  source_status = dto["status"]
  settlement = NOTHING_SETTLED if is_credit_note else resolve_invoice_settlement(dto["paymentStatus"], source_status, total)
  # The payment state wins over the lifecycle, and the terminal lifecycles imply none.
  status = "credited" if is_credit_note else settlement.status or _SUPPLIER_STATUS.get(source_status, "registered")
  fx = _resolve_fx(dto.get("currencyCode"), dto.get("issueDate"), fx_rates)
  number = dto.get("invoiceNumber")

  invoice: dict[str, Any] = {
    "user_id": user_id,
    "company_id": company_id,
    "supplier_id": supplier_id,
    # A blank number becomes NULL; a real one is kept exactly as sent, adoption matches on the stored value.
    "supplier_invoice_number": number if number and js_trim(number) else None,
    "invoice_date": dto["issueDate"],
    "due_date": dto.get("dueDate") or dto["issueDate"],
    "received_date": dto["issueDate"],
    "delivery_date": dto.get("deliveryDate") or None,
    "status": status,
    "currency": dto.get("currencyCode") or "SEK",
    "exchange_rate": fx.rate,
    "exchange_rate_date": fx.rate_date,
    "subtotal": vat.subtotal,
    "subtotal_sek": _to_sek(vat.subtotal, fx.sek_factor),
    "vat_amount": vat.vat_amount,
    "vat_amount_sek": _to_sek(vat.vat_amount, fx.sek_factor),
    "total": total,
    "total_sek": _to_sek(total, fx.sek_factor),
    "vat_treatment": vat.treatment,
    "reverse_charge": vat.treatment == "reverse_charge",
    "payment_reference": dto.get("ocrNumber") or None,
    "paid_at": settlement.paid_at,
    "paid_amount": settlement.paid_amount,
    "remaining_amount": settlement.remaining_amount,
    "is_credit_note": is_credit_note,
    "notes": _credit_note_note(dto.get("note"), dto.get("creditedInvoiceRef")) if is_credit_note else (dto.get("note") or None),
  }

  evidence = dto.get("supplierEvidence")
  withheld = bool(evidence and not evidence.get("itemsComplete"))
  mapped = [] if withheld else [_map_supplier_invoice_line(line, index, vat.rate) for index, line in enumerate(amounts["lines"])]
  # Rows that contradict their own invoice are worse than no rows: every booking path debits them as they stand. A row
  # set the filter above emptied describes its invoice no better.
  filtered_away = not withheld and len(dto["lines"]) > 0 and not amounts["lines"] and total != 0
  mismatch = filtered_away or (bool(mapped) and rows_contradict_header(mapped, vat.subtotal, vat.vat_amount))
  unaccounted = not mismatch and any(not is_account_number(item["account_number"]) for item in mapped)
  return MappedInvoice(
    invoice=invoice,
    items=[] if mismatch or unaccounted else mapped,
    fx_unresolved=fx.unresolved,
    vat_unresolved=vat.unresolved,
    credit_note_unlinked=is_credit_note,
    credited_invoice_ref=dto.get("creditedInvoiceRef") if is_credit_note else None,
    rows_mismatch=mismatch,
    rows_unaccounted=unaccounted,
  )


def _map_supplier_invoice_line(line: Mapping[str, Any], index: int, invoice_rate: int | None) -> dict[str, Any]:
  """One supplier_invoice_items row; vat_rate is a fraction (0.25). A foreign rate (19 % DE) is kept as stated."""
  extension = line["lineExtensionAmount"]["value"]
  line_total = round_ore(extension)
  percent: Number = line["taxPercent"] if line.get("taxPercent") is not None else invoice_rate if invoice_rate is not None else 0
  stated_vat = _value(line.get("taxAmount"))
  vat_amount = stated_vat if stated_vat is not None else line_vat_from_percent(line_total, percent)
  unit_price = _value(line.get("unitPrice"))
  return {
    "sort_order": index + 1,
    "description": line.get("description") or line.get("itemName") or "",
    "quantity": _dec(line.get("quantity") or 1),
    "unit": line.get("unitCode") or "st",
    "unit_price": round_ore(unit_price if unit_price is not None else extension),
    "line_total": line_total,
    "account_number": line.get("accountNumber") or None,
    "vat_rate": from_double(normalize_vat_rate_to_fraction(percent)),
    "vat_amount": round_ore(vat_amount if vat_amount is not None else 0),
  }


# ── Company card ──────────────────────────────────────────────────────────────────────────────────────────────────


def map_company_info(dto: dict[str, Any]) -> dict[str, Any]:
  """mapCompanyInfo: a CompanyInformationDto (under its TS keys) as company settings values."""
  address = dto.get("address") or {}
  contact = dto.get("contact") or {}
  # "MM-DD"; parseInt reads the leading digits.
  month = re.match(r"\s*\+?(\d+)", (dto.get("fiscalYearStart") or "").split("-")[0], re.ASCII)
  start_month = int(month[1]) if month and 1 <= int(month[1]) <= 12 else 1
  return {
    "company_name": dto.get("companyName") or None,
    "org_number": dto.get("organizationNumber") or None,
    "vat_number": dto.get("vatNumber") or None,
    "fiscal_year_start_month": start_month,
    "address_line1": " ".join(part for part in (address.get("streetName"), address.get("buildingNumber")) if part) or None,
    "postal_code": address.get("postalZone") or None,
    "city": address.get("cityName") or None,
    "phone": contact.get("telephone") or None,
    "email": contact.get("email") or None,
  }
