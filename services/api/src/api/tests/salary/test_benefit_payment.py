"""Port of src/lib/salary/__tests__/benefit-payment.test.ts (42 cases): an employee's payment for a benefit, taken as a
nettolöneavdrag, reduces the taxable förmånsvärde. The TS mocked ../personnummer (everyone born 1990); the same mock
replaces it at the engine's import site. The whole input space is also pinned by the parity fixtures calculate_salary
and resolve_taxable_benefits."""

from dataclasses import dataclass
from typing import Any

import pytest
from api.common.error_messages import get_error_message
from api.money import js_math_round, round_ore_double
from api.salary.benefit_payments import (
  BenefitLine,
  TaxableBenefits,
  benefit_payment_refusal_details,
  collect_described_lines,
  describe_double_benefit_adjustments,
  double_benefit_adjustment_warning,
  find_double_benefit_adjustments,
  resolve_taxable_benefits,
  stale_benefit_total_refusal,
)
from api.salary.calculation_engine import calculate_salary
from api.tests.salary.engine_support import CONFIG_2026, matches, mock_personnummer


@pytest.fixture(autouse=True)
def _personnummer(monkeypatch: pytest.MonkeyPatch) -> None:
  mock_personnummer(monkeypatch)


# The prod shape of 2026-09-21 (amounts only): salary 48 000, a car benefit of 6 664 and a payment of the same
# amount. Three brackets so the tax proves WHICH base was looked up: 41 336 (a same-amount bruttolöneavdrag adjusts a
# second time), 48 000 (correct) and 54 664 (the pre-fix base: salary plus the whole benefit).
def _rate(income_from: int, income_to: int, tax: int) -> dict[str, Any]:
  return {"tableYear": 2026, "tableNumber": 32, "columnNumber": 1, "incomeFrom": income_from, "incomeTo": income_to, "kind": "amount", "taxAmount": tax}


TAX_RATES = [_rate(0, 45000, 8000), _rate(45001, 50000, 10050), _rate(50001, 90000, 12500)]

SALARY = 48000
CAR = 6664


@dataclass(frozen=True)
class Line:
  """The TS test's Line {itemType, amount, isNetDeduction?, isGrossDeduction?}; the flags ride on the engine input."""

  item_type: str
  amount: float
  net: bool = False
  gross: bool = False
  benefit_type: str | None = None

  @property
  def benefit_line(self) -> BenefitLine:
    return BenefitLine(item_type=self.item_type, amount=self.amount, benefit_type=self.benefit_type)


def bl(lines: list[Line]) -> list[BenefitLine]:
  return [li.benefit_line for li in lines]


def car(amount: float = CAR) -> Line:
  return Line("benefit_car", amount)


def meals(amount: float) -> Line:
  return Line("benefit_meals", amount)


def payment(amount: float, benefit_type: str | None = None) -> Line:
  return Line("net_deduction_benefit_payment", amount, net=True, benefit_type=benefit_type)


def other(amount: float) -> Line:
  return Line("benefit_other", amount)


def gross_deduction(amount: float, item_type: str = "gross_deduction_other") -> Line:
  return Line(item_type, amount, gross=True)


def input_(lines: list[Line]) -> dict[str, Any]:
  return {
    "employmentType": "company_owner",
    "salaryType": "monthly",
    "monthlySalary": SALARY,
    "employmentDegree": 100,
    "taxTableNumber": 32,
    "taxColumn": 1,
    "isSidoinkomst": False,
    "jamkningPercentage": None,
    "jamkningValidFrom": None,
    "jamkningValidTo": None,
    "fSkattStatus": "a_skatt",
    "personnummer": "mock",
    "paymentDate": "2026-09-25",
    "vacationRule": "none",
    "vacationDaysPerYear": 25,
    "semestertillaggRate": 0.0043,
    "vaxaStodEligible": False,
    "vaxaStodStart": None,
    "vaxaStodEnd": None,
    "lineItems": [
      {
        "itemType": li.item_type,
        "amount": li.amount,
        "isTaxable": not li.net,
        "isAvgiftBasis": not li.net,
        "isVacationBasis": False,
        "isGrossDeduction": li.gross,
        "isNetDeduction": li.net,
        "benefitType": li.benefit_type,
      }
      for li in lines
    ],
  }


