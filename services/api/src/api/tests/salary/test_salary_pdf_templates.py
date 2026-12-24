"""Ports of the salary PDF template tests (src/lib/salary/pdf/__tests__/): bank-list-template.test.ts (1 case),
payslip-template-sections.test.ts (4), payslip-template-sign.test.ts (2), payslip-template-text-rows.test.ts (4) and
run-underlag-template.test.ts (3).

Accounted rendered with @react-pdf/renderer and read the content streams back (tests/pdf-text.ts); here the WeasyPrint
templates are rendered and their text is read back with pypdfium2, as the route tests do. A glyph the font cannot
draw would come back as a control character or be missing, so the sign assertions still bite.
"""

from typing import Any

import pytest
from api.salary.payment.bank_list import render_bank_list_pdf
from api.salary.payslips import build_payslip_data as build_payslip_data_module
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
  "payer": {"name": "Testbolaget AB", "orgNumber": "556000-0000", "account": "5050-1055", "cashAccount": None},
  "payees": [
    {"employeeId": "emp-1", "name": "Anna Test", "maskedAccount": "6000-****6789", "amount": 20000.5, "reference": "000018"},
    {"employeeId": "emp-2", "name": "Bo Test", "maskedAccount": "83279-****7890", "amount": 18750.25, "reference": "000026"},
  ],
  "warnings": ["BIC härleddes. Spara BIC under Inställningar → Fakturor."],
  "correction": None,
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
    assert "Inställningar > Fakturor" in text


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


@pytest.mark.asyncio
class TestPayslipPdfForhojtSkatteavdrag:
  async def test_prints_the_statutory_tax_and_the_requested_extra_as_two_rows(self) -> None:
    out = pdf_text(await render_payslip_pdf(sections_payslip(taxWithheld=8000, extraTaxWithheld=3000)))
    assert "Extra skatteavdrag" in out
    assert "-5 000,00" in out
    assert "-3 000,00" in out
    assert "-8 000,00" not in out

  async def test_prints_one_tax_row_when_nothing_extra_was_withheld(self) -> None:
    out = pdf_text(await render_payslip_pdf(sections_payslip(taxWithheld=8000, extraTaxWithheld=0)))
    assert "Extra skatteavdrag" not in out
    assert "-8 000,00" in out


def text_rows_payslip(**over: Any) -> dict[str, Any]:
  """Every money figure has non-zero öre, so "0,00" can only come from a row printed with a zero amount."""
  return {
    "companyName": "Testbolaget AB",
    "companyOrgNumber": "556677-8899",
    "employeeName": "Anna Andersson",
    "personnummerMasked": "19850101-XXXX",
    "employmentType": "Anställd",
    "periodYear": 2026,
    "periodMonth": 9,
    "paymentDate": "2026-09-25",
    "lineItems": [
      {"description": "Grundlön", "quantity": 1, "unitPrice": 35000.5, "amount": 35000.5},
      {"description": "Lön enligt kollektivavtal", "amount": 0, "text": True},
      {"description": "Bonus Q3", "amount": 5000.25},
    ],
    "grossSalary": 40000.75,
    "taxWithheld": 9123.45,
    "netSalary": 30877.3,
    "taxReference": "Tabell 33, kol 1",
    "employerCost": {
      "avgifterRate": 0.3142,
      "avgifterAmount": 12568.24,
      "vacationAccrual": 4800.09,
      "vacationAccrualAvgifter": 1508.19,
      "totalEmployerCost": 58877.27,
    },
    "ytdGross": 360007.75,
    "ytdTax": 82111.05,
    "ytdNet": 277896.7,
    "breakdownSteps": [{"label": "Bruttolön", "formula": "grundlön + bonus", "output": 40000.75}],
    **over,
  }


