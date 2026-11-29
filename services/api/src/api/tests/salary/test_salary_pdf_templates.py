"""Ports of the salary PDF template tests (src/lib/salary/pdf/__tests__/): bank-list-template.test.ts (1 case),
payslip-template-sections.test.ts (2), payslip-template-sign.test.ts (2) and run-underlag-template.test.ts (2).

Accounted rendered with @react-pdf/renderer and read the content streams back (tests/pdf-text.ts); here the WeasyPrint
templates are rendered and their text is read back with pypdfium2, as the route tests do. A glyph the font cannot
draw would come back as a control character or be missing, so the sign assertions still bite.
"""

from typing import Any

import pytest
from api.salary.payment.bank_list import render_bank_list_pdf
from api.salary.payslips.payslip_pdf import render_payslip_pdf
from api.salary.run_underlag import render_run_underlag_pdf
from api.tests.salary.test_payment_routes import pdf_text

UNICODE_MINUS = chr(0x2212)

BANK_LIST: dict[str, Any] = {
  "format": "bg_lb",
  "filename": "bg_lb_lon_2026-04.txt",
  "paymentDate": "2026-04-24",
  "periodLabel": "2026-04",
  "employeeCount": 2,
  "totalAmount": 38750.75,
  "payer": {"name": "Testbolaget AB", "orgNumber": "556000-0000", "account": "5050-1055"},
  "payees": [
    {"employeeId": "emp-1", "name": "Anna Test", "maskedAccount": "6000-****6789", "amount": 20000.5, "reference": "000018"},
    {"employeeId": "emp-2", "name": "Bo Test", "maskedAccount": "83279-****7890", "amount": 18750.25, "reference": "000026"},
  ],
  "warnings": ["BIC härleddes. Spara BIC under Inställningar → Fakturering."],
}


@pytest.mark.asyncio
class TestSalaryBankListPdf:
  async def test_prints_every_payee_line_the_total_and_the_file_it_describes(self) -> None:
    text = pdf_text(await render_bank_list_pdf(BANK_LIST, "2026-04-20T08:00:00.000Z"))
    assert "Banklista" in text
    assert "bg_lb_lon_2026-04.txt" in text
    assert "Utbetalningsnummer" in text
    for payee in BANK_LIST["payees"]:
      assert payee["name"] in text
      assert payee["maskedAccount"] in text
      assert payee["reference"] in text
    assert "20 000,50" in text
    assert "18 750,25" in text
    assert "38 750,75" in text
    # The settings arrow has no Helvetica glyph in Accounted's PDF; it prints as ">".
    assert "Inställningar > Fakturering" in text


def sections_payslip(**over: Any) -> dict[str, Any]:
  return {
    "companyName": "Testbolaget AB",
    "companyOrgNumber": "556677-8899",
    "employeeName": "Anna Andersson",
    "personnummerMasked": "19850101-XXXX",
    "employmentType": "Anställd",
    "periodYear": 2026,
    "periodMonth": 8,
    "paymentDate": "2026-08-25",
    "lineItems": [{"description": "Grundlon", "quantity": 1, "unitPrice": 35000, "amount": 35000}],
    "grossSalary": 35000,
    "taxWithheld": 8000,
    "netSalary": 27000,
    "taxReference": "Tabell 33, kol 1",
    "employerCost": {
      "avgifterRate": 0.3142,
      "avgifterAmount": 10997,
      "vacationAccrual": 4200,
      "vacationAccrualAvgifter": 1319.74,
      "totalEmployerCost": 51516.74,
    },
    "ytdGross": 210000,
    "ytdTax": 48000,
    "ytdNet": 162000,
    "breakdownSteps": [{"label": "Steg ett", "formula": "grundlon", "output": 35000}],
    **over,
  }


@pytest.mark.asyncio
class TestPayslipPdfOptionalSections:
  """The template prints what the data holds: which optional sections a copy carries is decided by its audience in
  build_payslip_data (crm#202)."""

  async def test_prints_the_employer_cost_and_the_calculation_steps_when_the_data_carries_them(self) -> None:
    out = pdf_text(await render_payslip_pdf(sections_payslip()))
    assert "Arbetsgivarkostnad" in out
    assert "51 516,74" in out
    assert "Steg ett" in out

  async def test_leaves_both_sections_out_when_the_data_omits_them_and_still_prints_the_pay(self) -> None:
    out = pdf_text(await render_payslip_pdf(sections_payslip(employerCost=None, breakdownSteps=None)))
    assert "Arbetsgivarkostnad" not in out
    assert "51 516,74" not in out
    assert "Steg ett" not in out
    assert "27 000,00" in out


def sign_payslip(**over: Any) -> dict[str, Any]:
  return {
    "companyName": "Testbolaget AB",
    "companyOrgNumber": "556677-8899",
    "employeeName": "Anna Andersson",
    "personnummerMasked": "19850101-XXXX",
    "employmentType": "tillsvidare",
    "periodYear": 2026,
    "periodMonth": 8,
    "paymentDate": "2026-08-25",
    "lineItems": [
      {"description": "Månadslön", "quantity": 1, "unitPrice": 35000, "amount": 35000},
      {"description": "Sjukfrånvaro", "quantity": 1, "unitPrice": -1234.56, "amount": -1234.56},
    ],
    "grossSalary": 33765.44,
    "taxWithheld": 7654.32,
    "netSalary": 26111.12,
    "taxReference": "Tabell 33, kolumn 1",
    "employerCost": {
      "avgifterRate": 0.3142,
      "avgifterAmount": 10609.1,
      "vacationAccrual": 4051.85,
      "vacationAccrualAvgifter": 1273.09,
      "totalEmployerCost": 49699.48,
    },
    "ytdGross": 270123.52,
    "ytdTax": 61234.56,
    "ytdNet": 208888.96,
    **over,
  }