def calc(lines: list[Line]) -> dict[str, Any]:
  return calculate_salary(input_(lines), CONFIG_2026, TAX_RATES)


def benefits_of(lines: list[Line] | list[BenefitLine]) -> TaxableBenefits:
  result = resolve_taxable_benefits([li.benefit_line if isinstance(li, Line) else li for li in lines])
  if not result.ok:
    raise AssertionError(result.error)
  assert result.benefits is not None
  return result.benefits


def has(benefits: TaxableBenefits, **fields: Any) -> bool:
  return all(getattr(benefits, k) == v for k, v in fields.items())


class TestEmployeePaymentReducesTheTaxableBenefitValue:
  def test_baseline_a_car_benefit_with_no_payment_is_taxed_in_full(self) -> None:
    r = calc([car()])
    assert r["benefitValues"] == CAR
    assert r["taxableIncome"] == 54664
    assert r["avgifterBasis"] == 54664
    assert r["taxWithheld"] == 12500

  def test_payment_equal_to_the_benefit_no_taxable_benefit_arises(self) -> None:
    r = calc([car(), payment(-CAR)])
    assert r["grossSalary"] == SALARY
    assert r["benefitValues"] == 0
    assert r["taxableIncome"] == SALARY
    # Looked up on 48 000, not on 54 664.
    assert r["taxWithheld"] == 10050
    assert r["avgifterBasis"] == SALARY
    assert r["avgifterAmount"] == round_ore_double(SALARY * 0.3142)
    assert r["netDeductions"] == CAR
    assert r["netSalary"] == 31286

  def test_partial_payment_taxable_benefit_is_benefit_minus_payment(self) -> None:
    r = calc([car(), payment(-2000)])
    assert r["benefitValues"] == 4664
    assert r["taxableIncome"] == 52664
    assert r["avgifterBasis"] == 52664
    assert r["taxWithheld"] == 12500
    assert r["netDeductions"] == 2000
    assert r["netSalary"] == SALARY - 12500 - 2000

  def test_over_payment_taxable_benefit_floors_at_0_the_whole_payment_still_leaves_net_pay(self) -> None:
    r = calc([car(), payment(-8000)])
    assert r["benefitValues"] == 0
    assert r["taxableIncome"] == SALARY
    assert r["avgifterBasis"] == SALARY
    assert r["taxWithheld"] == 10050
    assert r["netDeductions"] == 8000
    assert r["netSalary"] == SALARY - 10050 - 8000

  def test_a_payment_with_no_benefit_on_the_payslip_stays_a_plain_net_deduction(self) -> None:
    r = calc([payment(-4968)])
    assert r["benefitValues"] == 0
    assert r["taxableIncome"] == SALARY
    assert r["netSalary"] == SALARY - 10050 - 4968

  def test_explains_the_reduction_on_the_payslip_breakdown_and_only_when_there_is_one(self) -> None:
    label = "Förmånsvärde efter den anställdes betalning"
    reduced = calc([car(), payment(-CAR)])
    step = next((s for s in reduced["steps"] if s["label"] == label), None)
    assert step is not None
    assert step["output"] == 0
    assert matches(step["input"], {"benefit_values": CAR, "employee_payment": CAR, "reduction": CAR})
    plain = calc([car()])
    assert not any(s["label"] == label for s in plain["steps"])

  def test_is_idempotent(self) -> None:
    lines = [car(), payment(-CAR)]
    assert calc(lines) == calc(lines)

  def test_refuses_a_payment_on_a_payslip_with_several_benefit_types_instead_of_guessing(self) -> None:
    with pytest.raises(ValueError, match=r"flera förmånstyper \(bilförmån, kostförmån\)"):
      calc([car(), meals(2480), payment(-2480)])

  def test_the_pre_fix_workaround_same_amount_bruttoloneavdrag_now_under_taxes(self) -> None:
    r = calc([car(), payment(-CAR), gross_deduction(-CAR)])
    assert r["taxableIncome"] == 41336
    assert r["taxWithheld"] == 8000


