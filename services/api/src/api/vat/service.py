"""VAT services: the names other modules call. What is still a PortStub (PLAN 4.10) says which TS export it stands for."""

from collections.abc import Mapping
from datetime import date
from typing import TYPE_CHECKING, Any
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
from api.vat.declaration_totals_rpc import get_vat_declaration_totals
from api.vat.filed_period_for_date import filed_vat_periods_of_dates
from api.vat.period_defaults import current_vat_period, most_recent_ended_vat_period
from api.vat.supplier_invoice_line_checks import default_vat_rate_for_treatment, treatment_deducts_input_vat
from api.vat.vat_number import derive_swedish_vat_number, is_valid_swedish_vat_number, normalize_vat_number, vat_registered_without_org_number
from api.vat.vat_rate_unit import normalize_vat_rate_to_fraction
from api.vat.vies_client import validate_vat_number, vat_validation_columns
from api.vat.voucher_vat_impact import momsredovisning_shape_of_lines

if TYPE_CHECKING:
  from api.vat.filing_record import VatFilingRecord
  from api.vat.filing_record_store import VatPeriodDeadline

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


async def set_oss_account_countries(ctx: Any, items: list[dict[str, Any]], *, dry_run: bool = False) -> Any:
  """src/lib/vat/oss-account-countries.ts setOssAccountCountries (api.vat.oss_account_countries, imported on call: the ledger's
  operation shapes reach this module): which EU country (and, on a sales account, which rate) each OSS account is for. `ctx` is an
  operation context (session, company_id, log, user_id); the outcome an OperationOutcome of {accounts, updated, unchanged}."""
  from api.vat.oss_account_countries import set_oss_account_countries as impl

  return await impl(ctx, items, dry_run=dry_run)


def swedish_vat_number_abroad(identity: dict[str, Any] | None) -> str | None:
  """src/lib/vat/seller-country.ts swedishVatNumberAbroad (api.vat.seller_country, imported on call: its org-number
  invariants reach api.common.shared_types, which reads this module)."""
  from api.vat.seller_country import swedish_vat_number_abroad as answer

  return answer(identity)  # type: ignore[arg-type]


async def vat_period_deadline(session: AsyncSession, company_id: UUID | str, input_: Mapping[str, Any]) -> "VatPeriodDeadline":
  """src/lib/vat/filing-record-store.ts vatPeriodDeadline (api.vat.filing_record_store) over {periodType, year, period}: the period's deadline
  row when there is one, else the day the generator would give it."""
  from api.vat.filing_record_store import vat_period_deadline as impl

  return await impl(session, company_id, input_)
