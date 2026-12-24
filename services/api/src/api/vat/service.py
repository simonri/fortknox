"""VAT services: the names other modules call. What is still a PortStub (PLAN 4.10) says which TS export it stands for."""

from collections.abc import Mapping, Sequence
from datetime import date
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.vat.account_vat_box import ACCOUNT_VAT_BOXES, AccountVatBox, is_vat_box_account
from api.vat.account_vat_treatment import (
  ACCOUNT_VAT_TREATMENTS,
  AccountVatTreatment,
  default_rate_for_vat_treatment,
  is_account_vat_treatment,
  is_vat_treatment_allowed_for_account_class,
  resolve_vat_treatment_ruta,
)
from api.vat.country_codes import (
  COUNTRY_CONSISTENCY_MESSAGES,
  CountryConsistencyIssue,
  check_country_consistency,
  country_permits_reverse_charge,
  default_country_for_party,
  get_country_name,
  is_assigned_country_code,
  is_eu_goods_destination,
  is_eu_trade_vat_prefix,
  normalize_country_code,
  vat_number_country_prefix,
)

if TYPE_CHECKING:
  from api.vat.filing_record import VatFilingRecord

__all__ = [
  "ACCOUNT_VAT_BOXES",
  "ACCOUNT_VAT_TREATMENTS",
  "COUNTRY_CONSISTENCY_MESSAGES",
  "AccountVatBox",
  "AccountVatTreatment",
  "CountryConsistencyIssue",
  "check_country_consistency",
  "country_permits_reverse_charge",
  "current_vat_period",
  "default_country_for_party",
  "default_rate_for_vat_treatment",
  "default_vat_rate_for_treatment",
  "derive_swedish_vat_number",
  "filed_vat_periods_of_dates",
  "filed_vat_periods_reopened_by",
  "get_country_name",
  "get_vat_declaration_totals",
  "get_vat_ruta_source_lines",
  "is_account_vat_treatment",
  "is_assigned_country_code",
  "is_eu_goods_destination",
  "is_eu_trade_vat_prefix",
  "is_valid_swedish_vat_number",
  "is_vat_box_account",
  "is_vat_treatment_allowed_for_account_class",
  "list_vat_filings",
  "momsredovisning_shape_of_lines",
  "most_recent_ended_vat_period",
  "normalize_country_code",
  "normalize_vat_number",
  "normalize_vat_rate_to_fraction",
  "resolve_vat_treatment_ruta",
  "set_oss_account_countries",
  "swedish_vat_number_abroad",
  "treatment_deducts_input_vat",
  "validate_vat_number",
  "vat_number_country_prefix",
  "vat_registered_without_org_number",
  "vat_validation_columns",
]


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


async def list_vat_filings(session: AsyncSession, company_id: UUID | str) -> "list[VatFilingRecord]":
  """src/lib/vat/filing-record-store.ts listVatFilings: the company's filed momsdeklarationer as VatFilingRecord dicts
  (deadline_id, period_type, year, period, tax_period, period_start, period_end, filed_on, source, reference), from
  its completed, undismissed VAT deadlines, most recently completed first."""
  from api.vat.filing_record_store import list_vat_filings as impl

  return await impl(session, company_id)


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


def momsredovisning_shape_of_lines(lines: Sequence[Mapping[str, Any]], tax_accounts: Sequence[str]) -> Literal["net_account_shape", "tax_account_shape"] | None:
  """src/lib/vat/voucher-vat-impact.ts momsredovisningShapeOfLines: the momsredovisning shape of a verifikat with these
  lines ({account_number, debit_amount, credit_amount}), or None when it is an ordinary verifikat the rutor read.
  `tax_accounts` is skattekonto_shape_accounts for the company. Stub (PLAN 4.10) for bookkeeping.tests.07
  (tests/pg/voucher-vat-impact-shapes)."""
  raise PortStub("src/lib/vat/voucher-vat-impact.ts:momsredovisningShapeOfLines")


async def validate_vat_number(raw_vat_number: str) -> dict[str, Any]:
  """VIES validation of an EU VAT number: the VatValidationResult dict (`valid`, and `unavailable: True` when VIES
  gave no verdict, plus country_code, vat_number, name, address, error as the TS sets them). Never raises."""
  raise PortStub("src/lib/vat/vies-client.ts:validateVatNumber")


def vat_validation_columns(result: dict[str, Any], previous_vat_number: str | None, next_vat_number: str) -> dict[str, Any] | None:
  """The {vat_number_validated, vat_number_validated_at} columns to write after re-validating a customer's VAT number
  on update, or None to leave them untouched (a VIES outage keeps an earlier check of the same number)."""
  raise PortStub("src/lib/vat/vies-client.ts:vatValidationColumns")


def current_vat_period(moms_period: str, now: Any = None) -> dict[str, int]:
  raise PortStub("src/lib/vat/period-defaults.ts:currentVatPeriod")


def most_recent_ended_vat_period(moms_period: str, now: Any = None) -> dict[str, int]:
  raise PortStub("src/lib/vat/period-defaults.ts:mostRecentEndedVatPeriod")


async def filed_vat_periods_reopened_by(session: AsyncSession, company_id: UUID | str, before: str | None, after: str | None) -> list[dict[str, Any]]:
  """src/lib/vat/filed-periods-reopened.ts filedVatPeriodsReopenedBy: the filed momsdeklaration periods
  ({tax_period, period_start, period_end, filed_on}, earliest first) that are locked today (start on or before
  `before`) and open after the move (end after `after`, or every one when the lock is removed); [] when nothing is
  locked today or the lock moves forward.

  Moving bookkeeping_locked_through back is legitimate (correcting an error found after filing, voluntarily and before
  Skatteverket finds it, so no skattetillägg), but it is an accountant's decision: the API asks the caller to acknowledge the
  filed periods by name. A closed fiscal year needs no such check: it stays closed by its own flag whatever the lock date
  says. Each record carries the range it declares (a helårsmoms record spans its räkenskapsår), so every cadence is judged by
  the same two comparisons."""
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
  """src/lib/vat/seller-country.ts swedishVatNumberAbroad: the country the address names when the VAT number is
  Swedish and the address ends abroad (`identity` is `{vatNumber, address}`, the extraction's supplier block), else
  None. Stub (PLAN 4.10) for documents.api.05 (reading/assemble.ts projectExtraction's seller country)."""
  raise PortStub("src/lib/vat/seller-country.ts:swedishVatNumberAbroad")
