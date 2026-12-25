"""The VAT module's pure rules (vat.api.01) against Accounted: lib/vat/account-vat-treatment.ts, account-vat-box.ts,
country-codes.ts, eu-countries.ts, filing-record.ts, moms-box-mapping.ts,
period-defaults.ts, period-selection.ts, supplier-invoice-line-checks.ts, vat-number.ts, vat-rate-unit.ts and vies-client.ts'
parsing, and the parts of lib/tax/deadline-config.ts, deadline-generator.ts and
lib/reports/eu-trade.ts the filing record reads, ported ahead of their owners. Recorded by
docs/port/tools/parity/record_vat.py."""

import dataclasses
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest
from api.deadlines.service import create_linked_report_period
from api.reports.service import helarsmoms_has_eu_trade
from api.tax import deadline_config
from api.vat import (
  account_vat_box,
  account_vat_treatment,
  country_codes,
  eu_countries,
  filing_record,
  period_defaults,
  supplier_invoice_line_checks,
  vat_number,
  vat_rate_unit,
  vies_client,
)
from api.vat import moms_box_mapping as moms
from api.vat.moms_box_mapping import BOX_LABELS
from api.vat.period_selection import resolve_initial_vat_period_selection


def _is_undefined(value: Any) -> bool:
  return repr(value) == "UNDEFINED"


def _opt(value: Any) -> Any:
  """An optional TS parameter: undefined is the Python default (None). An account class is the double Number() gave."""
  if isinstance(value, Decimal):
    return float(value)
  return None if _is_undefined(value) else value


def _exact(value: Any) -> Any:
  """The port's double sats at the parity boundary."""
  if isinstance(value, float):
    return Decimal(str(value))
  if isinstance(value, dict):
    return {k: _exact(v) for k, v in value.items()}
  return [_exact(v) for v in value] if isinstance(value, list | tuple) else value


def _calendar(settings: dict[str, Any]) -> dict[str, Any]:
  years = [{("declared_first" if k == "declaredFirst" else k): v for k, v in fy.items()} for fy in settings["fiscal_years"]]
  return {**settings, "fiscal_years": years}


def _constants() -> dict[str, Any]:
  return {
    "ACCOUNT_VAT_BOXES": account_vat_box.ACCOUNT_VAT_BOXES,
    "ACCOUNT_VAT_TREATMENTS": account_vat_treatment.ACCOUNT_VAT_TREATMENTS,
    "BOX_LABELS": BOX_LABELS,
    "COUNTRY_CONSISTENCY_MESSAGES": country_codes.COUNTRY_CONSISTENCY_MESSAGES,
    "COUNTRY_OPTIONS": country_codes.COUNTRY_OPTIONS,
    "EU_COUNTRIES": eu_countries.EU_COUNTRIES,
  }


def _consistency(party: dict[str, Any]) -> Any:
  return country_codes.check_country_consistency(party_type=party["partyType"], country=party["country"], vat_number=_opt(party["vatNumber"]))


def _with_reference(notes: Any, reference: Any) -> Any:
  return filing_record.with_vat_filing_reference(_opt(notes), filing_record.KEEP_REFERENCE if _is_undefined(reference) else reference)


def _vat_deadline(*args: Any) -> Any:
  """The fixture's month is 1-12."""
  deadline = deadline_config.get_vat_deadline_for_period(*args)
  if deadline is None:
    return None
  day = {"day": deadline.day, "month": deadline.month + 1, "year": deadline.year}
  return {**day, "period": deadline.period, "period_label": deadline.period_label}


def _moms_boxes() -> dict[str, Any]:
  return {
    "VAT_ACCOUNT_TABLE": list(moms.VAT_ACCOUNT_TABLE.items()),
    "ACCOUNT_TO_BOX": list(moms.ACCOUNT_TO_BOX.items()),
    "VILANDE_VAT_ACCOUNTS": sorted(moms.VILANDE_VAT_ACCOUNTS),
    "LEGAL_VAT_RATES": supplier_invoice_line_checks.LEGAL_VAT_RATES,
    "reverse_charge": moms.reverse_charge_basis_accounts(),
    "reverse_charge_by_rate": [moms.reverse_charge_basis_accounts(rate) for rate in (0.25, 0.12, 0.06)],
    "import": moms.import_basis_accounts(),
  }


def _parsed(raw: str) -> Any:
  parsed = vies_client.parse_vat_number(raw)
  return None if parsed is None else {"viesPrefix": parsed["vies_prefix"], "vatNumber": parsed["vat_number"]}


def _initial_selection(moms_period: Any, at: str, over_40m: bool, end_month: Any, filed: list[str] | None) -> Any:
  def is_filed(period_type: str, year: int, period: int) -> bool:
    return filed is not None and ("*" in filed or f"{period_type}:{year}:{period}" in filed)

  return resolve_initial_vat_period_selection(
    moms_period=moms_period,
    over_40m=over_40m,
    fiscal_year_end_month=end_month,
    today=datetime.fromisoformat(at),
    is_filed=None if filed is None else is_filed,
  )


