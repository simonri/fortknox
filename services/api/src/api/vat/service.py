"""VAT services. Stubs for the parts other modules need before vat is ported (PLAN 4.10).

The constants are stubs too: their values are copied verbatim from the TS so that request schemas built on them
(lib/api/schemas.ts) import; the vat executor replaces them with the real port and closes the stub rows.
"""

import re
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any, Literal, get_args
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.vat.country_codes import get_country_name as get_country_name
from api.vat.country_codes import is_assigned_country_code as is_assigned_country_code
from api.vat.country_codes import normalize_country_code as normalize_country_code
from api.vat.country_codes import vat_number_country_prefix as vat_number_country_prefix

# src/lib/vat/account-vat-treatment.ts:ACCOUNT_VAT_TREATMENTS (stub: value copied verbatim). The alias is the one
# spelling; the tuple and the request schemas are derived from it.
type AccountVatTreatment = Literal[
  "standard_25",
  "reduced_12",
  "reduced_6",
  "exempt",
  "reverse_charge_domestic",
  "reverse_charge_eu_goods",
  "reverse_charge_eu_services",
  "reverse_charge_non_eu_services",
  "export_goods",
  "export_services",
  "vmb",
  "rental_voluntary",
  "oss",
  "triangulation_eu_goods",
  "own_use",
  "import_goods",
]
ACCOUNT_VAT_TREATMENTS: tuple[AccountVatTreatment, ...] = get_args(AccountVatTreatment.__value__)

# src/lib/vat/account-vat-box.ts:ACCOUNT_VAT_BOXES (stub: value copied verbatim)
type AccountVatBox = Literal["10", "11", "12", "30", "31", "32", "60", "61", "62", "48"]
ACCOUNT_VAT_BOXES: tuple[AccountVatBox, ...] = get_args(AccountVatBox.__value__)

type CountryConsistencyIssue = Literal[
  "SWEDISH_BUSINESS_REQUIRES_SE",
  "EU_BUSINESS_COUNTRY_IS_SE",
  "EU_BUSINESS_REQUIRES_EU_COUNTRY",
  "NON_EU_BUSINESS_REQUIRES_NON_EU_COUNTRY",
  "VAT_PREFIX_COUNTRY_MISMATCH",
]

# src/lib/vat/country-codes.ts:COUNTRY_CONSISTENCY_MESSAGES (stub: value copied verbatim)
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


def normalize_vat_number(raw: str) -> str:
  raise PortStub("src/lib/vat/vat-number.ts:normalizeVatNumber")


def is_valid_swedish_vat_number(value: str) -> bool:
  """Structural validity: the literal "SE" followed by exactly 12 digits."""
  raise PortStub("src/lib/vat/vat-number.ts:isValidSwedishVatNumber")


def derive_swedish_vat_number(org_number: str | None) -> str | None:
  """ "SE" + the canonical 10-digit identity (normalize_org_number) + "01"; None without a usable identity."""
  raise PortStub("src/lib/vat/vat-number.ts:deriveSwedishVatNumber")


def vat_registered_without_org_number(vat_registered: bool | None, org_number: str | None) -> bool:
  """src/lib/vat/vat-number.ts vatRegisteredWithoutOrgNumber: a VAT-registered company without an org number, which
  every creation door refuses (the momsregistreringsnummer is derived from it). Ported ahead of vat.api.01 by
  tenancy.delta.07 (stubs/tenancy.csv)."""
  from api.common.zod import js_trim

  return vat_registered is True and not (js_trim(org_number) if isinstance(org_number, str) else org_number)


def default_vat_rate_for_treatment(vat_treatment: str | None) -> float:
  raise PortStub("src/lib/vat/supplier-invoice-line-checks.ts:defaultVatRateForTreatment")


def normalize_vat_rate_to_fraction(rate: Any) -> float:
  """src/lib/vat/vat-rate-unit.ts normalizeVatRateToFraction: a VAT rate as a fraction (25 -> 0.25, 0.25 stays), 0 for
  anything not finite, negative or above 100 %. Stub (PLAN 4.10), needed by purchasing.api.01 (credit.ts)."""
  raise PortStub("src/lib/vat/vat-rate-unit.ts:normalizeVatRateToFraction")


def treatment_deducts_input_vat(vat_treatment: str | None) -> bool:
  raise PortStub("src/lib/vat/supplier-invoice-line-checks.ts:treatmentDeductsInputVat")


def default_country_for_party(party_type: str, vat_number: str | None = None) -> str | None:
  raise PortStub("src/lib/vat/country-codes.ts:defaultCountryForParty")