class TestResolveTaxableBenefits:
  def test_reduces_the_one_benefit_type_per_type(self) -> None:
    b = benefits_of([car(), payment(-2000)])
    assert b.gross_by_type == {"benefit_car": CAR}
    assert b.taxable_by_type == {"benefit_car": 4664}
    assert has(b, gross_total=CAR, paid=2000, reduction=2000, taxable_total=4664)

  def test_sums_several_lines_of_the_same_type_and_several_payments(self) -> None:
    b = benefits_of([car(4000), car(2664), payment(-3000), payment(-664)])
    assert b.taxable_by_type == {"benefit_car": 3000}
    assert has(b, paid=3664, reduction=3664, taxable_total=3000)

  def test_caps_the_reduction_at_the_benefit(self) -> None:
    b = benefits_of([car(), payment(-8000)])
    assert b.taxable_by_type == {"benefit_car": 0}
    assert has(b, paid=8000, reduction=CAR, taxable_total=0)

  def test_several_benefit_types_without_a_payment_are_untouched(self) -> None:
    b = benefits_of([car(), meals(2480)])
    assert b.taxable_by_type == {"benefit_car": CAR, "benefit_meals": 2480}
    assert has(b, reduction=0, taxable_total=9144)

  def test_a_positive_payment_row_is_a_repayment_to_the_employee_and_lowers_nothing(self) -> None:
    assert has(benefits_of([car(), payment(500)]), paid=0, reduction=0, taxable_total=CAR)

  def test_without_a_payment_the_total_is_the_historical_engine_total_for_awkward_ore_sums(self) -> None:
    # Expected values built from integer öre, so this leans on neither rounding helper.
    cases = [[670.17, 670.17, 670.17], [0.1, 0.2], [1005.55, 0.45], [19.99, 0.01, 4664.5], [3332.33, 3331.67]]
    for amounts in cases:
      ore = sum(js_math_round(a * 100) for a in amounts)
      b = benefits_of([car(a) for a in amounts])
      assert b.gross_total == ore / 100, amounts
      assert b.taxable_total == ore / 100, amounts

  def test_keeps_ore_exact(self) -> None:
    assert has(benefits_of([car(670.17), payment(-670.17)]), reduction=670.17, taxable_total=0)

  def test_refuses_several_benefit_types_with_a_payment_naming_them(self) -> None:
    result = resolve_taxable_benefits(bl([car(), meals(2480), payment(-100)]))
    assert result.ok is False
    assert "bilförmån, kostförmån" in (result.error or "")
    assert "Ange på avdragsraden vilken förmån den betalar" in (result.error or "")


class TestAPaymentThatNamesItsBenefit:
  """resolve_taxable_benefits with benefit_type on the payment row (crm#1492)."""

  REPORTED = (car(13713.75), other(281), payment(-13713.75, "car"))

  def test_the_reported_case_reduces_only_the_car(self) -> None:
    b = benefits_of(list(self.REPORTED))
    assert b.taxable_by_type == {"benefit_car": 0, "benefit_other": 281}
    assert has(b, gross_total=13994.75, paid=13713.75, reduction=13713.75, taxable_total=281, reduced_types=["benefit_car"])

  def test_reduces_its_own_type_even_when_it_is_the_smaller_one_capped_at_it(self) -> None:
    b = benefits_of([car(), meals(2480), payment(-3000, "meals")])
    assert b.taxable_by_type == {"benefit_car": CAR, "benefit_meals": 0}
    assert has(b, paid=3000, reduction=2480, taxable_total=CAR)

  def test_two_named_payments_reduce_two_types(self) -> None:
    b = benefits_of([car(), meals(2480), payment(-2000, "car"), payment(-480, "meals")])
    assert b.taxable_by_type == {"benefit_car": 4664, "benefit_meals": 2000}
    assert has(b, reduced_types=["benefit_car", "benefit_meals"], reduction=2480, taxable_total=6664)

  def test_a_named_benefit_that_is_not_on_the_payslip_lowers_nothing(self) -> None:
    b = benefits_of([meals(2480), payment(-CAR, "car")])
    assert b.taxable_by_type == {"benefit_meals": 2480}
    assert has(b, paid=CAR, reduction=0, taxable_total=2480, reduced_types=[])

  def test_still_refuses_an_unnamed_payment_next_to_several_types_even_beside_a_named_one(self) -> None:
    assert resolve_taxable_benefits(bl([car(), meals(2480), payment(-2000, "car"), payment(-100)])).ok is False

  def test_an_unnamed_payment_with_one_benefit_type_behaves_exactly_as_before(self) -> None:
    assert benefits_of([car(), payment(-2000)]) == benefits_of([car(), payment(-2000, "car")])

  def test_the_engine_taxes_the_reported_case_on_salary_plus_the_unpaid_benefit_only(self) -> None:
    r = calc(list(self.REPORTED))
    assert r["benefitValues"] == 281
    assert r["taxableIncome"] == SALARY + 281