@pytest.mark.asyncio
class TestPayslipPdfSignRendering:
  """Issue #1982."""

  async def test_prints_the_tax_deduction_and_a_negative_line_with_an_ascii_minus(self) -> None:
    text = pdf_text(await render_payslip_pdf(sign_payslip()))
    # The Preliminär skatt row used to prefix a literal U+2212 outside fmt(), which the font could not draw.
    assert "-7 654,32" in text
    # A negative line item (absence, deduction) goes through fmt().
    assert "-1 234,56" in text
    assert chr(0x12) not in text
    assert UNICODE_MINUS not in text

  async def test_prints_the_calculation_engine_formula_strings_with_an_ascii_minus(self) -> None:
    # The engine builds these with U+2212 (they are shown on screen too); the PDF maps them at the render site.
    data = sign_payslip(
      breakdownSteps=[
        {"label": "Bruttolön", "formula": f"grundlön + tillägg + frånvaro {UNICODE_MINUS} bruttoavdrag", "output": 33765.44},
        {"label": "Nettolön", "formula": f"bruttolön {UNICODE_MINUS} skatt {UNICODE_MINUS} nettoavdrag", "output": 26111.12},
        {"label": "Sjukavdrag", "formula": f"{UNICODE_MINUS}(full lön {UNICODE_MINUS} sjuklön + karensavdrag)", "output": -1234.56},
      ]
    )
    text = pdf_text(await render_payslip_pdf(data))
    assert "grundlön + tillägg + frånvaro - bruttoavdrag" in text
    assert "bruttolön - skatt - nettoavdrag" in text
    assert "-(full lön - sjuklön + karensavdrag)" in text
    assert chr(0x12) not in text
    assert UNICODE_MINUS not in text


def underlag(**over: Any) -> dict[str, Any]:
  return {
    "companyName": "Testbolaget AB",
    "companyOrgNumber": "556677-8899",
    "periodYear": 2026,
    "periodMonth": 8,
    "paymentDate": "2026-08-25",
    "isCorrection": False,
    "corrected": False,
    "generatedAt": "2026-09-01T10:00:00.000Z",
    "rows": [
      {
        "employeeId": "emp-1",
        "employeeName": "Anna Ek",
        "personnummerLast4": "1234",
        "employmentType": "employee",
        "periodYear": 2026,
        "periodMonth": 8,
        "paymentDate": "2026-08-25",
        "grossSalary": 33765.44,
        "taxWithheld": 7654.32,
        "netSalary": 26111.12,
        "avgifterAmount": 10609.1,
        "avgifterRate": 0.3142,
        "vacationAccrual": -1234.56,
        "vacationAccrualAvgifter": 0,
        "totalEmployerCost": 43139.98,
        "sickDays": 0,
        "vabDays": 0,
        "parentalDays": 0,
        "vacationDaysTaken": 0,
        "salaryRunStatus": "booked",
      }
    ],
    "totals": {
      "grossSalary": 33765.44,
      "taxWithheld": 7654.32,
      "netSalary": 26111.12,
      "avgifterAmount": 10609.1,
      "vacationAccrual": -1234.56,
      "vacationAccrualAvgifter": 0,
      "totalEmployerCost": 43139.98,
    },
    "entries": [
      {
        "description": "Lön augusti 2026",
        "voucher": "L-8",
        "lines": [
          {"account_number": "7210", "account_name": "Löner till tjänstemän", "line_description": "Bruttolön", "debit_amount": 33765.44, "credit_amount": 0},
          {"account_number": "2710", "account_name": "Personalskatt", "line_description": "Skatt", "debit_amount": 0, "credit_amount": 7654.32},
          {"account_number": "1930", "account_name": None, "line_description": "Nettolön", "debit_amount": 0, "credit_amount": 26111.12},
        ],
        "totalDebit": 33765.44,
        "totalCredit": 33765.44,
      }
    ],
    **over,
  }


@pytest.mark.asyncio
class TestSalaryRunUnderlagPdf:
  async def test_prints_the_employees_totals_voucher_and_kontering_negatives_with_an_ascii_minus(self) -> None:
    text = pdf_text(await render_run_underlag_pdf(underlag()))
    assert "Lönesammanställning" in text
    assert "Anna Ek" in text
    assert "Verifikationer: L-8" in text
    assert "Personalskatt" in text
    assert "33 765,44" in text
    assert "-1 234,56" in text
    assert UNICODE_MINUS not in text

  async def test_says_so_when_the_run_is_a_rattelsekorning_or_was_later_corrected(self) -> None:
    correction = pdf_text(await render_run_underlag_pdf(underlag(isCorrection=True)))
    assert "rättelsekörning" in correction

    corrected = pdf_text(await render_run_underlag_pdf(underlag(corrected=True, entries=[])))
    assert "korrigerats" in corrected
    assert "Nollkörning" in corrected
