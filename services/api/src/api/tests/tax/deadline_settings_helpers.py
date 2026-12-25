"""The settings row the deadline schedule tests start from (makeSettings of Accounted's deadline tests)."""

from typing import Any

from api.tax.deadline_config import TAX_DEADLINE_CONFIGS, CompanySettingsForDeadlines, DeadlineInstance, TaxDeadlineConfig

_BASE: dict[str, Any] = {
  "entity_type": "aktiebolag",
  "moms_period": "quarterly",
  "f_skatt": True,
  "preliminary_tax_monthly": 5000,
  "vat_registered": True,
  "pays_salaries": False,
  "employer_registered": None,
  "employer_seasonal": False,
  "fiscal_year_start_month": 1,
  "vat_taxable_base_over_40m": False,
  "vat_has_eu_trade": False,
  "vat_filing_method": "electronic",
  "periodisk_sammanstallning_enabled": False,
  "periodisk_sammanstallning_period": "monthly",
  "periodisk_sammanstallning_filing_method": "electronic",
  "kontrolluppgifter_enabled": False,
  "rot_rut_enabled": False,
  "oss_enabled": False,
  "ioss_enabled": False,
  "intrastat_enabled": False,
  "punktskatt_enabled": False,
  "fyllnadsinbetalning_enabled": False,
  "tax_assessment_notices": [],
}


def make_settings(**overrides: Any) -> CompanySettingsForDeadlines:
  settings: Any = {**_BASE, **overrides}
  return settings


def forening_settings(**overrides: Any) -> CompanySettingsForDeadlines:
  """An ideell förening with no tax registrations."""
  registrations = {"moms_period": None, "f_skatt": False, "preliminary_tax_monthly": None, "vat_registered": False}
  return make_settings(**{"entity_type": "ideell_forening", **registrations, **overrides})


def get_config(deadline_type: str) -> TaxDeadlineConfig:
  [config] = [c for c in TAX_DEADLINE_CONFIGS if c.type == deadline_type]
  return config


def ymd(instance: DeadlineInstance) -> tuple[int, int, int]:
  """Year, 0-indexed month and day."""
  return (instance.year, instance.month, instance.day)


def dated(instance: DeadlineInstance) -> tuple[int, int, int, str]:
  return (*ymd(instance), instance.period)