def find(lines: list[Line]) -> list[BenefitLine]:
  return find_double_benefit_adjustments(bl(lines), benefits_of(lines))


class TestFindDoubleBenefitAdjustments:
  def test_flags_the_exact_prod_shape(self) -> None:
    workaround = gross_deduction(-CAR)
    assert find([car(), payment(-CAR), workaround]) == [workaround.benefit_line]

  def test_no_warning_without_such_a_line(self) -> None:
    assert find([car(), payment(-CAR)]) == []

  def test_no_warning_for_a_bruttoloneavdrag_of_another_amount(self) -> None:
    assert find([car(), payment(-CAR), gross_deduction(-5000)]) == []

  def test_an_ore_apart_is_not_a_match(self) -> None:
    assert find([car(), payment(-CAR), gross_deduction(-6664.01)]) == []

  def test_no_warning_when_the_payment_reduces_nothing(self) -> None:
    assert find([payment(-CAR), gross_deduction(-CAR)]) == []

  def test_matches_each_payment_row_not_only_the_total(self) -> None:
    a = gross_deduction(-3000)
    b = gross_deduction(-3664)
    assert find([car(), payment(-3000), payment(-3664), a, b]) == [a.benefit_line, b.benefit_line]

  def test_a_pension_bruttoloneavdrag_of_the_same_amount_is_flagged_too(self) -> None:
    pension = gross_deduction(-CAR, "gross_deduction_pension")
    assert find([car(), payment(-CAR), pension]) == [pension.benefit_line]

  def test_derived_absence_rows_carry_is_gross_deduction_but_are_never_flagged(self) -> None:
    assert find([car(), payment(-CAR), gross_deduction(-CAR, "vab")]) == []


# The prod shape: the salary is hand-entered, the car comes from the benefit register, and BOTH deductions come from
# employee_recurring_lines, so the pair returns in every new run until the customer removes the recurring row.
STORED: list[dict[str, Any]] = [
  {"item_type": "monthly_salary", "amount": 48000, "description": "Grundlön"},
  # Stale derived rows from the previous calculation: replaced, never read.
  {"item_type": "benefit_car", "amount": 6664, "description": "Bilförmån", "source_benefit_id": "b-1"},
  {"item_type": "gross_deduction_other", "amount": -6664, "description": "gammal", "source_recurring_line_id": "r-0"},
]
RECURRING: list[dict[str, Any]] = [
  {"item_type": "net_deduction_benefit_payment", "amount": -6664, "description": "Nettolöneavdrag bil"},
  {"item_type": "gross_deduction_other", "amount": -6664, "description": "Bilförmån justering vid nettolöneavdrag"},
]


def car_line() -> BenefitLine:
  return BenefitLine(item_type="benefit_car", amount=6664, description="Bilförmån", from_recurring_line=False)