def check_country_consistency(*, party_type: str, country: str | None, vat_number: str | None = None) -> CountryConsistencyIssue | None:
  raise PortStub("src/lib/vat/country-codes.ts:checkCountryConsistency")


async def list_vat_filings(session: AsyncSession, company_id: UUID | str) -> list[dict[str, Any]]:
  """src/lib/vat/filing-record-store.ts listVatFilings: the company's filed momsdeklarationer as VatFilingRecord dicts
  (deadline_id, period_type, year, period, tax_period, period_start, period_end, filed_on, source, reference), from
  its completed, undismissed VAT deadlines, most recently completed first."""
  raise PortStub("src/lib/vat/filing-record-store.ts:listVatFilings")


async def get_vat_ruta_source_lines(
  session: AsyncSession,
  company_id: UUID,
  start: date,
  end: date,
  accounts: list[str],
  ruta_accounts: list[str],
  net_accounts: list[str],
  cursor_date: date | None = None,
  cursor_voucher_number: int | None = None,
  cursor_entry_id: UUID | None = None,
  cursor_line_id: UUID | None = None,
  limit: int = 501,
) -> list[dict[str, Any]]:
  """The `get_vat_ruta_source_lines(...)` RPC (db_objects: vat, python_service): the momsdeklaration ruta drill-down,
  keyset-paged by (entry_date, voucher_number, journal_entry_id, line_id), each row with line_id, journal_entry_id,
  voucher_number, voucher_series, entry_date, description, debit_amount and credit_amount; settlement-shaped entries
  (ruta_accounts/net_accounts, 20260828172003) are dropped as in the filed figure."""
  raise PortStub("function:get_vat_ruta_source_lines")


async def get_vat_declaration_totals(
  session: AsyncSession,
  company_id: UUID,
  start: date,
  end: date,
  accounts: list[str],
  ruta_accounts: list[str],
  net_accounts: list[str],
) -> dict[str, Any]:
  """The `get_vat_declaration_totals(p_company_id, p_start, p_end, p_accounts, p_ruta_accounts, p_net_accounts)` RPC
  (db_objects: vat, python_service): the momsdeklaration figure, `{totals: [{account_number, debit, credit}], ...}` per
  account over posted lines in the range, without closing entries, vat_settlement entries, marked kontantmetod
  reversals and settlement-shaped entries (a ruta account with 2650/1650, or a pure 26xx movement against 1630).
  Stub (PLAN 4.10) for reconciliation.tests.01 (tests/pg/vat-ruta-drilldown-reconcile)."""
  raise PortStub("function:get_vat_declaration_totals")


# src/lib/vat/account-vat-treatment.ts and account-vat-box.ts: the five readings below carry their TS bodies, ported ahead
# by banking.delta.17 (a booking asks them for every cost account with a momskod); vat.api.01 ports the files and tests.
# Revenue (class 3) treatments and the box they feed; None: a valid treatment kept out of every ruta (OSS).
_REVENUE_RUTA: dict[str, str | None] = {
  "standard_25": "ruta05",
  "reduced_12": "ruta05",
  "reduced_6": "ruta05",
  "exempt": "ruta42",
  "reverse_charge_domestic": "ruta41",
  "reverse_charge_eu_goods": "ruta35",
  "reverse_charge_eu_services": "ruta39",
  "triangulation_eu_goods": "ruta38",
  "own_use": "ruta06",
  "export_goods": "ruta36",
  "export_services": "ruta40",
  "vmb": "ruta07",
  "rental_voluntary": "ruta08",
  "oss": None,
}

# Class 4-6 treatments with one box each (reverse_charge_domestic depends on the account).
_PURCHASE_RUTA: dict[str, str] = {
  "triangulation_eu_goods": "ruta37",
  "import_goods": "ruta50",
  "reverse_charge_eu_goods": "ruta20",
  "reverse_charge_eu_services": "ruta21",
  "reverse_charge_non_eu_services": "ruta22",
}

# Treatments whose default rate does not depend on the account class; the reverse charges are left out. Trepartshandel is
# zero on both sides: the middleman self-assesses no acquisition VAT.
_FIXED_DEFAULT_RATES: dict[str, float | None] = {
  "standard_25": 0.25,
  "reduced_12": 0.12,
  "reduced_6": 0.06,
  "exempt": 0.0,
  "vmb": None,
  "oss": None,
  "rental_voluntary": 0.25,
  "export_goods": 0.0,
  "export_services": 0.0,
  "triangulation_eu_goods": 0.0,
  "own_use": 0.25,
  "import_goods": 0.25,
}