@pytest.mark.asyncio
class TestPayslipPdfTextRows:
  """crm#1076: a 0 kr text row used to print "0,00"."""

  async def test_prints_a_text_rows_words_and_no_amount_for_it(self) -> None:
    out = pdf_text(await render_payslip_pdf(text_rows_payslip()))
    assert "Lön enligt kollektivavtal" in out
    assert "0,00" not in out
    assert "35 000,50" in out
    assert "5 000,25" in out

  async def test_the_same_row_without_the_text_flag_would_print_a_zero_amount(self) -> None:
    lines = [
      {"description": "Grundlön", "quantity": 1, "unitPrice": 35000.5, "amount": 35000.5},
      {"description": "Lön enligt kollektivavtal", "amount": 0},
    ]
    assert "0,00" in pdf_text(await render_payslip_pdf(text_rows_payslip(lineItems=lines)))

  async def test_prints_a_text_row_with_a_unicode_minus_in_its_words_with_an_ascii_minus(self) -> None:
    lines = [{"description": f"Grundlön {UNICODE_MINUS} avdrag enligt avtal", "amount": 0, "text": True}]
    out = pdf_text(await render_payslip_pdf(text_rows_payslip(lineItems=lines)))
    assert "Grundlön - avdrag enligt avtal" in out
    assert UNICODE_MINUS not in out
    assert chr(0x12) not in out

  async def test_renders_stored_rows_end_to_end_in_payslip_order_without_amounts_on_the_text_rows(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(build_payslip_data_module, "decrypt_personnummer", lambda v: v)
    monkeypatch.setattr(build_payslip_data_module, "mask_personnummer", lambda v: "19900101-****")
    data = build_payslip_data_module.build_payslip_data(
      run={"period_year": 2026, "period_month": 9, "payment_date": "2026-09-25"},
      sre={
        "gross_salary": 40000.75,
        "tax_withheld": 9123.45,
        "tax_withheld_override": None,
        "avgifter_rate": 0.3142,
        "avgifter_amount": 12568.24,
        "avgifter_amount_override": None,
        "avgifter_basis_override": None,
        "override_reason": None,
        "net_salary": 30877.3,
        "vacation_accrual": 4800.09,
        "vacation_accrual_avgifter": 1508.19,
        "ytd_gross": 360007.75,
        "ytd_tax": 82111.05,
        "ytd_net": 277896.7,
        "calculation_breakdown": {"steps": [{"label": "Bruttolön", "formula": "grundlön + bonus", "output": 40000.75}]},
        "line_items": [
          {"item_type": "bonus", "description": "Bonus Q3", "amount": 5000.25, "sort_order": 20},
          {"item_type": "text", "description": "Manuell textrad", "amount": 0, "sort_order": 5},
          {"item_type": "monthly_salary", "description": "Grundlön", "amount": 35000.5, "quantity": 1, "unit_price": 35000.5, "sort_order": 0},
          {"item_type": "text", "description": "Återkommande textrad", "amount": 0, "sort_order": 10, "source_recurring_line_id": "rec-1"},
        ],
      },
      employee={
        "first_name": "Anna",
        "last_name": "Exempelsson",
        "personnummer": "enc",
        "employment_type": "employee",
        "tax_table_number": 33,
        "tax_column": 1,
        "clearing_number": None,
        "bank_account_number": None,
      },
      company={"name": "Bolaget AB", "org_number": "5560000000"},
      audience={"kind": "employer"},
    )
    out = pdf_text(await render_payslip_pdf(data))
    assert "0,00" not in out
    order = [out.find(words) for words in ("Grundlön", "Återkommande textrad", "Manuell textrad", "Bonus Q3")]
    assert all(index >= 0 for index in order)
    assert order == sorted(order)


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
        "personnelCategory": "tjansteman",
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
    "declaredAvgifter": None,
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

  async def test_prints_the_whole_krona_declared_avgift_under_the_ore_exact_total_only_when_they_differ(self) -> None:
    """crm#1149."""
    differs = pdf_text(await render_run_underlag_pdf(underlag(declaredAvgifter=10608)))
    assert "Deklarerad avgift i AGI (hela kronor)" in differs
    assert "10 608,00" in differs
    assert "10 609,10" in differs

    assert "Deklarerad avgift" not in pdf_text(await render_run_underlag_pdf(underlag()))