class TestTheRunLevelWarning:
  def test_names_the_employee_and_the_row_and_says_it_is_removed_under_aterkommande_lonerader(self) -> None:
    lines = [*collect_described_lines(STORED, RECURRING), car_line()]
    entries = describe_double_benefit_adjustments("Anna Andersson", lines, benefits_of(lines))
    assert entries == [
      'Anna Andersson: bruttolöneavdraget "Bilförmån justering vid nettolöneavdrag" (6\u00a0664\u00a0kr) '
      + "tas bort under Återkommande lönerader på den anställde"
    ]
    warning = double_benefit_adjustment_warning(entries)
    assert warning is not None
    assert "sätts nu ned automatiskt" in warning
    assert "för låga" in warning
    assert "om den inte är ett verkligt bruttolöneavdrag" in warning

  def test_skips_stored_rows_that_carry_a_register_back_link(self) -> None:
    lines = collect_described_lines(STORED, RECURRING)
    assert [li.description for li in lines] == ["Grundlön", "Nettolöneavdrag bil", "Bilförmån justering vid nettolöneavdrag"]

  def test_a_hand_entered_workaround_row_is_removed_on_the_payslip_instead(self) -> None:
    lines = [
      *collect_described_lines([*STORED, {"item_type": "gross_deduction_other", "amount": -6664, "description": "Justering"}], [RECURRING[0]]),
      car_line(),
    ]
    entries = describe_double_benefit_adjustments("Anna Andersson", lines, benefits_of(lines))
    assert len(entries) == 1
    assert '"Justering"' in entries[0]
    assert "tas bort på lönebeskedet" in entries[0]

  def test_no_suspect_row_no_warning(self) -> None:
    lines = [*collect_described_lines(STORED, [RECURRING[0]]), car_line()]
    entries = describe_double_benefit_adjustments("Anna Andersson", lines, benefits_of(lines))
    assert entries == []
    assert double_benefit_adjustment_warning(entries) is None


class TestTheRefusalReachesTheUserAsWritten:
  """The client renders VALIDATION_ERROR issues only as {message} objects and cuts them at 500 characters."""

  def test_renders_in_full_through_get_error_message_even_with_every_benefit_type_and_a_long_name(self) -> None:
    all_six = [
      BenefitLine("benefit_car", 1),
      BenefitLine("benefit_housing", 1),
      BenefitLine("benefit_meals", 1),
      BenefitLine("benefit_wellness", 1),
      BenefitLine("benefit_bike", 1),
      BenefitLine("benefit_other", 1),
      BenefitLine("net_deduction_benefit_payment", -1),
    ]
    result = resolve_taxable_benefits(all_six)
    assert result.ok is False
    assert result.error is not None
    name = "Anna-Karin Margareta von Andersson-Lindqvist"
    details = benefit_payment_refusal_details(name, result.error)
    shown = get_error_message({"error": {"code": "VALIDATION_ERROR", "message": "x", "details": details}}, context="salary", status_code=400)
    assert shown == f"{name}: {result.error}"
    assert isinstance(shown, str)
    assert len(shown) <= 500
    assert "ta bort avdraget" in shown


BASE = {"who": "Anställd 7", "period_year": 2026, "period_month": 9}


class TestStaleBenefitTotalRefusal:
  """One rule for the AGI and the KU."""

  def test_refuses_when_the_stored_formansvarde_is_the_unreduced_one(self) -> None:
    refusal = stale_benefit_total_refusal(**BASE, document="kontrolluppgiften", stored_benefit_values=CAR, benefits=benefits_of([car(), payment(-CAR)]))
    assert refusal is not None
    assert "Anställd 7, 2026-09" in refusal
    assert "Räkna om lönekörningen (Tillbaka till utkast)" in refusal
    assert "korrigera den (Korrigera lönekörning)" in refusal
    assert "innan kontrolluppgiften skapas" in refusal

  def test_names_the_other_document_for_the_agi(self) -> None:
    refusal = stale_benefit_total_refusal(**BASE, document="arbetsgivardeklarationen", stored_benefit_values=CAR, benefits=benefits_of([car(), payment(-CAR)]))
    assert refusal is not None
    assert "innan arbetsgivardeklarationen skapas" in refusal

  def test_passes_a_payslip_the_fixed_engine_calculated(self) -> None:
    assert stale_benefit_total_refusal(**BASE, document="kontrolluppgiften", stored_benefit_values=0, benefits=benefits_of([car(), payment(-CAR)])) is None
    assert stale_benefit_total_refusal(**BASE, document="kontrolluppgiften", stored_benefit_values=4664, benefits=benefits_of([car(), payment(-2000)])) is None

  def test_never_touches_a_payslip_without_a_reduction(self) -> None:
    assert stale_benefit_total_refusal(**BASE, document="kontrolluppgiften", stored_benefit_values=1, benefits=benefits_of([car()])) is None

  def test_compares_in_whole_ore_so_float_noise_is_not_a_mismatch(self) -> None:
    assert (
      stale_benefit_total_refusal(**BASE, document="kontrolluppgiften", stored_benefit_values=0.1 + 0.2, benefits=benefits_of([car(670.47), payment(-670.17)]))
      is None
    )