def momsredovisning_shape_of_lines(lines: Sequence[Mapping[str, Any]], tax_accounts: Sequence[str]) -> Literal["net_account_shape", "tax_account_shape"] | None:
  """src/lib/vat/voucher-vat-impact.ts momsredovisningShapeOfLines: the momsredovisning shape of a verifikat with these
  lines ({account_number, debit_amount, credit_amount}), or None when it is an ordinary verifikat the rutor read.
  `tax_accounts` is skattekonto_shape_accounts for the company. Stub (PLAN 4.10) for bookkeeping.tests.07
  (tests/pg/voucher-vat-impact-shapes)."""
  raise PortStub("src/lib/vat/voucher-vat-impact.ts:momsredovisningShapeOfLines")


def is_vat_treatment_allowed_for_account_class(treatment: AccountVatTreatment, account_class: float) -> bool:
  """src/lib/vat/account-vat-treatment.ts isVatTreatmentAllowedForAccountClass: a class 3 account takes the revenue
  treatments (REVENUE_RUTA's keys), any other class the treatments resolveVatTreatmentRuta maps to a box.
  `account_class` is the TS's Number(accountNumber[0]), so NaN (float) for a non-digit."""
  if account_class == 3:
    return treatment in _REVENUE_RUTA
  return resolve_vat_treatment_ruta(treatment, account_class) is not None


def default_rate_for_vat_treatment(treatment: AccountVatTreatment, account_class: float) -> float | None:
  """src/lib/vat/account-vat-treatment.ts defaultRateForVatTreatment: the booking rate (AccountVatRate: 0, 0.06,
  0.12, 0.25 or None) an omitted default_vat_rate takes for a treatment on an account class."""
  if treatment in _FIXED_DEFAULT_RATES:
    return _FIXED_DEFAULT_RATES[treatment]
  # Reverse charge on a class 4 to 6 account carries a real acquisition rate, which drives the rc-basis check.
  return 0.25 if 4 <= account_class <= 6 else 0.0


def is_vat_box_account(account_number: str) -> bool:
  """src/lib/vat/account-vat-box.ts isVatBoxAccount: a 26xx VAT account other than 2650 (a momsruta override may
  only sit there)."""
  return re.fullmatch(r"26[0-9]{2}", account_number) is not None and account_number != "2650"


def is_account_vat_treatment(value: Any) -> bool:
  """`typeof value === 'string' && ACCOUNT_VAT_TREATMENTS.includes(value)`."""
  return isinstance(value, str) and value in ACCOUNT_VAT_TREATMENTS


def resolve_vat_treatment_ruta(treatment: AccountVatTreatment, account_class: float, account_number: str | None = None) -> dict[str, Any] | None:
  """The momsdeklaration mapping (`{box, ...}`) of an account's configured VAT treatment for an account of the class,
  or None."""
  if account_class == 3:
    box = _REVENUE_RUTA.get(treatment)
    return {"box": box, "side": "credit"} if box else None
  if not 4 <= account_class <= 6:
    return None
  if treatment == "reverse_charge_domestic":
    # BAS 2026 splits group 44 by what is bought: 4410 and 4415-4417 are råvaror och material (ruta 23), 4420 and 4425-4427
    # are tjänster (ruta 24, crm#1754).
    service = account_number is not None and re.fullmatch(r"442[0567]", account_number) is not None
    return {"box": "ruta23" if account_class == 4 and not service else "ruta24", "side": "debit"}
  box = _PURCHASE_RUTA.get(treatment)
  return {"box": box, "side": "debit"} if box else None


async def validate_vat_number(raw_vat_number: str) -> dict[str, Any]:
  """VIES validation of an EU VAT number: the VatValidationResult dict (`valid`, and `unavailable: True` when VIES
  gave no verdict, plus country_code, vat_number, name, address, error as the TS sets them). Never raises."""
  raise PortStub("src/lib/vat/vies-client.ts:validateVatNumber")


def vat_validation_columns(result: dict[str, Any], previous_vat_number: str | None, next_vat_number: str) -> dict[str, Any] | None:
  """The {vat_number_validated, vat_number_validated_at} columns to write after re-validating a customer's VAT number
  on update, or None to leave them untouched (a VIES outage keeps an earlier check of the same number)."""
  raise PortStub("src/lib/vat/vies-client.ts:vatValidationColumns")


def country_permits_reverse_charge(country: str | None) -> bool:
  """src/lib/vat/country-codes.ts countryPermitsReverseCharge: normalizeCountryCode(country) !== 'SE'. Stub (PLAN 4.10)
  for invoicing.api.01 (vat-rules.ts)."""
  raise PortStub("src/lib/vat/country-codes.ts:countryPermitsReverseCharge")


