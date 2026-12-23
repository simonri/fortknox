"""Port of src/lib/salary/__tests__/cutover-parity.test.ts (3 cases): the categorized vacation fields must not move a
single figure for a company that never sends them.

The expected values were captured in Accounted from the code before the categorized fields existed and are kept
verbatim: every pre-existing key compares exactly, the new keys appear only at their neutral defaults. The fixtures
use the legacy shapes: the opening row has no vacation_as_of_date and no *_days_remaining pools, the booked runs have
no line items, and the payslip has a numeric ytd_net.

The TS answered per-table queues; here the ledger and liability fixtures are rows (the ledger's upsert payload is the
employee's employee_vacation_balances rows). The liability report is reports' generateVacationLiability, not ported
yet: that case waits for the stub's owner.
"""

from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.reports import service as reports_service
from api.salary.payslips import build_payslip_data as payslip_module
from api.salary.payslips.build_payslip_data import build_payslip_data
from api.tests.salary.test_vacation_ledger import Ledger, booked
from sqlalchemy.ext.asyncio import AsyncSession

LEGACY_OPENING_ROW: dict[str, Any] = {
  "cutover_date": "2026-07-01",
  "vacation_paid_days_remaining": 12.5,
  "vacation_days_taken_this_year": 7,
  "vacation_saved_days_by_year": {"2025": 5, "2024": 2},
  "opening_semester_liability": 42000,
  "opening_semester_liability_avgifter": 13196.4,
}

# The keys the categorized model adds, at the only values a legacy fixture may produce.
NEW_LEDGER_DEFAULTS: dict[str, Any] = {"unpaid_days": 0, "advance_days": 0, "saved_days_taken": {}}
# netLiability equals totalLiability whenever no förskottsskuld is loaded, so its neutral value is the captured total. A
# five-day week has no separate days-off figure (vacationDaysOffRemaining null).
NEW_LIABILITY_ROW_DEFAULTS: dict[str, Any] = {"advanceVacationDebt": 0, "netLiability": 66235.68, "vacationDaysOffRemaining": None}
NEW_LIABILITY_TOTALS_DEFAULTS: dict[str, Any] = {"advanceVacationDebt": 0, "netLiability": 66235.68}

LEGACY_BOOKED_SRE: dict[str, Any] = {"vacation_accrual": 4200, "vacation_accrual_avgifter": 1319.64, "avgifter_rate": 0.3142}


def omit(obj: dict[str, Any], keys: list[str]) -> dict[str, Any]:
  return {k: v for k, v in obj.items() if k not in keys}


async def legacy_world(session: AsyncSession, user: User, company: UUID) -> Ledger:
  ledger = Ledger(session, user, company)
  await ledger.seed(
    opening=LEGACY_OPENING_ROW,
    open_rows=[
      {
        "vacation_year_start": "2026-01-01",
        "entitled_days": 10,
        "accrued_days": 0,
        "taken_days": 0,
        "saved_days": {"2025": 5, "2024": 2},
        "forced_payout_days": 0,
      }
    ],
    runs=[booked(7, 3, **LEGACY_BOOKED_SRE), booked(8, 2, **LEGACY_BOOKED_SRE)],
  )
  return ledger


@pytest.mark.asyncio
class TestLedgerSyncWithoutCategorizedFields:
  async def test_seeds_and_recomputes_the_cutover_year_row_exactly_as_before(self, session: AsyncSession, user: User, company: UUID) -> None:
    ledger = await legacy_world(session, user, company)
    result = await ledger.sync("2026-09-13")
    assert result["ok"] is True
    rows = await ledger.rows()
    assert len(rows) == 1
    # The new pools at their neutral defaults only.
    assert {k: rows[0][k] for k in NEW_LEDGER_DEFAULTS} == NEW_LEDGER_DEFAULTS
    # Everything that existed before: exactly the captured output.
    assert [omit(row, list(NEW_LEDGER_DEFAULTS)) for row in rows] == [
      {
        "accrued_days": 0,
        "entitled_days": 19.5,
        "forced_payout_days": 0,
        "saved_days": {"2024": 2, "2025": 5},
        "status": "open",
        "taken_days": 12,
        "vacation_year_start": "2026-01-01",
      }
    ]


