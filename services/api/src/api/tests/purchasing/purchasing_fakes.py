"""TS-behavior fakes for the owner stubs purchasing's routes reach (fake_if_stubbed: each applies only while the owner's
function is still a PortStub, so the cases run the real port once the owner lands)."""

import re
from typing import Any

import pytest
from api.agent import service as agent
from api.common.api_schemas import purchasing as purchasing_schemas
from api.money import to_double
from api.public_v1 import service as public_v1
from api.salary import service as salary_service
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.vat import service as vat
from sqlalchemy import text

# src/lib/salary/account-mapping.ts LINE_ITEM_ACCOUNTS (the entries purchasing reads).
_LINE_ITEM_ACCOUNTS = {"mileage_taxfree": "7331", "mileage_taxable": "7332", "expense_reimbursement": "2820"}


def base_line_item_account(item_type: str) -> str:
  return _LINE_ITEM_ACCOUNTS[item_type]


class PayrollConfigMissingError(Exception):
  code = "SALARY_PAYROLL_CONFIG_MISSING"

  def __init__(self, year: int) -> None:
    super().__init__(f"Payroll rates for {year} are not loaded yet; payroll, trips and allowances dated {year} cannot be calculated until they are.")
    self.year = year


def _camel(name: str) -> str:
  return re.sub(r"_([a-z0-9])", lambda m: m.group(1).upper(), name)


# src/lib/salary/payroll-config.ts loadPayrollConfig: the row's columns as camelCase keys, numerics as JS numbers.
async def load_payroll_config(session: Any, year: int) -> dict[str, Any]:
  row = (await session.execute(text("SELECT * FROM salary_payroll_config WHERE config_year = :y"), {"y": year})).mappings().first()
  if row is None:
    raise PayrollConfigMissingError(year)
  out: dict[str, Any] = {}
  for key, value in row.items():
    if key in ("id", "created_at"):
      continue
    out[_camel(key)] = to_double(value) if value is not None and not isinstance(value, int | bool) else value
  out["avgifterReduced65plus"] = out.pop("avgifterReduced65Plus", out.get("avgifterReduced65plus"))
  return out


# src/lib/salary/expense-claim-lines.ts findPayslipLineForClaim
async def find_payslip_line_for_claim(session: Any, company_id: Any, claim_id: str) -> dict[str, Any] | None:
  row = (
    (
      await session.execute(
        text("""
          SELECT sli.id::text AS line_id, sr.id::text AS salary_run_id, sr.status AS run_status, sr.period_year, sr.period_month
            FROM salary_line_items sli
            LEFT JOIN salary_run_employees sre ON sre.id = sli.salary_run_employee_id
            LEFT JOIN salary_runs sr ON sr.id = sre.salary_run_id
           WHERE sli.company_id = CAST(:c AS uuid) AND sli.source_expense_claim_id = CAST(:id AS uuid)
        """),
        {"c": str(company_id), "id": claim_id},
      )
    )
    .mappings()
    .first()
  )
  if row is None or row["salary_run_id"] is None:
    return None
  return dict(row)


# src/lib/api/v1/check-period-lock.ts checkPeriodLock
async def check_period_lock(session: Any, company_id: Any, date: str) -> dict[str, Any]:
  lock_through = (
    await session.execute(text("SELECT bookkeeping_locked_through::text FROM company_settings WHERE company_id = CAST(:c AS uuid)"), {"c": str(company_id)})
  ).scalar_one_or_none()
  if lock_through and date <= lock_through:
    return {"locked": True, "reason": "company_lock_date_covers"}
  period = (
    (
      await session.execute(
        text("""
          SELECT id::text AS id, is_closed, locked_at FROM fiscal_periods
           WHERE company_id = CAST(:c AS uuid) AND period_start <= CAST(CAST(:d AS text) AS date) AND period_end >= CAST(CAST(:d AS text) AS date)
        """),
        {"c": str(company_id), "d": date},
      )
    )
    .mappings()
    .first()
  )
  if period is None:
    return {"locked": False, "reason": "no_fiscal_period"}
  if period["is_closed"]:
    return {"locked": True, "reason": "period_is_closed", "fiscal_period_id": period["id"]}
  if period["locked_at"]:
    return {"locked": True, "reason": "period_locked_at_set", "fiscal_period_id": period["id"]}
  return {"locked": False, "fiscal_period_id": period["id"]}


# src/lib/vat/supplier-invoice-line-checks.ts treatmentDeductsInputVat / defaultVatRateForTreatment
def treatment_deducts_input_vat(vat_treatment: str | None) -> bool:
  return (vat_treatment or "") not in ("exempt", "export")


def default_vat_rate_for_treatment(vat_treatment: str | None) -> float:
  match vat_treatment:
    case "reduced_12":
      return 0.12
    case "reduced_6":
      return 0.06
    case "reverse_charge" | "export" | "exempt":
      return 0
    case _:
      return 0.25


# src/lib/vat/vat-rate-unit.ts normalizeVatRateToFraction
def normalize_vat_rate_to_fraction(rate: Any) -> float:
  try:
    n = float(rate)
  except (TypeError, ValueError):
    return 0
  if n != n or n in (float("inf"), float("-inf")) or n < 0:
    return 0
  fraction = n / 100 if n > 1 else n
  return fraction if fraction <= 1 else 0


# src/lib/pending-operations/risk-tiers.ts getRiskLevel, for the one operation purchasing stages (unknown is 'high').
def get_risk_level(operation_type: str, params: Any = None) -> str:
  return "medium" if operation_type == "attach_document_to_transaction" else "high"


def install(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, agent, "get_risk_level", get_risk_level)
  fake_if_stubbed(monkeypatch, vat, "normalize_vat_rate_to_fraction", normalize_vat_rate_to_fraction)
  fake_if_stubbed(monkeypatch, vat, "treatment_deducts_input_vat", treatment_deducts_input_vat)
  fake_if_stubbed(monkeypatch, vat, "default_vat_rate_for_treatment", default_vat_rate_for_treatment)
  # The request schema imported the two by name.
  fake_if_stubbed(monkeypatch, purchasing_schemas, "treatment_deducts_input_vat", treatment_deducts_input_vat)
  fake_if_stubbed(monkeypatch, purchasing_schemas, "default_vat_rate_for_treatment", default_vat_rate_for_treatment)
  fake_if_stubbed(monkeypatch, salary_service, "load_payroll_config", load_payroll_config)
  fake_if_stubbed(monkeypatch, salary_service, "base_line_item_account", base_line_item_account)
  fake_if_stubbed(monkeypatch, salary_service, "find_payslip_line_for_claim", find_payslip_line_for_claim)
  fake_if_stubbed(monkeypatch, public_v1, "check_period_lock", check_period_lock)
