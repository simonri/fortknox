"""Port of src/lib/salary/payslips/__tests__/build-payslip-data.test.ts (36 cases): the shared PayslipData assembly
(override coalescing, breakdown steps, the tax table the run used, engångsskatt marks), which sections each audience's
copy carries, and the sections fixed on the run when it was issued (BFL 7 kap. 1 §).

The TS vi.mock'ed personnummer (decrypt as identity, mask as a constant); here the two are replaced at the
build_payslip_data import site.
"""

from typing import Any

import pytest
from api.common.js_json import js_stringify
from api.salary.payslips import build_payslip_data as module
from api.salary.payslips.build_payslip_data import (
  build_payslip_data,
  issued_payslip_sections,
  parse_payslip_audience_param,
  parse_payslip_preview_param,
  payslip_file_name,
  payslip_sections_for,
)

RUN: dict[str, Any] = {"period_year": 2026, "period_month": 6, "payment_date": "2026-06-25"}

EMPLOYER: dict[str, Any] = {"kind": "employer"}

EMPLOYEE: dict[str, Any] = {
  "first_name": "Anna",
  "last_name": "Exempelsson",
  "personnummer": "enc",
  "employment_type": "employee",
  "tax_table_number": 33,
  "tax_column": 1,
  "clearing_number": "8327",
  "bank_account_number": "9876543",
}

TOTAL_EMPLOYER_COST = 35000 + 10997 + 4200 + 1319.74


def sre(**overrides: Any) -> dict[str, Any]:
  return {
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
    **overrides,
  }


