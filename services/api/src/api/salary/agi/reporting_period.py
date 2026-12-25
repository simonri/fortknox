"""The AGI redovisningsperiod of a salary run, the payout month (port of src/lib/salary/agi/reporting-period.ts): defined in
api.tax.agi_reporting_period; payroll keeps reading it from here."""

from api.tax.agi_reporting_period import (
  AgiReportingPeriod,
  agi_period_differs_from_run_period,
  agi_reporting_period,
  format_agi_period_compact,
  format_agi_period_dashed,
)

__all__ = [
  "AgiReportingPeriod",
  "agi_period_differs_from_run_period",
  "agi_reporting_period",
  "format_agi_period_compact",
  "format_agi_period_dashed",
]
