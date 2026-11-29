"""Port of src/lib/salary/__tests__/agi-generate-declaration.test.ts (25 cases): generate_agi_declaration's data layer.
The redovisningsperiod follows the payout month, an F-skatt payee reaches the AGI as FK131 only (#315), avgifter
overrides on an F-skatt row are ignored, amounts are whole kronor with öre dropped and FK487 is computed per sats on
the filed underlag, utlägg never reach the IU, sjuklön never reaches the HU, växa-stöd never reaches the IU, and an
employee payment for a benefit reduces the declared förmånsvärde.

The TS queued each supabase read; here the run, company, settings, profile, roster and line items are rows, and the
generator runs for real. decryptPersonnummer was mocked: the XML generator's decrypt is faked the same way.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import structlog
from api.models.user import User
from api.money import round_ore_double
from api.salary.agi import xml_generator
from api.salary.agi.generate_declaration import AgiDeclarationResult, generate_agi_declaration
from api.tests.salary.conftest import insert_employee, insert_line_item, insert_row, insert_run, insert_run_employee
from api.tests.salary.test_run_agi_xml_route import employer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PNR = {"emp1_encrypted": "199001011234", "emp2_encrypted": "198506159876"}


@pytest.fixture(autouse=True)
def _decrypt(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(xml_generator, "decrypt_personnummer", lambda encrypted: PNR.get(encrypted, "000000000000"))


REGULAR: dict[str, Any] = {
  "monthly_salary": 40000,
  "gross_salary": 40000,
  "tax_withheld": 12000,
  "avgifter_basis": 40000,
  "avgifter_amount": 12568,
  "avgifter_rate": Decimal("0.3142"),
  "avgifter_category": "standard",
}
REGULAR_EMPLOYEE: dict[str, Any] = {"raw_personnummer": "emp1_encrypted", "specification_number": 1, "f_skatt_status": "a_skatt"}

# The calculation engine's output for f_skatt: no underlag for avgifter, no tax withheld, the paid amount on gross.
F_SKATT: dict[str, Any] = {
  "monthly_salary": 0,
  "gross_salary": 15000,
  "tax_withheld": 0,
  "avgifter_basis": 0,
  "avgifter_amount": 0,
  "avgifter_rate": Decimal("0.3142"),
  "avgifter_category": "standard",
}
F_SKATT_EMPLOYEE: dict[str, Any] = {"raw_personnummer": "emp2_encrypted", "specification_number": 2, "f_skatt_status": "f_skatt"}
EMP2: dict[str, Any] = {"raw_personnummer": "emp2_encrypted", "specification_number": 2, "f_skatt_status": "a_skatt"}


class Roster:
  """A run of the test company with its roster, and the generator over it."""

  def __init__(self, session: AsyncSession, user: User, company: UUID) -> None:
    self.session, self.user, self.company = session, user, company
    self.employees: dict[int, UUID] = {}

  async def run(self, *, period_month: int = 6, payment_date: str = "2026-06-25", **values: Any) -> UUID:
    await employer(self.session, self.user, self.company)
    self.run_id = await insert_run(
      self.session, self.company, self.user.id, period_month=period_month, payment_date=payment_date, status="approved", total_gross=55000, **values
    )
    return self.run_id

  async def add(self, employee: dict[str, Any], calc: dict[str, Any], lines: list[dict[str, Any]] | None = None) -> UUID:
    spec = employee["specification_number"]
    eid = self.employees.get(spec)
    if eid is None:
      eid = await insert_employee(self.session, self.company, self.user.id, **{**employee, "personnummer": f"19900101{spec:04d}"})
      self.employees[spec] = eid
    if any(calc.get(k) is not None for k in ("avgifter_basis_override", "avgifter_amount_override")):
      # The table requires a reason next to an override (the review flow's advanced mode asks for one).
      calc = {**calc, "override_reason": "FoU-avdrag"}
    sre = await insert_run_employee(self.session, self.company, self.run_id, eid, **calc)
    for i, line in enumerate(lines or []):
      await insert_line_item(self.session, self.company, sre, description=line["item_type"], sort_order=i, **line)
    return sre

  async def generate(self) -> AgiDeclarationResult:
    return await generate_agi_declaration(
      self.session,
      company_id=self.company,
      user_id=self.user.id,
      user_email="anna@test.se",
      salary_run_id=str(self.run_id),
      log=structlog.get_logger(),
      request_id="req-1",
    )


@pytest.fixture
def roster(session: AsyncSession, user: User, company: UUID) -> Roster:
  return Roster(session, user, company)


def iu_block_for(xml: str, personnummer: str) -> str:
  block = next((b for b in xml.split("<gem:IU>")[1:] if personnummer in b), None)
  assert block is not None, f"IU for {personnummer} should exist"
  return block


async def declaration(session: AsyncSession, company: UUID) -> dict[str, Any]:
  return dict((await session.execute(text("SELECT * FROM agi_declarations WHERE company_id = :c"), {"c": company})).mappings().one())


async def other_declaration(session: AsyncSession, user: User, company: UUID, run_id: UUID, *, year: int = 2026, month: int = 9) -> UUID:
  return await insert_row(
    session,
    "agi_declarations",
    {
      "company_id": company,
      "user_id": user.id,
      "period_year": year,
      "period_month": month,
      "xml_content": "<x/>",
      "individuppgifter": "[]",
      "salary_run_id": run_id,
    },
  )


class TestRedovisningsperiodFollowsThePayoutMonth:
  async def test_declares_an_august_run_paid_in_september_under_202609(self, roster: Roster, session: AsyncSession, company: UUID) -> None:
    run_id = await roster.run(period_month=8, payment_date="2026-09-25")
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    result = await roster.generate()
    assert result.ok is True
    assert (result.period_year, result.period_month) == (2026, 9)
    assert '<gem:RedovisningsPeriod faltkod="006">202609</gem:RedovisningsPeriod>' in result.xml
    stored = await declaration(session, company)
    assert (stored["period_year"], stored["period_month"], stored["salary_run_id"]) == (2026, 9, run_id)

  async def test_refuses_to_overwrite_another_live_run_declared_for_the_same_payout_month(
    self, roster: Roster, session: AsyncSession, user: User, company: UUID
  ) -> None:
    other = await insert_run(session, company, user.id, period_month=9, payment_date="2026-09-25", status="booked")
    await other_declaration(session, user, company, other)
    await roster.run(period_month=8, payment_date="2026-09-25")
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    result = await roster.generate()
    assert result.ok is False
    assert result.code == "AGI_PERIOD_CONFLICT"
    assert {"period": "2026-09", "other_salary_run_id": str(other)}.items() <= result.details.items()
    stored = await declaration(session, company)
    assert (stored["salary_run_id"], stored["xml_content"]) == (other, "<x/>")

  async def test_still_treats_a_corrected_runs_declaration_as_the_one_to_replace(
    self, roster: Roster, session: AsyncSession, user: User, company: UUID
  ) -> None:
    original = await insert_run(session, company, user.id, period_month=8, payment_date="2026-09-25", status="corrected")
    await other_declaration(session, user, company, original)
    run_id = await roster.run(period_month=8, payment_date="2026-09-25", is_correction=True, corrects_run_id=original)
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    result = await roster.generate()
    assert result.ok is True
    assert result.is_correction is True
    stored = await declaration(session, company)
    assert (stored["is_correction"], stored["salary_run_id"]) == (True, run_id)


class TestFSkattPayee:
  async def test_reports_f_skatt_cash_on_fk131_only_in_a_mixed_roster(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    await roster.add(F_SKATT_EMPLOYEE, F_SKATT)
    result = await roster.generate()
    assert result.ok is True
    assert result.employee_count == 2
    iu = iu_block_for(result.xml, "198506159876")
    assert '<gem:KontantErsattningEjUlagSA faltkod="131">15000</gem:KontantErsattningEjUlagSA>' in iu
    assert 'faltkod="011"' not in iu
    assert 'faltkod="001"' not in iu

  async def test_leaves_the_regular_employee_iu_unchanged(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    await roster.add(F_SKATT_EMPLOYEE, F_SKATT)
    result = await roster.generate()
    iu = iu_block_for(result.xml, "199001011234")
    assert '<gem:KontantErsattningUlagAG faltkod="011">40000</gem:KontantErsattningUlagAG>' in iu
    assert '<gem:AvdrPrelSkatt faltkod="001">12000</gem:AvdrPrelSkatt>' in iu
    assert 'faltkod="131"' not in iu

  async def test_excludes_the_f_skatt_payment_from_fk487_and_the_avgifter_totals(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    await roster.add(F_SKATT_EMPLOYEE, F_SKATT)
    result = await roster.generate()
    assert (result.totals["totalAvgifterBasis"], result.totals["totalAvgifterAmount"]) == (40000, 12568)
    assert '<gem:SummaArbAvgSlf faltkod="487">12568</gem:SummaArbAvgSlf>' in result.xml
    assert '<gem:SummaSkatteavdr faltkod="497">12000</gem:SummaSkatteavdr>' in result.xml

  async def test_keeps_an_f_skatt_only_roster_as_a_real_iu_declaration(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(F_SKATT_EMPLOYEE, F_SKATT)
    result = await roster.generate()
    assert result.employee_count == 1
    assert '<gem:KontantErsattningEjUlagSA faltkod="131">15000</gem:KontantErsattningEjUlagSA>' in result.xml
    assert 'faltkod="011"' not in result.xml


class TestAvgifterOverridesOnAnFSkattRow:
  async def test_excludes_f_skatt_overrides_while_regular_overrides_still_apply(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, {**REGULAR, "avgifter_basis_override": 30000, "avgifter_amount_override": 9426})
    await roster.add(F_SKATT_EMPLOYEE, {**F_SKATT, "avgifter_basis_override": 15000, "avgifter_amount_override": 4713})
    result = await roster.generate()
    assert result.ok is True
    assert (result.totals["totalAvgifterBasis"], result.totals["totalAvgifterAmount"]) == (30000, 9426)
    assert result.totals["avgifterByCategory"] == {"standard": {"basis": 30000, "amount": 9426}}
    assert '<gem:SummaArbAvgSlf faltkod="487">9426</gem:SummaArbAvgSlf>' in result.xml
    iu = iu_block_for(result.xml, "198506159876")
    assert '<gem:KontantErsattningEjUlagSA faltkod="131">15000</gem:KontantErsattningEjUlagSA>' in iu
    assert 'faltkod="011"' not in iu


ORE_1: dict[str, Any] = {
  **REGULAR,
  "gross_salary": Decimal("51158"),
  "tax_withheld": Decimal("12268.6"),
  "avgifter_basis": Decimal("51158"),
  "avgifter_amount": Decimal("16073.84"),
}
ORE_2: dict[str, Any] = {
  **REGULAR,
  "gross_salary": Decimal("10000.9"),
  "tax_withheld": Decimal("4000.6"),
  "avgifter_basis": Decimal("10000.9"),
  "avgifter_amount": Decimal("3141.93"),
}


class TestWholeKronaAmounts:
  async def test_declares_fk497_as_the_sum_of_per_iu_truncated_taxes(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, ORE_1)
    await roster.add(EMP2, ORE_2)
    result = await roster.generate()
    assert '<gem:AvdrPrelSkatt faltkod="001">12268</gem:AvdrPrelSkatt>' in iu_block_for(result.xml, "199001011234")
    assert '<gem:AvdrPrelSkatt faltkod="001">4000</gem:AvdrPrelSkatt>' in iu_block_for(result.xml, "198506159876")
    assert result.totals["totalTax"] == 16268
    assert '<gem:SummaSkatteavdr faltkod="497">16268</gem:SummaSkatteavdr>' in result.xml

  async def test_declares_fk487_and_the_per_iu_underlag_in_whole_kronor(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, ORE_1)
    await roster.add(EMP2, ORE_2)
    result = await roster.generate()
    assert '<gem:KontantErsattningUlagAG faltkod="011">10000</gem:KontantErsattningUlagAG>' in iu_block_for(result.xml, "198506159876")
    # trunc((51 158 + 10 000) x 31,42 %) = trunc(19 215,84) = 19 215.
    assert (result.totals["totalAvgifterBasis"], result.totals["totalAvgifterAmount"]) == (61158, 19215)
    assert '<gem:SummaArbAvgSlf faltkod="487">19215</gem:SummaArbAvgSlf>' in result.xml

  async def test_computes_fk487_per_sats_on_summed_underlag(self, roster: Roster) -> None:
    await roster.run()
    same = {"gross_salary": Decimal("30000.99"), "avgifter_basis": Decimal("30000.99"), "avgifter_amount": Decimal("9426.51"), "tax_withheld": 9000}
    await roster.add(REGULAR_EMPLOYEE, {**ORE_1, **same})
    await roster.add(EMP2, {**ORE_2, **same})
    result = await roster.generate()
    assert (result.totals["totalAvgifterBasis"], result.totals["totalAvgifterAmount"]) == (60000, 18852)
    assert '<gem:SummaArbAvgSlf faltkod="487">18852</gem:SummaArbAvgSlf>' in result.xml
    assert result.totals["avgifterByCategory"] == {"standard": {"basis": 60000, "amount": 18852}}

  async def test_keeps_colleagues_skv_exact_when_one_employee_carries_an_amount_override(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, {**ORE_1, "avgifter_amount_override": 7855})
    await roster.add(EMP2, {**ORE_2, "gross_salary": Decimal("30000.99"), "avgifter_basis": Decimal("30000.99"), "avgifter_amount": Decimal("9426.51")})
    result = await roster.generate()
    assert result.totals["totalAvgifterAmount"] == 7855 + 9426
    assert f'<gem:SummaArbAvgSlf faltkod="487">{7855 + 9426}</gem:SummaArbAvgSlf>' in result.xml
    assert sum(c["amount"] for c in result.totals["avgifterByCategory"].values()) == result.totals["totalAvgifterAmount"]

  async def test_a_basis_only_override_is_inert_on_fk487_and_the_stored_totals(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, {**ORE_1, "avgifter_basis_override": 40000, "avgifter_amount_override": None})
    result = await roster.generate()
    assert '<gem:KontantErsattningUlagAG faltkod="011">51158</gem:KontantErsattningUlagAG>' in iu_block_for(result.xml, "199001011234")
    assert (result.totals["totalAvgifterBasis"], result.totals["totalAvgifterAmount"]) == (51158, 16073)
    assert '<gem:SummaArbAvgSlf faltkod="487">16073</gem:SummaArbAvgSlf>' in result.xml


class TestUtlaggRepaidWithTheSalary:
  async def test_excludes_an_expense_reimbursement_line_from_every_iu_field(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(
      REGULAR_EMPLOYEE,
      REGULAR,
      [
        {"item_type": "monthly_salary", "amount": 40000, "is_taxable": True, "is_avgift_basis": True},
        {"item_type": "expense_reimbursement", "amount": Decimal("1234.5"), "is_taxable": False, "is_avgift_basis": False},
      ],
    )
    result = await roster.generate()
    assert result.ok is True
    iu = iu_block_for(result.xml, "199001011234")
    assert '<gem:KontantErsattningUlagAG faltkod="011">40000</gem:KontantErsattningUlagAG>' in iu
    assert '<gem:AvdrPrelSkatt faltkod="001">12000</gem:AvdrPrelSkatt>' in iu
    assert "41234" not in iu
    assert "41235" not in iu
    for code in ("012", "013", "015", "018"):
      assert f'faltkod="{code}"' not in iu
    assert 'faltkod="487">12568<' in result.xml


class TestSjuklonNeverReachesTheHu:
  async def test_omits_fk499_for_a_run_with_sjuklon_days_and_a_karensavdrag(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(
      REGULAR_EMPLOYEE,
      REGULAR,
      [
        {"item_type": "monthly_salary", "amount": 40000, "is_taxable": True, "is_avgift_basis": True},
        {"item_type": "sick_karens", "amount": -1523, "quantity": 1, "is_taxable": True, "is_avgift_basis": True},
        {"item_type": "sick_day2_14", "amount": Decimal("-1904.76"), "quantity": 5, "is_taxable": True, "is_avgift_basis": True},
      ],
    )
    result = await roster.generate()
    assert result.ok is True
    assert 'faltkod="499"' not in result.xml
    assert "TotalSjuklonekostnad" not in result.xml
    assert "totalSjuklonekostnad" not in result.totals
    assert 'faltkod="497">12000<' in result.xml
    assert 'faltkod="487">12568<' in result.xml


VAXA_EMPLOYEE: dict[str, Any] = {**REGULAR_EMPLOYEE, "vaxa_stod_eligible": True}


class TestVaxaStodNeverReachesTheIu:
  async def test_declares_an_eligible_employee_in_202609_with_full_avgifter(self, roster: Roster) -> None:
    await roster.run(period_month=8, payment_date="2026-09-25")
    await roster.add(VAXA_EMPLOYEE, REGULAR)
    result = await roster.generate()
    assert result.ok is True
    assert '<gem:RedovisningsPeriod faltkod="006">202609</gem:RedovisningsPeriod>' in result.xml
    for absent in ('faltkod="062"', 'faltkod="063"', "ForstaAnstalld", "VaxaStod"):
      assert absent not in result.xml
    assert 'faltkod="487">12568<' in result.xml

  async def test_no_longer_refuses_an_eligible_employee_on_the_youth_rate(self, roster: Roster) -> None:
    await roster.run(period_month=8, payment_date="2026-09-25")
    youth = {
      **REGULAR,
      "monthly_salary": 20000,
      "gross_salary": 20000,
      "tax_withheld": 4000,
      "avgifter_basis": 20000,
      "avgifter_amount": 4162,
      "avgifter_rate": Decimal("0.2081"),
      "avgifter_category": "youth",
    }
    await roster.add(VAXA_EMPLOYEE, youth)
    result = await roster.generate()
    assert result.ok is True
    assert 'faltkod="063"' not in result.xml
    assert result.totals["avgifterByCategory"]["youth"] == {"basis": 20000, "amount": 4162}

  async def test_refuses_a_row_calculated_at_the_old_reduced_vaxa_stod_sats(self, roster: Roster) -> None:
    await roster.run(period_month=8, payment_date="2026-09-25")
    await roster.add(VAXA_EMPLOYEE, {**REGULAR, "avgifter_amount": Decimal("5144.5"), "avgifter_rate": Decimal("0.1021"), "avgifter_category": "vaxa_stod"})
    result = await roster.generate()
    assert result.ok is False
    assert result.code == "AGI_INCOMPLETE_DATA"
    assert result.details["missing_fields"] == ["avgifter_category"]
    assert "Räkna om lönekörningen" in result.details["message"]
    assert "Lag 2025:1334" in result.details["message"]


CAR: dict[str, Any] = {"item_type": "benefit_car", "amount": 6664}


def payment(amount: float) -> dict[str, Any]:
  return {"item_type": "net_deduction_benefit_payment", "amount": amount, "is_net_deduction": True}


def benefit_row(benefit_values: float) -> dict[str, Any]:
  """A row as the fixed engine stores it: benefit_values is the REDUCED value."""
  return {
    **REGULAR,
    "monthly_salary": 48000,
    "gross_salary": 48000,
    "benefit_values": benefit_values,
    "avgifter_basis": 48000 + benefit_values,
    "avgifter_amount": Decimal(repr(round_ore_double((48000 + benefit_values) * 0.3142))),
  }


def benefit_lines(*lines: dict[str, Any]) -> list[dict[str, Any]]:
  return [{"item_type": "monthly_salary", "amount": 48000}, *lines]


class TestBenefitPaymentReducesTheDeclaredFormansvarde:
  async def test_no_payment_fk013_carries_the_whole_benefit(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, benefit_row(6664), benefit_lines(CAR))
    result = await roster.generate()
    assert result.ok is True
    assert '<gem:SkatteplBilformanUlagAG faltkod="013">6664</gem:SkatteplBilformanUlagAG>' in iu_block_for(result.xml, "199001011234")

  async def test_a_payment_equal_to_the_benefit_leaves_no_fk013(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, benefit_row(0), benefit_lines(CAR, payment(-6664)))
    result = await roster.generate()
    assert result.ok is True
    iu = iu_block_for(result.xml, "199001011234")
    assert 'faltkod="013"' not in iu
    assert '<gem:KontantErsattningUlagAG faltkod="011">48000</gem:KontantErsattningUlagAG>' in iu

  async def test_a_partial_payment_declares_benefit_minus_payment(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, benefit_row(4664), benefit_lines(CAR, payment(-2000)))
    result = await roster.generate()
    assert result.ok is True
    assert '<gem:SkatteplBilformanUlagAG faltkod="013">4664</gem:SkatteplBilformanUlagAG>' in iu_block_for(result.xml, "199001011234")

  async def test_refuses_a_payslip_calculated_before_the_reduction_existed(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, benefit_row(6664), benefit_lines(CAR, payment(-6664)))
    result = await roster.generate()
    assert result.ok is False
    assert result.code == "AGI_INCOMPLETE_DATA"
    message = str(result.details)
    for part in ("Anställd 1, 2026-06", "Räkna om lönekörningen", "Korrigera lönekörning", "arbetsgivardeklarationen"):
      assert part in message

  async def test_a_removed_employee_never_blocks_the_agi_however_stale_or_ambiguous(self, roster: Roster) -> None:
    stale = (benefit_row(6664), benefit_lines(CAR, payment(-6664)))
    ambiguous = (benefit_row(9144), benefit_lines(CAR, {"item_type": "benefit_meals", "amount": 2480}, payment(-2480)))
    # One run per variant (the TS generated each on a fresh mock): June and July.
    for month, (calc, lines) in ((6, stale), (7, ambiguous)):
      await roster.run(period_month=month, payment_date=f"2026-{month:02d}-25")
      await roster.add(REGULAR_EMPLOYEE, {**calc, "removed_from_agi": True}, lines)
      result = await roster.generate()
      assert result.ok is True, result.details
      iu = iu_block_for(result.xml, "199001011234")
      assert '<gem:Borttag faltkod="205">1</gem:Borttag>' in iu
      assert 'faltkod="013"' not in iu

  async def test_still_validates_the_live_employees_next_to_a_removed_one(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, {**benefit_row(6664), "removed_from_agi": True}, benefit_lines(CAR, payment(-6664)))
    await roster.add(EMP2, benefit_row(6664), benefit_lines(CAR, payment(-6664)))
    result = await roster.generate()
    assert result.ok is False
    assert result.code == "AGI_INCOMPLETE_DATA"
    assert "Anställd 2, 2026-06" in str(result.details)

  async def test_refuses_a_payment_on_a_payslip_with_several_benefit_types(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, benefit_row(9144), benefit_lines(CAR, {"item_type": "benefit_meals", "amount": 2480}, payment(-2480)))
    result = await roster.generate()
    assert result.ok is False
    assert result.code == "AGI_INCOMPLETE_DATA"
    assert "flera förmånstyper" in str(result.details)