@pytest.fixture(autouse=True)
def _personnummer(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(module, "decrypt_personnummer", lambda v: v)
  monkeypatch.setattr(module, "mask_personnummer", lambda v: "19900101-****")


def labels(data: dict[str, Any]) -> list[str]:
  return [s["label"] for s in data["breakdownSteps"] or []]


class TestBuildPayslipData:
  def test_assembles_the_payslip_without_overrides(self) -> None:
    data = build_payslip_data(run=RUN, sre=sre(), employee=EMPLOYEE, company={"name": "Bolaget AB", "org_number": "5560000000"}, audience=EMPLOYER)
    assert data["grossSalary"] == 35000
    assert data["taxWithheld"] == 8000
    assert data["netSalary"] == 27000
    assert data["taxReference"] == "Tabell 33, kol 1"
    assert data["employmentType"] == "Anställd"
    assert data["bankAccount"] == "8327-****6543"
    assert data["employerCost"]["totalEmployerCost"] == TOTAL_EMPLOYER_COST
    assert len(data["breakdownSteps"]) == 1
    assert data["personnummerMasked"] == "19900101-****"

  def test_leaves_the_vaxa_stod_refund_note_off_the_payslip_it_is_an_instruction_to_the_employer(self) -> None:
    data = build_payslip_data(
      run=RUN,
      sre=sre(
        calculation_breakdown={
          "steps": [
            {"label": "Bruttolön", "formula": "35000", "output": 35000},
            {"label": "Växa-stöd: ansök om återbetalning hos Skatteverket", "formula": "växa-stöd sänker inte avgiften", "output": None},
          ]
        }
      ),
      employee=EMPLOYEE,
      company={"name": "Bolaget AB", "org_number": None},
      audience=EMPLOYER,
    )
    assert labels(data) == ["Bruttolön"]

  def test_coalesces_tax_avgifter_overrides_and_adjusts_net_accordingly(self) -> None:
    data = build_payslip_data(
      run=RUN,
      sre=sre(tax_withheld_override=7000, avgifter_amount_override=9000, override_reason="jämkning"),
      employee=EMPLOYEE,
      company={"name": "Bolaget AB", "org_number": None},
      audience=EMPLOYER,
    )
    # 1000 kr less tax withheld, 1000 kr more net.
    assert data["taxWithheld"] == 7000
    assert data["netSalary"] == 28000
    assert data["employerCost"]["avgifterAmount"] == 9000
    assert data["employerCost"]["totalEmployerCost"] == 35000 + 9000 + 4200 + 1319.74
    # Engine steps stay, override rows appended with the reason.
    assert "Manuell justering: Skatteavdrag" in labels(data)
    assert "Manuell justering: Arbetsgivaravgifter" in labels(data)
    override_row = next(s for s in data["breakdownSteps"] if s["label"] == "Manuell justering: Skatteavdrag")
    assert override_row["formula"] == "jämkning"

  def test_ignores_an_avgifter_override_on_an_f_skatt_payee_as_the_booking_and_the_agi_do(self) -> None:
    data = build_payslip_data(
      run=RUN,
      sre=sre(avgifter_amount=0, avgifter_amount_override=5000, override_reason="fel"),
      employee={**EMPLOYEE, "f_skatt_status": "f_skatt"},
      company={"name": "Bolaget AB", "org_number": "5560000000"},
      audience=EMPLOYER,
    )
    assert data["employerCost"]["avgifterAmount"] == 0
    assert data["employerCost"]["totalEmployerCost"] == 40519.74
    assert "Manuell justering: Arbetsgivaravgifter" not in labels(data)

  def test_falls_back_to_schablon_tax_reference_and_omits_bank_account_when_data_missing(self) -> None:
    data = build_payslip_data(
      run=RUN,
      sre=sre(),
      employee={**EMPLOYEE, "tax_table_number": None, "clearing_number": None, "bank_account_number": None},
      company={"name": "Bolaget AB", "org_number": None},
      audience=EMPLOYER,
    )
    assert data["taxReference"] == "Schablon 30%"
    assert data["bankAccount"] is None
    assert data["companyOrgNumber"] == ""

  def test_sorts_line_items_by_sort_order(self) -> None:
    data = build_payslip_data(
      run=RUN,
      sre=sre(
        line_items=[
          {"description": "Förmån", "amount": 500, "sort_order": 2},
          {"description": "Grundlön", "amount": 35000, "sort_order": 0},
        ]
      ),
      employee=EMPLOYEE,
      company={"name": "Bolaget AB", "org_number": None},
      audience=EMPLOYER,
    )
    assert [li["description"] for li in data["lineItems"]] == ["Grundlön", "Förmån"]


class TestTaxTableTheRunUsed:
  """#3400."""

  company: dict[str, Any] = {"name": "Bolaget AB", "org_number": None}

  def _ref(self, sre_row: dict[str, Any], employee: dict[str, Any], audience: dict[str, Any] = EMPLOYER) -> str:
    return build_payslip_data(run=RUN, sre=sre_row, employee=employee, company=self.company, audience=audience)["taxReference"]

  def test_prints_the_table_the_run_was_calculated_on_after_the_employee_moved_to_another_table(self) -> None:
    ref = self._ref(sre(tax_table_number=33, tax_column=1, tax_table_year=2026), {**EMPLOYEE, "tax_table_number": 34, "tax_column": 2})
    assert ref == "Tabell 33, kol 1"

  def test_prints_the_same_table_on_the_employee_copy(self) -> None:
    ref = self._ref(
      sre(tax_table_number=33, tax_column=1, tax_table_year=2026),
      {**EMPLOYEE, "tax_table_number": 34, "tax_column": 2},
      {"kind": "employee", "settings": None},
    )
    assert ref == "Tabell 33, kol 1"

  def test_falls_back_to_the_employee_row_for_a_run_row_that_never_had_the_snapshot_written(self) -> None:
    ref = self._ref(sre(tax_table_number=None, tax_column=None, tax_table_year=None), {**EMPLOYEE, "tax_table_number": 34, "tax_column": 2})
    assert ref == "Tabell 34, kol 2"

  def test_prints_schablon_30_for_a_run_taxed_without_a_table_even_if_the_employee_has_one_now(self) -> None:
    ref = self._ref(sre(tax_table_number=None, tax_column=1, tax_table_year=2026), {**EMPLOYEE, "tax_table_number": 34, "tax_column": 1})
    assert ref == "Schablon 30%"

  def test_prints_column_1_when_the_snapshot_has_a_table_but_no_column_as_the_engine_calculated(self) -> None:
    ref = self._ref(sre(tax_table_number=33, tax_column=None, tax_table_year=2026), {**EMPLOYEE, "tax_table_number": 34, "tax_column": 3})
    assert ref == "Tabell 33, kol 1"


class TestForhojtSkatteavdrag:
  def build(self, **overrides: Any) -> dict[str, Any]:
    return build_payslip_data(run=RUN, sre=sre(**overrides), employee=EMPLOYEE, company={"name": "Bolaget AB", "org_number": None}, audience=EMPLOYER)

  def test_carries_the_frozen_extra_next_to_the_total_tax(self) -> None:
    data = self.build(tax_withheld=11000, extra_tax_withheld=3000, net_salary=24000)
    assert (data["taxWithheld"], data["extraTaxWithheld"], data["netSalary"]) == (11000, 3000, 24000)

  def test_drops_the_split_under_a_per_run_tax_override_the_override_is_one_figure(self) -> None:
    data = self.build(tax_withheld=11000, extra_tax_withheld=3000, net_salary=24000, tax_withheld_override=9000)
    assert (data["taxWithheld"], data["extraTaxWithheld"], data["netSalary"]) == (9000, 0, 26000)

  def test_reads_a_row_calculated_before_the_column_existed_as_no_extra(self) -> None:
    assert self.build()["extraTaxWithheld"] == 0


class TestPayslipFileName:
  def test_builds_the_period_stamped_filename(self) -> None:
    assert payslip_file_name(RUN, EMPLOYEE) == "lonespec_Exempelsson_Anna_2026-06.pdf"


class TestEngangsskatt:
  def test_marks_a_line_taxed_at_a_flat_one_off_percentage_in_its_description(self) -> None:
    data = build_payslip_data(
      run=RUN,
      sre=sre(
        line_items=[
          {"description": "Grundlön", "amount": 35000, "sort_order": 0, "one_off_tax_percent": None},
          {"description": "Bonus", "amount": 5000, "sort_order": 10, "one_off_tax_percent": 30},
        ]
      ),
      employee=EMPLOYEE,
      company={"name": "Bolaget AB", "org_number": None},
      audience=EMPLOYER,
    )
    assert [li["description"] for li in data["lineItems"]] == ["Grundlön", "Bonus (engångsskatt 30 %)"]


def employee_audience(employer_cost: bool | None, breakdown: bool | None) -> dict[str, Any]:
  return {"kind": "employee", "settings": {"salary_payslip_show_employer_cost": employer_cost, "salary_payslip_show_breakdown": breakdown}}


class TestAudience:
  """crm#202."""

  company: dict[str, Any] = {"name": "Bolaget AB", "org_number": "5560000000"}

  def build(self, audience: dict[str, Any]) -> dict[str, Any]:
    return build_payslip_data(
      run=RUN, sre=sre(tax_withheld_override=7000, override_reason="jämkning"), employee=EMPLOYEE, company=self.company, audience=audience
    )

  def test_keeps_both_sections_on_the_employer_view_whatever_the_company_switches_say(self) -> None:
    data = self.build(EMPLOYER)
    assert data["employerCost"] is not None
    assert labels(data) == ["Bruttolön", "Manuell justering: Skatteavdrag"]

  def test_omits_arbetsgivarkostnad_from_the_employee_copy_when_its_switch_is_off(self) -> None:
    assert self.build(employee_audience(False, True))["employerCost"] is None

  def test_never_leaks_the_employer_cost_through_berakningsunderlag_when_only_the_employer_cost_switch_is_off(self) -> None:
    # The engine's steps carry the employer cost figures themselves.
    steps = [
      {"label": "Bruttolön", "formula": "35000", "output": 35000},
      {"label": "Arbetsgivaravgifter", "formula": "35000 x 31,42 %", "output": 10997},
      {"label": "Semesteravsättning (procentregeln 12 %)", "formula": "35000 x 12 %", "output": 4200},
      {"label": "Arbetsgivaravgifter på semesteravsättning", "formula": "4200 x 31,42 %", "output": 1319.74},
      {"label": "Total arbetsgivarkostnad", "formula": "summa", "output": 51516.74},
    ]
    row = sre(calculation_breakdown={"steps": steps}, avgifter_amount_override=10000, override_reason="justering")
    data = build_payslip_data(run=RUN, sre=row, employee=EMPLOYEE, company=self.company, audience=employee_audience(False, True))
    serialized = js_stringify(data)
    assert "Arbetsgivaravgifter" not in serialized
    assert "Total arbetsgivarkostnad" not in serialized
    assert "Semesteravsättning" not in serialized
    assert "51516.74" not in serialized
    assert "10997" not in serialized
    assert data["breakdownSteps"] is None
    assert data["employerCost"] is None

    # The employer's own view of the same run keeps every step.
    employer_view = build_payslip_data(run=RUN, sre=row, employee=EMPLOYEE, company=self.company, audience=EMPLOYER)
    assert "Total arbetsgivarkostnad" in labels(employer_view)
    assert "Manuell justering: Arbetsgivaravgifter" in labels(employer_view)

  def test_requires_the_employer_cost_for_the_breakdown_sections_follow_both_switches_together(self) -> None:
    def sections_for(employer_cost: bool, breakdown: bool) -> dict[str, bool]:
      return payslip_sections_for(employee_audience(employer_cost, breakdown))

    assert sections_for(True, True) == {"employerCost": True, "breakdown": True}
    assert sections_for(True, False) == {"employerCost": True, "breakdown": False}
    assert sections_for(False, True) == {"employerCost": False, "breakdown": False}
    assert sections_for(False, False) == {"employerCost": False, "breakdown": False}

  def test_omits_berakningsunderlag_engine_and_override_steps_from_the_employee_copy_when_its_switch_is_off(self) -> None:
    data = self.build(employee_audience(True, False))
    assert data["breakdownSteps"] is None
    assert data["employerCost"]["totalEmployerCost"] == TOTAL_EMPLOYER_COST

  def test_never_changes_the_pay_itself_gross_tax_and_net_are_the_same_on_every_copy(self) -> None:
    employer = self.build(EMPLOYER)
    employee = self.build(employee_audience(False, False))
    assert employee["grossSalary"] == employer["grossSalary"]
    assert employee["taxWithheld"] == employer["taxWithheld"]
    assert employee["netSalary"] == employer["netSalary"]
    assert employee["lineItems"] == employer["lineItems"]

  def test_prints_both_sections_on_the_employee_copy_of_a_company_without_a_settings_row_or_with_null_columns(self) -> None:
    assert payslip_sections_for({"kind": "employee", "settings": None}) == {"employerCost": True, "breakdown": True}
    assert payslip_sections_for(employee_audience(None, None)) == {"employerCost": True, "breakdown": True}


class TestSectionsFixedWhenTheRunWasIssued:
  """BFL 7 kap. 1 §."""

  company: dict[str, Any] = {"name": "Bolaget AB", "org_number": "5560000000"}
  HIDDEN_NOW = employee_audience(False, False)
  SHOWN_NOW = employee_audience(True, True)
  issued_shown: dict[str, Any] = {
    **RUN,
    "payslip_sections_issued_at": "2026-06-24T08:00:00.000Z",
    "payslip_show_employer_cost": True,
    "payslip_show_breakdown": True,
  }
  issued_hidden: dict[str, Any] = {
    **RUN,
    "payslip_sections_issued_at": "2026-06-24T08:00:00.000Z",
    "payslip_show_employer_cost": False,
    "payslip_show_breakdown": False,
  }

  def build(self, run: dict[str, Any], audience: dict[str, Any]) -> dict[str, Any]:
    return build_payslip_data(run=run, sre=sre(), employee=EMPLOYEE, company=self.company, audience=audience)

  def test_keeps_both_sections_on_a_run_sent_with_them_shown_after_the_company_hides_them(self) -> None:
    data = self.build(self.issued_shown, self.HIDDEN_NOW)
    assert data["employerCost"] is not None
    assert labels(data) == ["Bruttolön"]

  def test_keeps_both_sections_hidden_on_a_run_sent_with_them_hidden_after_the_company_shows_them_again(self) -> None:
    data = self.build(self.issued_hidden, self.SHOWN_NOW)
    assert data["employerCost"] is None
    assert data["breakdownSteps"] is None

  def test_follows_the_live_switches_on_a_run_not_yet_sent(self) -> None:
    not_sent = {**RUN, "payslip_sections_issued_at": None, "payslip_show_employer_cost": None, "payslip_show_breakdown": None}
    hidden = self.build(not_sent, self.HIDDEN_NOW)
    assert hidden["employerCost"] is None
    assert hidden["breakdownSteps"] is None
    shown = self.build(not_sent, self.SHOWN_NOW)
    assert shown["employerCost"] is not None
    assert len(shown["breakdownSteps"]) == 1

  def test_prints_everything_on_the_employer_view_of_an_issued_run_whatever_it_was_issued_with(self) -> None:
    data = self.build(self.issued_hidden, EMPLOYER)
    assert data["employerCost"] is not None
    assert len(data["breakdownSteps"]) == 1

  def test_reads_a_snapshot_only_once_it_carries_an_issue_time_and_never_shows_the_breakdown_without_the_employer_cost(self) -> None:
    assert issued_payslip_sections(None) is None
    assert issued_payslip_sections({"payslip_sections_issued_at": None, "payslip_show_employer_cost": False}) is None
    assert issued_payslip_sections(
      {"payslip_sections_issued_at": "2026-06-24T08:00:00.000Z", "payslip_show_employer_cost": False, "payslip_show_breakdown": True}
    ) == {"employerCost": False, "breakdown": False}
    assert payslip_sections_for(self.HIDDEN_NOW, self.issued_shown) == {"employerCost": True, "breakdown": True}


class TestParsePayslipAudienceParam:
  def test_reads_an_absent_or_employer_value_as_the_employer_view(self) -> None:
    assert parse_payslip_audience_param(None) == "employer"
    assert parse_payslip_audience_param("") == "employer"
    assert parse_payslip_audience_param("employer") == "employer"

  def test_reads_employee_as_the_employee_copy_and_refuses_anything_else(self) -> None:
    assert parse_payslip_audience_param("employee") == "employee"
    assert parse_payslip_audience_param("Employee") is None
    assert parse_payslip_audience_param("auditor") is None


class TestParsePayslipPreviewParam:
  def test_reads_an_absent_empty_or_off_value_as_no_preview(self) -> None:
    for value in (None, "", "0", "false"):
      assert parse_payslip_preview_param(value) is False

  def test_reads_1_or_true_as_a_preview_and_refuses_anything_else(self) -> None:
    assert parse_payslip_preview_param("1") is True
    assert parse_payslip_preview_param("true") is True
    assert parse_payslip_preview_param("yes") is None
    assert parse_payslip_preview_param("TRUE") is None


class TestTextRows:
  """lib/salary/text-rows.ts."""

  def build(self, line_items: list[dict[str, Any]]) -> dict[str, Any]:
    return build_payslip_data(
      run=RUN, sre=sre(line_items=line_items), employee=EMPLOYEE, company={"name": "Bolaget AB", "org_number": None}, audience=EMPLOYER
    )

  def test_orders_base_salary_recurring_text_manual_text_then_the_rest_by_sort_order(self) -> None:
    data = self.build(
      [
        {"item_type": "bonus", "description": "Bonus", "amount": 5000, "sort_order": 1},
        {"item_type": "text", "description": "Manuell text sist", "amount": 0, "sort_order": 300, "source_recurring_line_id": None},
        {"item_type": "net_deduction_union", "description": "Fackavgift", "amount": -450, "sort_order": 250, "source_recurring_line_id": "rec-union"},
        {"item_type": "text", "description": "Återkommande text två", "amount": 0, "sort_order": 11, "source_recurring_line_id": "rec-2"},
        {"item_type": "monthly_salary", "description": "Grundlön", "amount": 35000, "sort_order": 0},
        {"item_type": "text", "description": "Manuell text först", "amount": 0, "sort_order": 5},
        {"item_type": "text", "description": "Återkommande text ett", "amount": 0, "sort_order": 10, "source_recurring_line_id": "rec-1"},
        {"item_type": "vacation", "description": "Semester", "amount": 336, "quantity": 2, "sort_order": 20},
      ]
    )
    assert [li["description"] for li in data["lineItems"]] == [
      "Grundlön",
      "Återkommande text ett",
      "Återkommande text två",
      "Manuell text först",
      "Manuell text sist",
      "Bonus",
      "Semester",
      "Fackavgift",
    ]

  def test_maps_a_text_row_to_its_words_amount_0_and_text_true_and_leaves_money_rows_unmarked(self) -> None:
    data = self.build(
      [
        {"item_type": "monthly_salary", "description": "Grundlön", "amount": 35000, "quantity": 1, "unit_price": 35000, "sort_order": 0},
        {
          "item_type": "text",
          "description": "Lön enligt kollektivavtal",
          "amount": 0,
          "quantity": None,
          "unit_price": None,
          "one_off_tax_percent": None,
          "sort_order": 5,
        },
      ]
    )
    money, words = data["lineItems"]
    assert words == {"description": "Lön enligt kollektivavtal", "amount": 0, "text": True}
    assert money.get("text") is None
    assert (money["description"], money["amount"], money["quantity"], money["unitPrice"]) == ("Grundlön", 35000, 1, 35000)

  def test_never_changes_the_pay_everything_but_the_lines_is_the_same_with_and_without_text_rows(self) -> None:
    lines = [{"item_type": "monthly_salary", "description": "Grundlön", "amount": 35000, "sort_order": 0}]
    plain = self.build(lines)
    with_text = self.build([*lines, {"item_type": "text", "description": "Textrad", "amount": 0, "sort_order": 10, "source_recurring_line_id": "rec-1"}])
    assert {k: v for k, v in with_text.items() if k != "lineItems"} == {k: v for k, v in plain.items() if k != "lineItems"}
    assert len(with_text["lineItems"]) == 2

  def test_does_not_reorder_the_stored_line_array_it_was_given(self) -> None:
    line_items = [
      {"item_type": "text", "description": "Text", "amount": 0, "sort_order": 5},
      {"item_type": "monthly_salary", "description": "Grundlön", "amount": 35000, "sort_order": 0},
    ]
    self.build(line_items)
    assert [li["description"] for li in line_items] == ["Text", "Grundlön"]