@pytest.mark.asyncio
@pytest.mark.needs_stub("api.reports.service.generate_vacation_liability")
class TestVacationLiabilityWithoutCategorizedFields:
  async def test_reports_the_same_rows_and_totals(self, session: AsyncSession, user: User, company: UUID) -> None:
    ledger = await legacy_world(session, user, company)
    await ledger.sync("2026-09-13")
    report = await reports_service.generate_vacation_liability(session, company, "2026-12-31")
    assert {k: report["totals"][k] for k in NEW_LIABILITY_TOTALS_DEFAULTS} == NEW_LIABILITY_TOTALS_DEFAULTS
    for row in report["rows"]:
      assert {k: row[k] for k in NEW_LIABILITY_ROW_DEFAULTS} == NEW_LIABILITY_ROW_DEFAULTS
    legacy_shape = {
      **report,
      "rows": [omit(row, list(NEW_LIABILITY_ROW_DEFAULTS)) for row in report["rows"]],
      "totals": omit(report["totals"], list(NEW_LIABILITY_TOTALS_DEFAULTS)),
    }
    assert legacy_shape == {
      "asOfDate": "2026-12-31",
      "closedYear": None,
      "remeasuredAt": None,
      "rows": [
        {
          "accruedAmount": 50400,
          "accruedAvgifter": 15835.68,
          "avgifterRate": 0.3142,
          "computedAvgifter": 0,
          "computedLiability": 0,
          "dayValue": 0,
          "dayValueEstimated": True,
          "earningPay": 0,
          "employeeId": str(ledger.employee_id),
          "employeeName": "Anna Andersson",
          "employmentStart": "2015-01-01",
          "liabilityChangeAccount": "7290",
          "liabilityDays": 14.5,
          "personnummerLast4": "0000",
          "totalLiability": 66235.68,
          "vacationDaysEntitled": 19.5,
          "vacationDaysRemaining": 7.5,
          "vacationDaysSaved": 7,
          "vacationDaysTaken": 12,
          "vacationRule": "procentregeln",
          "variablePay": 0,
        }
      ],
      "totals": {
        "accruedAmount": 50400,
        "accruedAvgifter": 15835.68,
        "computedAvgifter": 0,
        "computedLiability": 0,
        "computedTotal": 0,
        "totalLiability": 66235.68,
      },
      "vacationYearStart": "2026-01-01",
    }


class TestPayslipDataWithAKnownNet:
  def test_builds_the_same_payslip_data(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payslip_module, "decrypt_personnummer", lambda v: v)
    monkeypatch.setattr(payslip_module, "mask_personnummer", lambda v: "19900101-****")
    data = build_payslip_data(
      run={"period_year": 2026, "period_month": 8, "payment_date": "2026-08-25"},
      sre={
        "gross_salary": 35000,
        "tax_withheld": 8000,
        "tax_withheld_override": None,
        "avgifter_rate": 0.3142,
        "avgifter_amount": 10997,
        "avgifter_amount_override": None,
        "avgifter_basis_override": None,
        "override_reason": None,
        "net_salary": 27000,
        "vacation_accrual": 4200,
        "vacation_accrual_avgifter": 1319.74,
        "ytd_gross": 210000,
        "ytd_tax": 48000,
        "ytd_net": 162000,
        "calculation_breakdown": {"steps": [{"label": "Bruttolön", "formula": "35000", "output": 35000}]},
        "line_items": [{"description": "Grundlön", "amount": 35000, "sort_order": 0}],
      },
      employee={
        "first_name": "Anna",
        "last_name": "Exempelsson",
        "personnummer": "enc",
        "employment_type": "employee",
        "tax_table_number": 33,
        "tax_column": 1,
        "clearing_number": "8327",
        "bank_account_number": "9876543",
      },
      company={"name": "Bolaget AB", "org_number": "5560000000"},
      audience={"kind": "employer"},
    )
    assert data == {
      "bankAccount": "8327-****6543",
      "breakdownSteps": [{"formula": "35000", "label": "Bruttolön", "output": 35000}],
      "companyName": "Bolaget AB",
      "companyOrgNumber": "5560000000",
      "deviationPeriodLabel": None,
      "employeeName": "Anna Exempelsson",
      "employerCost": {
        "avgifterAmount": 10997,
        "avgifterRate": 0.3142,
        "totalEmployerCost": 51516.74,
        "vacationAccrual": 4200,
        "vacationAccrualAvgifter": 1319.74,
      },
      "employmentType": "Anställd",
      "extraTaxWithheld": 0,
      "grossSalary": 35000,
      # quantity and unitPrice are undefined in the TS snapshot.
      "lineItems": [{"amount": 35000, "description": "Grundlön", "quantity": None, "unitPrice": None}],
      "netSalary": 27000,
      "paymentDate": "2026-08-25",
      "periodMonth": 8,
      "periodYear": 2026,
      "personnummerMasked": "19900101-****",
      "taxReference": "Tabell 33, kol 1",
      "taxWithheld": 8000,
      "ytdGross": 210000,
      "ytdNet": 162000,
      "ytdTax": 48000,
    }
