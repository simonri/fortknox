"""Tax services. Stubs for the parts other modules need before tax is ported (PLAN 4.10)."""

from typing import Any

from api.common.port_stub import PortStub


def suggest_category(description: str) -> str | None:
  """src/lib/tax/expense-warnings.ts suggestCategory: the transaction category a description's keywords point at (the
  first of its case-insensitive patterns that matches: software, equipment, travel, marketing, professional services,
  education, office, bank fees, card fees, currency exchange), else None. Stub (PLAN 4.10) for banking.api.02
  (category-suggestions.ts getSuggestedCategories)."""
  raise PortStub("src/lib/tax/expense-warnings.ts:suggestCategory")


def is_swedish_holiday_iso(iso_date: str) -> bool:
  """src/lib/tax/swedish-holidays.ts isSwedishHolidayISO: whether a YYYY-MM-DD date is a Swedish public holiday
  (helgdag). Stub (PLAN 4.10) for salary.api.01 (lib/salary/shift-premium-engine.ts computePremiumLines)."""
  raise PortStub("src/lib/tax/swedish-holidays.ts:isSwedishHolidayISO")


def build_info_sru(submitter: Any, now: Any) -> str:
  raise PortStub("src/lib/reports/sru/envelope.ts:buildInfoSru")


def generate_sru_submission(declaration: Any) -> Any:
  """src/lib/reports/ink2/sru-generator.ts generateSRUSubmission: the INK2 INFO.SRU and BLANKETTER.SRU files
  ({infoSru, blanketterSru}), the redovisare identity through to_redovisare12. Stub (tests only: platform.delta.07's org-number-doors test)."""
  raise PortStub("src/lib/reports/ink2/sru-generator.ts:generateSRUSubmission")


def generate_ne_sru_submission(declaration: Any) -> Any:
  """src/lib/reports/ne-bilaga/sru-generator.ts generateNESRUSubmission: the NE-bilaga SRU files, the owner's
  personnummer through to_redovisare12. Stub (tests only: platform.delta.07's org-number-doors test)."""
  raise PortStub("src/lib/reports/ne-bilaga/sru-generator.ts:generateNESRUSubmission")