def is_eu_goods_destination(code: str) -> bool:
  """src/lib/vat/country-codes.ts isEuGoodsDestination: the EU VAT area (members and their territories) plus XI.
  Stub (PLAN 4.10) for invoicing.api.01 (vat-rules.ts)."""
  raise PortStub("src/lib/vat/country-codes.ts:isEuGoodsDestination")


def is_eu_vat_area_country(code: str) -> bool:
  """isEuVatAreaCountry: whether the ISO code is an EU country for VAT. Stub (PLAN 4.10), needed by invoicing.delta.03
  (lib/invoices/invoice-parties.ts)."""
  raise PortStub("src/lib/vat/country-codes.ts:isEuVatAreaCountry")


def is_eu_trade_vat_prefix(prefix: str | None) -> bool:
  """src/lib/vat/country-codes.ts isEuTradeVatPrefix: a VAT-number prefix of a member state other than SE (EL, XI
  included). Stub (PLAN 4.10) for invoicing.api.01 (vat-rules.ts)."""
  raise PortStub("src/lib/vat/country-codes.ts:isEuTradeVatPrefix")


def current_vat_period(moms_period: str, now: Any = None) -> dict[str, int]:
  raise PortStub("src/lib/vat/period-defaults.ts:currentVatPeriod")


def most_recent_ended_vat_period(moms_period: str, now: Any = None) -> dict[str, int]:
  raise PortStub("src/lib/vat/period-defaults.ts:mostRecentEndedVatPeriod")


async def filed_vat_periods_reopened_by(session: AsyncSession, company_id: UUID | str, before: str | None, after: str | None) -> list[dict[str, Any]]:
  """src/lib/vat/filed-periods-reopened.ts filedVatPeriodsReopenedBy: the filed momsdeklaration periods
  ({tax_period, period_start, period_end, filed_on}, earliest first) that are locked today (start on or before
  `before`) and open after the move (end after `after`, or every one when the lock is removed); [] when nothing is
  locked today or the lock moves forward. Ported ahead by tenancy.delta.02 for PUT /settings (stubs/tenancy.csv), over
  the list_vat_filings stub."""
  if before is None:
    return []
  if after is not None and after >= before:
    return []
  reopened = [
    {"tax_period": f["tax_period"], "period_start": f["period_start"], "period_end": f["period_end"], "filed_on": f["filed_on"]}
    for f in await list_vat_filings(session, company_id)
    if f["period_start"] <= before and (after is None or f["period_end"] > after)
  ]
  return sorted(reopened, key=lambda p: p["period_start"])


async def filed_vat_periods_of_dates(session: AsyncSession, company_id: UUID | str, dates: list[str]) -> dict[str, dict[str, str]]:
  """The filed momsperiod of each date that lies in one, `{date: {tax_period, period_start, period_end, filed_on}}`,
  in one read of the filing record; a date outside every filed period has no entry. Raises when the record cannot be
  read."""
  raise PortStub("src/lib/vat/filed-period-for-date.ts:filedVatPeriodsOfDates")


async def set_oss_account_countries(ctx: Any, items: list[dict[str, Any]], *, dry_run: bool = False) -> Any:
  """src/lib/vat/oss-account-countries.ts setOssAccountCountries: which EU country (and, on a sales account, which
  rate) each OSS account is for. `ctx` is an operation context (session, company_id, log, user_id); the outcome an
  OperationOutcome of {accounts, updated, unchanged}. Stub added by ledger.api.09 for POST
  /bookkeeping/accounts/oss-countries."""
  raise PortStub("src/lib/vat/oss-account-countries.ts:setOssAccountCountries")


def swedish_vat_number_abroad(identity: dict[str, Any] | None) -> str | None:
  """src/lib/vat/seller-country.ts swedishVatNumberAbroad (api.vat.seller_country, imported on call: its org-number
  invariants reach api.common.shared_types, which reads this module)."""
  from api.vat.seller_country import swedish_vat_number_abroad as answer

  return answer(identity)  # type: ignore[arg-type]


async def vat_period_deadline(session: AsyncSession, company_id: UUID | str, input_: Mapping[str, Any]) -> dict[str, Any]:
  """src/lib/vat/filing-record-store.ts vatPeriodDeadline over {periodType, year, period}: VatPeriodDeadline {tax_period, due_date
  (YYYY-MM-DD, None when no date can be placed), filed, ...the period's placement}: the period's deadline row when there is one, else the
  day the generator would give it. Stub (PLAN 4.10) for banking.api.15 (order_skattekonto_sources)."""
  raise PortStub("src/lib/vat/filing-record-store.ts:vatPeriodDeadline")
