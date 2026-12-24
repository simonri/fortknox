"""Port of src/lib/salary/fora/__tests__/pay.test.ts (8 cases): Fora's pay figure, the engine's bruttolön minus the
taxable rows Fora's list of lönetyper leaves out."""

from decimal import Decimal
from typing import Any

from api.salary.fora.pay import FORA_PAY_TREATMENT, fora_pay_amount
from api.salary.line_item_roles import PAYSLIP_LINE_ROLES


def line(item_type: str, amount: float, **flags: bool) -> dict[str, Any]:
  return {"item_type": item_type, "amount": amount, "is_taxable": True, "is_gross_deduction": False, "is_net_deduction": False, **flags}


class TestForaPayTreatment:
  def test_classifies_every_payslip_row_type_the_engine_knows(self) -> None:
    assert set(FORA_PAY_TREATMENT) == set(PAYSLIP_LINE_ROLES)

  def test_only_takes_out_rows_the_engine_counts_into_the_bruttolon_and_keeps_out_what_never_is_in_it(self) -> None:
    roles = {
      "excluded": {"addition"},
      "outside_gross": {"benefit", "reimbursement", "net_deduction", "net_rounding", "text"},
      "counted": {"base_salary", "addition", "absence", "gross_deduction"},
    }
    assert {t: PAYSLIP_LINE_ROLES[t] for t, treatment in FORA_PAY_TREATMENT.items() if PAYSLIP_LINE_ROLES[t] not in roles[treatment]} == {}

  def test_leaves_out_taxable_traktamente_and_bilersattning_as_fora_lists_them(self) -> None:
    assert FORA_PAY_TREATMENT["traktamente_taxable"] == "excluded"
    assert FORA_PAY_TREATMENT["mileage_taxable"] == "excluded"
    assert FORA_PAY_TREATMENT["semesterersattning"] == "counted"
    assert FORA_PAY_TREATMENT["sick_day2_14"] == "counted"
    assert FORA_PAY_TREATMENT["bonus"] == "counted"


class TestForaPayAmount:
  def test_is_the_bruttolon_when_nothing_fora_excludes_is_on_the_payslip(self) -> None:
    lines = [line("monthly_salary", 30000), line("ob_weekend", 1250.5), line("benefit_meals", 900)]
    assert fora_pay_amount(31250.5, lines) == Decimal("31250.5")

  def test_takes_out_taxable_traktamente_and_taxable_mileage(self) -> None:
    lines = [line("monthly_salary", 30000), line("traktamente_taxable", 480), line("mileage_taxable", 312.4)]
    assert fora_pay_amount("30792.40", lines) == 30000

  def test_leaves_a_row_the_engine_did_not_add_not_taxable_or_flagged_as_a_deduction(self) -> None:
    lines = [
      line("traktamente_taxable", 480, is_taxable=False),
      line("mileage_taxable", 300, is_gross_deduction=True),
      line("mileage_taxable", 200, is_net_deduction=True),
    ]
    assert fora_pay_amount(30000, lines) == 30000

  def test_keeps_lonevaxling_deducted_the_cash_actually_paid_out(self) -> None:
    # The engine's bruttolön is already after the 2 000 kr bruttolöneavdrag.
    lines = [line("monthly_salary", 30000), line("gross_deduction_pension", -2000, is_gross_deduction=True)]
    assert fora_pay_amount(28000, lines) == 28000

  def test_rounds_to_ore(self) -> None:
    assert fora_pay_amount(0.3, [line("traktamente_taxable", 0.1)]) == Decimal("0.2")