CASES: dict[str, Callable[..., Any]] = {
  "constants": _constants,
  "country_code_of_printed_name": country_codes.country_code_of_printed_name,
  "normalize_country_code": country_codes.normalize_country_code,
  "is_assigned_country_code": country_codes.is_assigned_country_code,
  "get_country_name": country_codes.get_country_name,
  "country_permits_reverse_charge": country_codes.country_permits_reverse_charge,
  "vat_number_country_prefix": country_codes.vat_number_country_prefix,
  "default_country_for_party": country_codes.default_country_for_party,
  "check_country_consistency": _consistency,
  "vat_prefix_for_country": country_codes.vat_prefix_for_country,
  "is_eu_trade_vat_prefix": country_codes.is_eu_trade_vat_prefix,
  "is_eu_vat_area_country": country_codes.is_eu_vat_area_country,
  "is_eu_goods_destination": country_codes.is_eu_goods_destination,
  "is_other_eu_country": eu_countries.is_other_eu_country,
  "resolve_vat_treatment_ruta": account_vat_treatment.resolve_vat_treatment_ruta,
  "is_vat_treatment_allowed": account_vat_treatment.is_vat_treatment_allowed_for_account_class,
  "default_rate_for_vat_treatment": account_vat_treatment.default_rate_for_vat_treatment,
  "vat_treatments_for_account_class": account_vat_treatment.vat_treatments_for_account_class,
  "suggest_vat_treatment": account_vat_treatment.suggest_vat_treatment,
  "vat_rate_from_label": account_vat_treatment.vat_rate_from_label,
  "not_domestic_sale": lambda label: account_vat_treatment.NOT_DOMESTIC_SALE.search(label) is not None,
  "is_vat_box_account": account_vat_box.is_vat_box_account,
  "bas_vat_box": account_vat_box.bas_vat_box,
  "suggest_vat_box_from_name": account_vat_box.suggest_vat_box_from_name,
  "vat_box_deviation_from_name": account_vat_box.vat_box_deviation_from_name,
  "vat_box_label": account_vat_box.vat_box_label,
  "vat_box_ruta_mapping": account_vat_box.vat_box_ruta_mapping,
  "moms_boxes": _moms_boxes,
  "booking_vat_role": moms.booking_vat_role,
  "is_declaration_vat_account": moms.is_declaration_vat_account,
  "vat_basis_account": moms.vat_basis_account,
  "normalize_vat_rate_to_fraction": vat_rate_unit.normalize_vat_rate_to_fraction,
  "normalize_vat_rate_to_decimal": supplier_invoice_line_checks.normalize_vat_rate_to_decimal,
  "derive_swedish_vat_number": vat_number.derive_swedish_vat_number,
  "vat_registered_without_org_number": vat_number.vat_registered_without_org_number,
  "normalize_vat_number": vat_number.normalize_vat_number,
  "is_valid_swedish_vat_number": vat_number.is_valid_swedish_vat_number,
  "parse_vat_number": _parsed,
  "last_ended_calendar_period": lambda kind, at: period_defaults.last_ended_calendar_period(kind, datetime.fromisoformat(at)),
  "most_recent_ended_vat_period": lambda kind, at, over_40m, end_month: period_defaults.most_recent_ended_vat_period(
    kind, datetime.fromisoformat(at), over_40m=over_40m, fiscal_year_end_month=end_month
  ),
  "current_vat_period": lambda kind, at, end_month: period_defaults.current_vat_period(kind, datetime.fromisoformat(at), fiscal_year_end_month=end_month),
  "initial_vat_period_selection": _initial_selection,
  "vat_filing_tax_period": filing_record.vat_filing_tax_period,
  "vat_filing_period_range": filing_record.vat_filing_period_range,
  "vat_filing_period_from_tax_period": filing_record.vat_filing_period_from_tax_period,
  "parse_vat_filing_reference": filing_record.parse_vat_filing_reference,
  "deadline_config_end_month_in": lambda year, settings: deadline_config.fiscal_year_end_month_in(year, _calendar(settings)),
  "deadline_config_years_ending_in": lambda years, settings: [
    dataclasses.asdict(fy) for fy in deadline_config.fiscal_years_ending_in(years, _calendar(settings))
  ],
  "deadline_config_end_key": lambda year, month: deadline_config.fiscal_year_end_key(deadline_config.DeadlineFiscalYear(year, month, "")),
  "deadline_config_vat_deadline": _vat_deadline,
  "linked_report_period": create_linked_report_period,
  "helarsmoms_has_eu_trade": helarsmoms_has_eu_trade,
}


@pytest.mark.parametrize("name", CASES)
def test_reads_as_accounted_does(name: str, parity_fixture: Any, assert_parity: Any) -> None:
  port = CASES[name]
  assert_parity(lambda *args: _exact(port(*(_opt(a) for a in args))), parity_fixture(f"vat/{name}.expected.json.gz"))


def test_rewrites_the_reference_line_as_accounted_does(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(_with_reference, parity_fixture("vat/with_vat_filing_reference.expected.json.gz"))
