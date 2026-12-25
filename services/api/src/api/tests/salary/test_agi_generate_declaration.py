"""Port of src/lib/salary/__tests__/agi-generate-declaration.test.ts at f55bc8614 (111 cases): generate_agi_declaration's
data layer and decide_agi_write. The redovisningsperiod follows the payout month, each payee's pay goes in the field
family of its underlag (FK011, FK125 for F-skatt, FK131 for pay that is no underlag), amounts are whole kronor with öre
dropped and FK487 is computed per sats on the filed underlag, and what a generation may write is decided once: a filed
declaration is never rewritten, unreadable state refuses, and every write compares and sets.

The TS queued each supabase read; here the run, company, settings, profile, roster and line items are rows, and the
generator runs for real. A queued read error is a statement the database refuses, a missed compare-and-set a row that
really moved on. decryptPersonnummer was mocked: the XML generator's decrypt is faked the same way.
"""

import dataclasses
import json
import re
from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import structlog
from api.models.user import User
from api.money import round_ore_double
from api.salary.agi import generate_declaration, xml_generator
from api.salary.agi.generate_declaration import AgiDeclarationResult, decide_agi_write, generate_agi_declaration
from api.salary.declared_avgifter import declared_avgifter_for_run
from api.salary.effective_figures import effective_run_totals
from api.tax import agi_period_runs
from api.tax.agi_period_runs import OtherRunsRead
from api.tests.salary.conftest import insert_employee, insert_line_item, insert_row, insert_run, insert_run_employee, rename_table, row, skip_writes
from api.tests.salary.test_run_agi_xml_route import employer
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PNR = {"emp1_encrypted": "199001011234", "emp2_encrypted": "198506159876", "emp3_encrypted": "197703031234"}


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
EMP3: dict[str, Any] = {"raw_personnummer": "emp3_encrypted", "specification_number": 3, "f_skatt_status": "a_skatt"}
MEALS: dict[str, Any] = {"item_type": "benefit_meals", "amount": 1200}
FK001_ZERO = '<gem:AvdrPrelSkatt faltkod="001">0</gem:AvdrPrelSkatt>'
FK011_40000 = '<gem:KontantErsattningUlagAG faltkod="011">40000</gem:KontantErsattningUlagAG>'
FK125_15000 = '<gem:KontantErsattningUlagEA faltkod="125">15000</gem:KontantErsattningUlagEA>'


def ts(value: str) -> datetime:
  return datetime.fromisoformat(value)


class Roster:
  """A run of the test company with its roster, and the generator over it."""

  def __init__(self, session: AsyncSession, user: User, company: UUID) -> None:
    self.session, self.user, self.company = session, user, company
    self.employees: dict[int, UUID] = {}

  async def run(self, *, period_month: int = 6, payment_date: str = "2026-06-25", status: str = "approved", **values: Any) -> UUID:
    await employer(self.session, self.user, self.company)
    self.run_id = await insert_run(
      self.session, self.company, self.user.id, period_month=period_month, payment_date=payment_date, status=status, total_gross=55000, **values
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
      calc = {"override_reason": "FoU-avdrag", **calc}
    sre = await insert_run_employee(self.session, self.company, self.run_id, eid, **calc)
    for i, line in enumerate(lines or []):
      await insert_line_item(self.session, self.company, sre, **{"description": line["item_type"], "sort_order": i, **line})
    return sre

  async def settings(self, **values: Any) -> None:
    await self.session.execute(
      text(f"UPDATE company_settings SET {', '.join(f'{k} = :{k}' for k in values)} WHERE company_id = :c"), {**values, "c": self.company}
    )

  async def absence(self, spec: int, day: str, *, kind: str = "vab", hours: int = 8, carried_to: UUID | None = None) -> None:
    await insert_row(
      self.session,
      "salary_absence_days",
      {
        "company_id": self.company,
        "employee_id": self.employees[spec],
        "absence_date": date.fromisoformat(day),
        "absence_type": kind,
        "hours": hours,
        "carried_to_run_id": carried_to,
      },
    )

  async def filed_xml(self) -> str:
    """Generate, expecting a declaration: its XML."""
    result = await self.generate()
    assert result.ok is True, (result.code, result.details)
    return result.xml

  async def generate(self, *, write_only_if_changed: bool = False) -> AgiDeclarationResult:
    return await generate_agi_declaration(
      self.session,
      company_id=self.company,
      user_id=self.user.id,
      user_email="anna@test.se",
      salary_run_id=str(self.run_id),
      log=structlog.get_logger(),
      request_id="req-1",
      write_only_if_changed=write_only_if_changed,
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


async def other_declaration(session: AsyncSession, user: User, company: UUID, run_id: UUID, *, year: int = 2026, month: int = 9, **values: Any) -> UUID:
  """The period's agi_declarations row, held by `run_id`."""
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
      **values,
    },
  )


async def written_state(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  """Everything a generation writes: the declarations and the runs' stamps. Unchanged means nothing was written."""
  rows = []
  for sql in (
    "SELECT * FROM agi_declarations WHERE company_id = :c ORDER BY id",
    "SELECT id, agi_generated_at FROM salary_runs WHERE company_id = :c ORDER BY id",
  ):
    rows += [dict(r) for r in (await session.execute(text(sql), {"c": company})).mappings()]
  return rows


def fail_statement(monkeypatch: pytest.MonkeyPatch, matches: Any) -> None:
  """The generator's statements that `matches(sql, params)` fail in the database (a queued read error)."""
  original = generate_declaration.attempt

  async def attempt(session: AsyncSession, sql: str, params: Mapping[str, Any] | None = None) -> Any:
    if matches(sql, params or {}):
      return await original(session, "SELECT 1 / 0", {})
    return await original(session, sql, params or {})

  monkeypatch.setattr(generate_declaration, "attempt", attempt)


def agi_events(emitted: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [e for e in emitted if e["type"] == "agi.generated"]


class TestAStaleRun:
  async def test_declares_nothing_for_a_run_in_review_whose_inputs_moved_after_its_calculation(
    self, roster: Roster, session: AsyncSession, company: UUID
  ) -> None:
    await roster.run(status="review", calculation_params="{}")
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    before = await written_state(session, company)
    result = await roster.generate()
    assert (result.ok, result.code) == (False, "SALARY_RUN_NOT_CALCULATED")
    assert await written_state(session, company) == before

  async def test_declares_an_approved_run_as_it_stands(self, roster: Roster) -> None:
    await roster.run(calculation_params="{}")
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    assert (await roster.generate()).ok is True


class TestKontaktperson:
  async def test_uses_the_tax_contact_when_the_company_has_no_phone(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    await roster.settings(phone=None, tax_contact_name="Kim Kontakt", tax_contact_phone="08-123 45 67", tax_contact_email="skatt@test.se")
    xml = await roster.filed_xml()
    assert "<gem:Namn>Kim Kontakt</gem:Namn>" in xml
    assert "<gem:Telefon>08-123 45 67</gem:Telefon>" in xml
    assert "<gem:Epostadress>skatt@test.se</gem:Epostadress>" in xml

  async def test_prefers_the_tax_contact_over_the_company_contact_details(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    await roster.settings(email="agi@test.se", tax_contact_name="Kim Kontakt", tax_contact_phone="08-123 45 67", tax_contact_email=None)
    xml = await roster.filed_xml()
    assert "<gem:Telefon>08-123 45 67</gem:Telefon>" in xml
    assert "0701234567" not in xml
    assert "<gem:Epostadress>agi@test.se</gem:Epostadress>" in xml

  async def test_still_refuses_when_neither_the_company_nor_the_tax_contact_has_a_phone(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    await roster.settings(phone=None, tax_contact_phone="  ")
    result = await roster.generate()
    assert (result.ok, result.code) == (False, "AGI_INCOMPLETE_DATA")
    assert "telefon" in result.details["missing_fields"]


OWNER = "8003740118"  # a fabricated samordningsnummer


class TestTheIdentityItFilesUnder:
  async def identity(self, roster: Roster, form: str, on_company: str | None, in_settings: str | None) -> AgiDeclarationResult:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    await roster.session.execute(
      text("UPDATE companies SET org_number = :o, entity_type = :f WHERE id = :c"), {"o": on_company, "f": form, "c": roster.company}
    )
    await roster.settings(org_number=in_settings, entity_type=form)
    return await roster.generate()

  @pytest.mark.parametrize(
    ("on_company", "in_settings"), [(OWNER, OWNER), (None, OWNER), (OWNER, None)], ids=["in both copies", "in settings alone", "on the company row alone"]
  )
  async def test_a_sole_trader_files_under_the_birth_century(self, roster: Roster, on_company: str | None, in_settings: str | None) -> None:
    result = await self.identity(roster, "enskild_firma", on_company, in_settings)
    assert result.ok is True, result.details
    assert f"<gem:Organisationsnummer>19{OWNER}</gem:Organisationsnummer>" in result.xml

  async def test_an_aktiebolag_holding_a_personal_number_is_refused_with_the_way_out(self, roster: Roster) -> None:
    stored = f"19{OWNER}"
    result = await self.identity(roster, "aktiebolag", stored, stored)
    assert result.ok is False
    assert "kontakta supporten" in str(result.details)
    assert stored not in str(result)


class TestTheStoredSnapshotHoldsNoPersonnummer:
  async def test_writes_individuppgifter_keyed_by_specifikationsnummer_only(self, roster: Roster, session: AsyncSession, company: UUID) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    await roster.add(F_SKATT_EMPLOYEE, F_SKATT)
    xml = await roster.filed_xml()
    assert "199001011234" in xml
    stored = (await declaration(session, company))["individuppgifter"]
    keys = ["avgifterBasis", "grossSalary", "removed", "specificationNumber", "taxWithheld"]
    assert [sorted(iu) for iu in stored] == [keys, keys]
    assert [iu["specificationNumber"] for iu in stored] == [1, 2]
    # maskPersonnummerInText had nothing to mask: no 10 or 12 digit run.
    assert re.search(r"\d{6,8}[-+]?\d{4}", json.dumps(stored)) is None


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


class TestACorrectionRunStartsItsDeclarationUnfiled:
  async def test_resets_the_filing_state_of_the_originals_filed_row_it_takes_over(
    self, roster: Roster, session: AsyncSession, user: User, company: UUID
  ) -> None:
    original = await insert_run(session, company, user.id, period_month=6, payment_date="2026-06-25", status="corrected")
    agi = await other_declaration(
      session,
      user,
      company,
      original,
      month=6,
      status="submitted",
      submitted_at=ts("2026-07-09T08:30:00+00:00"),
      kvittensnummer="K-1",
      submitted_by=user.id,
      response_data='{"a": 1}',
    )
    run_id = await roster.run(status="booked", is_correction=True, corrects_run_id=original)
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    xml = await roster.filed_xml()
    stored = await declaration(session, company)
    assert stored["id"] == agi
    expected = {"xml_content": xml, "salary_run_id": run_id, "is_correction": True, "status": "generated"}
    assert expected.items() <= stored.items()
    assert [stored[k] for k in ("kvittensnummer", "submitted_at", "submitted_by", "response_data")] == [None] * 4

  async def test_leaves_the_filing_state_alone_when_a_run_regenerates_its_own_declaration(
    self, roster: Roster, session: AsyncSession, user: User, company: UUID
  ) -> None:
    run_id = await roster.run()
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    await other_declaration(session, user, company, run_id, month=6, status="pending_signature", response_data='{"a": 1}')
    xml = await roster.filed_xml()
    stored = await declaration(session, company)
    assert (stored["salary_run_id"], stored["xml_content"], stored["status"], stored["response_data"]) == (run_id, xml, "pending_signature", {"a": 1})


class TestFSkattPayee:
  async def test_reports_f_skatt_cash_on_fk125_only_with_fk001_as_0_in_a_mixed_roster(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    await roster.add(F_SKATT_EMPLOYEE, F_SKATT)
    result = await roster.generate()
    assert result.ok is True
    assert result.employee_count == 2
    iu = iu_block_for(result.xml, "198506159876")
    assert FK125_15000 in iu
    assert 'faltkod="011"' not in iu
    assert 'faltkod="131"' not in iu
    assert FK001_ZERO in iu

  async def test_leaves_the_regular_employee_iu_unchanged(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    await roster.add(F_SKATT_EMPLOYEE, F_SKATT)
    result = await roster.generate()
    iu = iu_block_for(result.xml, "199001011234")
    assert '<gem:KontantErsattningUlagAG faltkod="011">40000</gem:KontantErsattningUlagAG>' in iu
    assert '<gem:AvdrPrelSkatt faltkod="001">12000</gem:AvdrPrelSkatt>' in iu
    assert 'faltkod="131"' not in iu
    assert 'faltkod="125"' not in iu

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
    assert FK125_15000 in result.xml
    assert 'faltkod="011"' not in result.xml


class TestNoTaxWithheldStillFilesFk001:
  """Kontroll S_183 (crm#1265)."""

  NO_PAY: dict[str, Any] = {**REGULAR, "monthly_salary": 0, "gross_salary": 0, "tax_withheld": 0, "avgifter_basis": 0, "avgifter_amount": 0}
  # Paid below the tax table threshold, or jämkad to 0 %.
  ZERO_TAX: dict[str, Any] = {
    **REGULAR,
    "monthly_salary": 9000,
    "gross_salary": 9000,
    "tax_withheld": 0,
    "avgifter_basis": 9000,
    "avgifter_amount": Decimal("2827.8"),
  }

  async def mixed(self, roster: Roster) -> AgiDeclarationResult:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    await roster.add(EMP2, self.ZERO_TAX)
    await roster.add(EMP3, self.NO_PAY)
    result = await roster.generate()
    assert result.ok is True
    return result

  async def test_declares_fk011_and_fk001_0_for_the_employee_with_nothing_withheld(self, roster: Roster) -> None:
    iu = iu_block_for((await self.mixed(roster)).xml, "198506159876")
    assert '<gem:KontantErsattningUlagAG faltkod="011">9000</gem:KontantErsattningUlagAG>' in iu
    assert FK001_ZERO in iu

  async def test_leaves_the_employee_with_withheld_tax_unchanged(self, roster: Roster) -> None:
    result = await self.mixed(roster)
    iu = iu_block_for(result.xml, "199001011234")
    assert FK011_40000 in iu
    assert '<gem:AvdrPrelSkatt faltkod="001">12000</gem:AvdrPrelSkatt>' in iu
    assert '<gem:SummaSkatteavdr faltkod="497">12000</gem:SummaSkatteavdr>' in result.xml

  async def test_still_files_no_iu_for_the_employee_paid_nothing_at_all(self, roster: Roster) -> None:
    result = await self.mixed(roster)
    assert result.employee_count == 2
    assert result.xml.count("<gem:IU>") == 2
    assert "197703031234" not in result.xml

  async def test_keeps_a_roster_of_only_unpaid_employees_a_nolldeklaration(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(EMP3, self.NO_PAY)
    result = await roster.generate()
    assert (result.ok, result.employee_count) == (True, 0)
    assert "<gem:IU>" not in result.xml
    assert 'faltkod="001"' not in result.xml


class TestAvgifterOverridesOnAnFSkattRow:
  async def test_excludes_f_skatt_overrides_while_regular_overrides_still_apply(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, {**REGULAR, "avgifter_amount_override": 9426})
    await roster.add(F_SKATT_EMPLOYEE, {**F_SKATT, "avgifter_basis_override": 15000, "avgifter_amount_override": 4713})
    result = await roster.generate()
    assert result.ok is True
    assert (result.totals["totalAvgifterBasis"], result.totals["totalAvgifterAmount"]) == (40000, 9426)
    assert result.totals["avgifterByCategory"] == {"standard": {"basis": 40000, "amount": 9426}}
    assert '<gem:SummaArbAvgSlf faltkod="487">9426</gem:SummaArbAvgSlf>' in result.xml
    iu = iu_block_for(result.xml, "198506159876")
    assert FK125_15000 in iu
    assert 'faltkod="131"' not in iu
    assert 'faltkod="011"' not in iu


class TestAnAvgiftsunderlagOverrideOf0:
  """Ersättning under 1 000 kr in the year is no underlag (SAL 2 kap. 14 §, crm#1372): FK131/FK132 (TB 1.1.18.2, 5.4)."""

  BENEFIT_ONLY: dict[str, Any] = {
    **REGULAR,
    "monthly_salary": 0,
    "gross_salary": 0,
    "benefit_values": 450,
    "tax_withheld": 135,
    "tax_withheld_override": 0,
    "avgifter_basis": 450,
    "avgifter_amount": Decimal("141.39"),
    "avgifter_basis_override": 0,
    "avgifter_amount_override": 0,
  }
  LINES: list[dict[str, Any]] = [
    {"item_type": "hourly_salary", "amount": 0},
    {"item_type": "traktamente_taxfree", "amount": 600},
    {"item_type": "benefit_meals", "amount": 450, "quantity": 3},
  ]

  async def benefit_only(self, roster: Roster, **changed: Any) -> AgiDeclarationResult:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, {**self.BENEFIT_ONLY, **changed}, self.LINES)
    return await roster.generate()

  async def test_declares_a_kost_only_payslip_in_fk132_with_no_avgift_anywhere(self, roster: Roster, session: AsyncSession) -> None:
    result = await self.benefit_only(roster)
    assert result.ok is True, result.details
    iu = iu_block_for(result.xml, "199001011234")
    assert '<gem:SkatteplOvrigaFormanerEjUlagSA faltkod="132">450</gem:SkatteplOvrigaFormanerEjUlagSA>' in iu
    assert FK001_ZERO in iu
    for code in ("011", "012", "013", "018", "131"):
      assert f'faltkod="{code}"' not in iu
    assert 'faltkod="487"' not in result.xml
    assert 'faltkod="497"' not in result.xml
    assert (result.totals["totalAvgifterAmount"], result.totals["totalAvgifterBasis"]) == (0, 0)
    # The booking and the run page read the same zero.
    stored = dict((await session.execute(text("SELECT * FROM salary_run_employees WHERE salary_run_id = :r"), {"r": roster.run_id})).mappings().one())
    assert declared_avgifter_for_run([stored], {}).total_amount == 0
    assert effective_run_totals([stored]).total_avgifter == 0

  async def test_declares_cash_in_fk131_only_next_to_a_regular_colleague(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    small = {"monthly_salary": 800, "gross_salary": 800, "tax_withheld": 0, "avgifter_basis": 800, "avgifter_amount": Decimal("251.36")}
    await roster.add(EMP3, {**REGULAR, **small, "avgifter_basis_override": 0, "avgifter_amount_override": 0})
    result = await roster.generate()
    assert result.ok is True, result.details
    iu = iu_block_for(result.xml, "197703031234")
    assert '<gem:KontantErsattningEjUlagSA faltkod="131">800</gem:KontantErsattningEjUlagSA>' in iu
    assert 'faltkod="011"' not in iu
    assert FK011_40000 in iu_block_for(result.xml, "199001011234")
    assert result.totals["totalAvgifterBasis"] == 40000
    assert '<gem:SummaArbAvgSlf faltkod="487">12568</gem:SummaArbAvgSlf>' in result.xml

  async def test_refuses_an_underlag_of_0_whose_avgift_is_still_charged(self, roster: Roster) -> None:
    result = await self.benefit_only(roster, avgifter_amount_override=None)
    assert (result.ok, result.code) == (False, "AGI_INCOMPLETE_DATA")
    assert result.details["missing_fields"] == ["avgifter_amount_override"]
    assert "avgiftsunderlaget är justerat till 0 kr" in result.details["message"]

  async def test_accepts_an_underlag_of_0_without_an_amount_override_when_the_computed_avgift_is_0(self, roster: Roster) -> None:
    # Born 1937 or earlier: sats 0, so there is no avgift to contradict.
    result = await self.benefit_only(roster, avgifter_amount=0, avgifter_rate=0, avgifter_category="exempt", avgifter_amount_override=None)
    assert result.ok is True, result.details
    assert 'faltkod="132">450<' in iu_block_for(result.xml, "199001011234")

  async def test_leaves_a_payslip_without_overrides_on_fk012_avgift_included(self, roster: Roster) -> None:
    result = await self.benefit_only(roster, tax_withheld_override=None, avgifter_basis_override=None, avgifter_amount_override=None)
    assert result.ok is True, result.details
    iu = iu_block_for(result.xml, "199001011234")
    assert '<gem:SkatteplOvrigaFormanerUlagAG faltkod="012">450</gem:SkatteplOvrigaFormanerUlagAG>' in iu
    assert 'faltkod="132"' not in iu
    assert '<gem:SummaArbAvgSlf faltkod="487">141</gem:SummaArbAvgSlf>' in result.xml


class TestFieldFamilyPerPayeeKind:
  async def test_keeps_an_f_skatt_payee_on_fk125_fk126_even_with_an_avgiftsunderlag_override_of_0(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(F_SKATT_EMPLOYEE, {**F_SKATT, "avgifter_basis_override": 0, "avgifter_amount_override": 0}, [MEALS])
    iu = iu_block_for(await roster.filed_xml(), "198506159876")
    assert FK125_15000 in iu
    assert '<gem:SkatteplOvrigaFormanerUlagEA faltkod="126">1200</gem:SkatteplOvrigaFormanerUlagEA>' in iu
    assert 'faltkod="131"' not in iu
    assert 'faltkod="132"' not in iu

  async def test_files_fk048_with_the_benefit_it_qualifies_and_drops_it_from_an_iu_without_one(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, {**REGULAR, "benefits_adjusted": True})
    await roster.add(F_SKATT_EMPLOYEE, {**F_SKATT, "benefits_adjusted": True}, [MEALS])
    xml = await roster.filed_xml()
    assert 'faltkod="048"' not in iu_block_for(xml, "199001011234")
    iu = iu_block_for(xml, "198506159876")
    assert '<gem:FormanHarJusterats faltkod="048">1</gem:FormanHarJusterats>' in iu
    assert 'faltkod="126">1200<' in iu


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

  async def test_refuses_a_partial_basis_override(self, roster: Roster, session: AsyncSession, company: UUID) -> None:
    # FK011 would keep the full 51 158 while an avgift override books and files less (#91). June and July: one run per
    # variant (the TS generated each on a fresh mock).
    for month, amount_override in ((6, None), (7, 12568)):
      await roster.run(period_month=month, payment_date=f"2026-{month:02d}-25")
      await roster.add(REGULAR_EMPLOYEE, {**ORE_1, "avgifter_basis_override": 40000, "avgifter_amount_override": amount_override})
      before = await written_state(session, company)
      result = await roster.generate()
      assert (result.ok, result.code) == (False, "AGI_INCOMPLETE_DATA")
      assert result.details["missing_fields"] == ["avgifter_basis_override"]
      assert "delvis belopp" in result.details["message"]
      assert await written_state(session, company) == before


class TestTheDeclaredFigureTheRunPageShowsIsTheOneFiled:
  """crm#1149: declared_avgifter_for_run is what the run page and the Lönesammanställning show."""

  ORE: dict[str, Any] = {
    **REGULAR,
    "gross_salary": Decimal("3456.78"),
    "tax_withheld": 0,
    "net_salary": Decimal("3456.78"),
    "avgifter_basis": Decimal("3456.78"),
    "avgifter_amount": Decimal("1086.12"),
  }

  async def stored(self, roster: Roster) -> list[dict[str, Any]]:
    sql = (
      "SELECT sre.*, jsonb_build_object('f_skatt_status', e.f_skatt_status) AS employee "
      + "FROM salary_run_employees sre JOIN employees e ON e.id = sre.employee_id WHERE sre.salary_run_id = :r"
    )
    return [dict(r) for r in (await roster.session.execute(text(sql), {"r": roster.run_id})).mappings()]

  async def test_1086_12_computed_is_1085_declared_on_the_screen_and_in_fk487_alike(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, self.ORE)
    result = await roster.generate()
    rows = await self.stored(roster)
    assert effective_run_totals(rows).total_avgifter == 1086.12
    shown = declared_avgifter_for_run(rows, {})
    assert shown.total_amount == 1085
    assert (result.totals["totalAvgifterAmount"], result.totals["totalAvgifterBasis"]) == (shown.total_amount, shown.total_underlag)
    assert '<gem:SummaArbAvgSlf faltkod="487">1085</gem:SummaArbAvgSlf>' in result.xml

  async def test_agrees_on_a_mixed_roster(self, roster: Roster) -> None:
    def employee(spec: int) -> dict[str, Any]:
      return {"raw_personnummer": f"emp{spec}_encrypted", "specification_number": spec, "f_skatt_status": "a_skatt"}

    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, self.ORE)
    ore = {"gross_salary": Decimal("30000.99"), "avgifter_basis": Decimal("30000.99"), "avgifter_amount": Decimal("9426.51")}
    await roster.add(employee(3), {**REGULAR, **ore})
    await roster.add(employee(4), {**REGULAR, "avgifter_amount_override": Decimal("7855.4")})
    no_underlag = {"gross_salary": 51158, "avgifter_basis": 51158, "avgifter_amount": Decimal("16073.84")}
    await roster.add(employee(5), {**REGULAR, **no_underlag, "avgifter_basis_override": 0, "avgifter_amount_override": 0})
    await roster.add(F_SKATT_EMPLOYEE, {**F_SKATT, "avgifter_basis_override": 15000, "avgifter_amount_override": 4713})
    await roster.add(employee(6), {**REGULAR, "removed_from_agi": True})
    result = await roster.generate()
    assert result.ok is True, result.details
    shown = declared_avgifter_for_run(await self.stored(roster), {})
    # trunc((3 456 + 30 000) x 31,42 %) = 10 511 for the computing rows, plus trunc(7 855,40 + 0) for the overrides.
    assert shown.total_amount == 10511 + 7855
    assert (result.totals["totalAvgifterAmount"], result.totals["totalAvgifterBasis"]) == (shown.total_amount, shown.total_underlag)
    assert f'<gem:SummaArbAvgSlf faltkod="487">{10511 + 7855}</gem:SummaArbAvgSlf>' in result.xml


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
    for code in ("012", "013", "018"):
      assert f'faltkod="{code}"' not in iu
    assert 'faltkod="487">12568<' in result.xml


def tax_free(item_type: str, amount: str) -> dict[str, Any]:
  return {"item_type": item_type, "amount": Decimal(amount), "is_taxable": False, "is_avgift_basis": False}


FK050 = '<gem:Bilersattning faltkod="050">1</gem:Bilersattning>'
FK051 = '<gem:Traktamente faltkod="051">1</gem:Traktamente>'
MILEAGE = tax_free("mileage_taxfree", "2497.5")
TRAKTAMENTE = tax_free("traktamente_taxfree", "900")


class TestTaxFreeMilersattningAndTraktamenteSetFk050AndFk051:
  """Bilaga Fältlista 1.1.18.1: the tax-free part is the flag, the excess over the schablon is lön."""

  async def iu(self, roster: Roster, *lines: dict[str, Any], calc: dict[str, Any] | None = None) -> str:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, calc or REGULAR, [{"item_type": "monthly_salary", "amount": 40000}, *lines])
    return iu_block_for(await roster.filed_xml(), "199001011234")

  async def test_milersattning_only(self, roster: Roster) -> None:
    iu = await self.iu(roster, MILEAGE)
    assert FK050 in iu
    assert 'faltkod="051"' not in iu

  async def test_traktamente_only(self, roster: Roster) -> None:
    iu = await self.iu(roster, TRAKTAMENTE)
    assert FK051 in iu
    assert 'faltkod="050"' not in iu

  async def test_both_one_flag_each_whatever_the_number_of_rows(self, roster: Roster) -> None:
    iu = await self.iu(roster, MILEAGE, tax_free("mileage_taxfree", "702.05"), TRAKTAMENTE)
    assert (iu.count(FK050), iu.count(FK051)) == (1, 1)

  async def test_neither_no_flag(self, roster: Roster) -> None:
    iu = await self.iu(roster)
    assert 'faltkod="050"' not in iu
    assert 'faltkod="051"' not in iu
    assert FK011_40000 in iu

  async def test_a_taxable_excess_only_is_lon_in_fk011(self, roster: Roster) -> None:
    calc = {**REGULAR, "gross_salary": 40800, "avgifter_basis": 40800, "avgifter_amount": Decimal(repr(round_ore_double(40800 * 0.3142)))}
    iu = await self.iu(
      roster,
      {"item_type": "mileage_taxable", "amount": 500, "is_taxable": True, "is_avgift_basis": True},
      {"item_type": "traktamente_taxable", "amount": 300, "is_taxable": True, "is_avgift_basis": True},
      calc=calc,
    )
    assert 'faltkod="050"' not in iu
    assert 'faltkod="051"' not in iu
    assert '<gem:KontantErsattningUlagAG faltkod="011">40800</gem:KontantErsattningUlagAG>' in iu

  async def test_a_tax_free_row_reversed_to_a_net_0_kr_sets_no_flag(self, roster: Roster) -> None:
    assert 'faltkod="050"' not in await self.iu(roster, MILEAGE, tax_free("mileage_taxfree", "-2497.5"))

  async def test_an_utlagg_repaid_with_the_salary_is_no_bilersattning_or_traktamente(self, roster: Roster) -> None:
    iu = await self.iu(roster, tax_free("expense_reimbursement", "1234.5"))
    assert 'faltkod="050"' not in iu
    assert 'faltkod="051"' not in iu

  async def test_files_an_iu_for_a_person_paid_only_a_tax_free_traktamente(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, TestNoTaxWithheldStillFilesFk001.NO_PAY, [TRAKTAMENTE])
    iu = iu_block_for(await roster.filed_xml(), "199001011234")
    assert FK051 in iu
    assert FK001_ZERO in iu
    assert 'faltkod="011"' not in iu


class TestKostformanIsDeclaredInFk012:
  """Skatteverket's schema has no kostförmån field (#81)."""

  async def test_sums_kost_with_the_other_benefits_in_fk012(self, roster: Roster) -> None:
    await roster.run()
    calc = {**REGULAR, "benefit_values": 1500, "avgifter_basis": 41500, "avgifter_amount": Decimal(repr(round_ore_double(41500 * 0.3142)))}
    await roster.add(REGULAR_EMPLOYEE, calc, [{"item_type": "monthly_salary", "amount": 40000}, MEALS, {"item_type": "benefit_bike", "amount": 300}])
    xml = await roster.filed_xml()
    assert '<gem:SkatteplOvrigaFormanerUlagAG faltkod="012">1500</gem:SkatteplOvrigaFormanerUlagAG>' in iu_block_for(xml, "199001011234")
    assert "Kostforman" not in xml
    assert 'faltkod="015"' not in xml

  async def test_files_a_kost_only_iu_with_fk012_and_fk001_0(self, roster: Roster) -> None:
    await roster.run()
    calc = {**TestNoTaxWithheldStillFilesFk001.NO_PAY, "benefit_values": 1200, "avgifter_basis": 1200, "avgifter_amount": Decimal("377.04")}
    await roster.add(REGULAR_EMPLOYEE, calc, [MEALS])
    iu = iu_block_for(await roster.filed_xml(), "199001011234")
    assert '<gem:SkatteplOvrigaFormanerUlagAG faltkod="012">1200</gem:SkatteplOvrigaFormanerUlagAG>' in iu
    assert FK001_ZERO in iu
    assert 'faltkod="015"' not in iu

  async def test_declares_an_f_skatt_payees_kost_in_fk126(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(F_SKATT_EMPLOYEE, F_SKATT, [MEALS])
    iu = iu_block_for(await roster.filed_xml(), "198506159876")
    assert '<gem:SkatteplOvrigaFormanerUlagEA faltkod="126">1200</gem:SkatteplOvrigaFormanerUlagEA>' in iu
    for absent in ('faltkod="132"', 'faltkod="139"', "Kostforman"):
      assert absent not in iu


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

  async def paid_in_full(self, roster: Roster, benefit: dict[str, Any], calc: dict[str, Any] | None = None) -> str:
    await roster.run()
    lines = [benefit, payment(-benefit["amount"])]
    await roster.add(REGULAR_EMPLOYEE, calc or benefit_row(0), lines if calc else benefit_lines(*lines))
    return iu_block_for(await roster.filed_xml(), "199001011234")

  async def test_a_payment_equal_to_the_benefit_still_declares_fk013_as_0(self, roster: Roster) -> None:
    # Teknisk beskrivning 1.1.18.2 avsnitt 5.3: "ska fältet för bilförmån ... finnas med i filen med värde 0."
    iu = await self.paid_in_full(roster, CAR)
    assert '<gem:SkatteplBilformanUlagAG faltkod="013">0</gem:SkatteplBilformanUlagAG>' in iu
    assert '<gem:KontantErsattningUlagAG faltkod="011">48000</gem:KontantErsattningUlagAG>' in iu
    assert 'faltkod="012"' not in iu

  async def test_a_kostforman_paid_in_full_declares_fk012_as_0(self, roster: Roster) -> None:
    iu = await self.paid_in_full(roster, {"item_type": "benefit_meals", "amount": 2480})
    assert '<gem:SkatteplOvrigaFormanerUlagAG faltkod="012">0</gem:SkatteplOvrigaFormanerUlagAG>' in iu
    assert 'faltkod="013"' not in iu

  async def test_a_bostadsforman_paid_in_full_keeps_its_flag_next_to_fk012_0(self, roster: Roster) -> None:
    iu = await self.paid_in_full(roster, {"item_type": "benefit_housing", "amount": 5000})
    assert '<gem:BostadsformanEjSmahusUlagAG faltkod="043">1</gem:BostadsformanEjSmahusUlagAG>' in iu
    assert '<gem:SkatteplOvrigaFormanerUlagAG faltkod="012">0</gem:SkatteplOvrigaFormanerUlagAG>' in iu

  async def test_a_benefit_paid_in_full_is_reported_even_when_nothing_else_was_paid(self, roster: Roster) -> None:
    iu = await self.paid_in_full(roster, CAR, TestNoTaxWithheldStillFilesFk001.NO_PAY)
    assert '<gem:SkatteplBilformanUlagAG faltkod="013">0</gem:SkatteplBilformanUlagAG>' in iu
    assert FK001_ZERO in iu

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


def text_row(description: str) -> dict[str, Any]:
  """A text row (api.salary.text_rows) is words on the payslip: amount 0, no quantity, every flag false."""
  flags = ("is_taxable", "is_avgift_basis", "is_vacation_basis", "is_gross_deduction", "is_net_deduction")
  return {"item_type": "text", "description": description, "amount": 0, "account_number": None, **dict.fromkeys(flags, False)}


def without_created(xml: str) -> str:
  return re.sub(r"<gem:Skapad>[^<]*</gem:Skapad>", "", xml)


class TestTextRowsNeverReachTheDeclaration:
  CAR_3000: dict[str, Any] = {"item_type": "benefit_car", "amount": 3000}
  CALC: dict[str, Any] = {**REGULAR, "benefit_values": 2000, "avgifter_basis": 42000, "avgifter_amount": Decimal("13196.4"), "sick_days": 1}
  FK013 = '<gem:SkatteplBilformanUlagAG faltkod="013">2000</gem:SkatteplBilformanUlagAG>'

  async def test_declares_the_same_iu_and_hu_figures_with_and_without_text_rows(self, roster: Roster, session: AsyncSession, company: UUID) -> None:
    await roster.run()
    regular = await roster.add(REGULAR_EMPLOYEE, self.CALC, [{"item_type": "monthly_salary", "amount": 40000}, self.CAR_3000, payment(-1000)])
    f_skatt = await roster.add(F_SKATT_EMPLOYEE, F_SKATT)

    async def generation() -> tuple[str, dict[str, Any], dict[str, Any]]:
      result = await roster.generate()
      assert result.ok is True, result.details
      stored = await declaration(session, company)
      await session.execute(text("DELETE FROM agi_declarations WHERE company_id = :c"), {"c": company})
      rest = {k: v for k, v in dataclasses.asdict(result).items() if k not in ("xml", "agi_declaration_id")}
      stored = {k: without_created(v) if k == "xml_content" else v for k, v in stored.items() if k not in ("id", "created_at", "updated_at")}
      return without_created(result.xml), rest, stored

    plain = await generation()
    for sre, description in ((regular, "Grundlön enligt avtal"), (regular, "Bilförmån Volvo XC40"), (f_skatt, "Konsultarvode september")):
      await insert_line_item(session, company, sre, **text_row(description))
    with_text = await generation()
    assert with_text == plain

    # Not vacuous: the declaration carries the salary, the reduced benefit and the F-skatt payment.
    xml, rest, _ = with_text
    iu = iu_block_for(xml, "199001011234")
    assert FK011_40000 in iu
    assert self.FK013 in iu
    assert 'faltkod="125">15000<' in xml
    assert "Grundlön enligt avtal" not in xml
    assert rest["employee_count"] == 2

  async def test_a_payslip_whose_only_extra_row_is_text_keeps_a_benefit_payment_attributable(self, roster: Roster) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, self.CALC, [text_row("Förmånsbil enligt avtal"), self.CAR_3000, payment(-1000)])
    assert self.FK013 in iu_block_for(await roster.filed_xml(), "199001011234")


class TestWriteOnlyIfChanged:
  """The submit-time regeneration (issue #69)."""

  async def stored_at_another_moment(self, roster: Roster, emitted: list[dict[str, Any]]) -> dict[str, Any]:
    """The first generation's row, with its own Skapad and an older agi_generated_at on the run."""
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    first = await roster.generate()
    xml = re.sub(r"<gem:Skapad>[^<]*</gem:Skapad>", "<gem:Skapad>2026-07-01T08:00:00</gem:Skapad>", first.xml)
    await self.store(roster, xml_content=xml)
    await roster.session.execute(text("UPDATE salary_runs SET agi_generated_at = '2026-07-01T08:00:00Z' WHERE id = :r"), {"r": roster.run_id})
    emitted.clear()
    return await declaration(roster.session, roster.company)

  async def store(self, roster: Roster, **values: Any) -> None:
    sets = ", ".join(f"{k} = :{k}" for k in values)
    await roster.session.execute(text(f"UPDATE agi_declarations SET {sets} WHERE company_id = :c"), {**values, "c": roster.company})

  async def generated_at(self, roster: Roster) -> datetime:
    return (await row(roster.session, "salary_runs", roster.run_id))["agi_generated_at"]

  async def test_writes_nothing_when_the_stored_declaration_already_says_the_same(self, roster: Roster, emitted: list[dict[str, Any]]) -> None:
    stored = await self.stored_at_another_moment(roster, emitted)
    before = await written_state(roster.session, roster.company)
    result = await roster.generate(write_only_if_changed=True)
    assert (result.ok, result.unchanged, result.filed) == (True, True, False)
    assert (result.agi_declaration_id, result.xml) == (str(stored["id"]), stored["xml_content"])
    # agi_generated_at keeps its stamp: an open signing draft does not turn stale.
    assert await written_state(roster.session, roster.company) == before
    assert agi_events(emitted) == []

  async def test_replaces_a_stored_xml_a_generator_fix_has_since_changed(self, roster: Roster, emitted: list[dict[str, Any]]) -> None:
    stored = await self.stored_at_another_moment(roster, emitted)
    old = re.sub(r'\s*<gem:AvdrPrelSkatt faltkod="001">[^<]*</gem:AvdrPrelSkatt>', "", stored["xml_content"])
    assert 'faltkod="001"' not in old
    await self.store(roster, xml_content=old)
    result = await roster.generate(write_only_if_changed=True)
    assert (result.ok, result.unchanged) == (True, False)
    now = await declaration(roster.session, roster.company)
    assert 'faltkod="001"' in now["xml_content"]
    assert result.xml == now["xml_content"]
    assert await self.generated_at(roster) > ts("2026-07-01T08:00:00+00:00")
    assert len(agi_events(emitted)) == 1

  async def test_rewrites_a_row_whose_stored_totals_differ_even_when_the_xml_matches(self, roster: Roster, emitted: list[dict[str, Any]]) -> None:
    await self.stored_at_another_moment(roster, emitted)
    await self.store(roster, total_tax=Decimal("12000.4"))
    result = await roster.generate(write_only_if_changed=True)
    assert (result.ok, result.unchanged) == (True, False)
    assert (await declaration(roster.session, roster.company))["total_tax"] == 12000

  async def test_without_the_option_writes_as_before_even_when_nothing_changed(self, roster: Roster, emitted: list[dict[str, Any]]) -> None:
    await self.stored_at_another_moment(roster, emitted)
    result = await roster.generate()
    assert (result.ok, result.unchanged) == (True, False)
    assert (await declaration(roster.session, roster.company))["xml_content"] == result.xml
    assert "2026-07-01T08:00:00" not in result.xml


class TestRegionaltStod:
  """PH 208."""

  async def generation(self, roster: Roster, params: dict[str, Any]) -> AgiDeclarationResult:
    await roster.run(calculation_params=json.dumps(params))
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    youth = {"gross_salary": 20000, "tax_withheld": 4000, "avgifter_basis": 20000, "avgifter_amount": 4162, "avgifter_rate": Decimal("0.2081")}
    await roster.add(EMP2, {**REGULAR, **youth, "avgifter_category": "youth"})
    senior = {"gross_salary": 30000, "tax_withheld": 6000, "avgifter_basis": 30000, "avgifter_amount": 3063, "avgifter_rate": Decimal("0.1021")}
    await roster.add(EMP3, {**REGULAR, **senior, "avgifter_category": "reduced_65plus"})
    result = await roster.generate()
    assert result.ok is True, result.details
    return result

  async def test_declares_fk471_fk476_and_files_fk487_after_the_avdrag(self, roster: Roster) -> None:
    result = await self.generation(roster, {"avgifterTotal": 0.3142, "salary_regional_support": True})
    # Underlag 40 000 (full rate) + 20 000 (youth); the 67+ row pays only ålderspensionsavgift. Avdrag 10 % = 6 000.
    assert result.totals["regionalSupport"] == {"underlag": 60000, "deduction": 6000}
    assert result.totals["totalAvgifterAmount"] == 19793 - 6000
    hu = result.xml[result.xml.index("<gem:HU>") : result.xml.index("</gem:HU>")]
    assert '<gem:UlagRegionaltStod faltkod="471">60000</gem:UlagRegionaltStod>' in hu
    assert '<gem:AvdragRegionaltStod faltkod="476">6000</gem:AvdragRegionaltStod>' in hu
    assert '<gem:SummaArbAvgSlf faltkod="487">13793</gem:SummaArbAvgSlf>' in hu
    assert FK011_40000 in iu_block_for(result.xml, "199001011234")

  async def test_files_exactly_as_before_when_the_run_was_calculated_without_it(self, roster: Roster) -> None:
    result = await self.generation(roster, {"avgifterTotal": 0.3142})
    assert "regionalSupport" not in result.totals
    assert result.totals["totalAvgifterAmount"] == 19793
    assert 'faltkod="471"' not in result.xml
    assert 'faltkod="476"' not in result.xml


FILED_XML = '<?xml version="1.0" encoding="UTF-8"?><Skatteverket><gem:Skapad>2026-07-08T10:00:00</gem:Skapad>filed</Skatteverket>'
FILED_STAMPS: dict[str, Any] = {"agi_generated_at": ts("2026-07-08T10:00:00+00:00"), "agi_submitted_at": ts("2026-07-09T08:30:00+00:00")}
FILED_ROW: dict[str, Any] = {
  "month": 6,
  "status": "submitted",
  "submitted_at": ts("2026-07-09T08:30:00+00:00"),
  "xml_content": FILED_XML,
  "total_gross": 40000,
  "total_tax": 11900,
  "total_avgifter_basis": 40000,
  "total_avgifter": 12568,
  "employee_count": 1,
}


class TestAFiledDeclarationIsNeverRewritten:
  async def filed_run(self, roster: Roster, **values: Any) -> tuple[UUID, list[dict[str, Any]]]:
    run_id = await roster.run(**{"status": "booked", **FILED_STAMPS, **values})
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    agi = await other_declaration(roster.session, roster.user, roster.company, run_id, **FILED_ROW)
    return agi, await written_state(roster.session, roster.company)

  async def test_still_answers_a_filed_run_in_review_when_an_input_moved_after_the_calculation(self, roster: Roster) -> None:
    _, before = await self.filed_run(roster, status="review", calculation_params="{}")
    result = await roster.generate()
    assert (result.ok, result.xml, result.unchanged, result.filed) == (True, FILED_XML, True, True)
    assert await written_state(roster.session, roster.company) == before

  async def test_answers_a_filed_run_with_its_stored_xml_and_writes_restamps_and_emits_nothing(self, roster: Roster, emitted: list[dict[str, Any]]) -> None:
    agi, before = await self.filed_run(roster)
    result = await roster.generate()
    assert (result.ok, result.xml, result.agi_declaration_id, result.unchanged, result.filed) == (True, FILED_XML, str(agi), True, True)
    # The figures next to the filed XML are the filed ones, not today's (12 000 withheld today).
    assert result.employee_count == 1
    assert {"totalTax": 11900, "totalAvgifterAmount": 12568}.items() <= result.totals.items()
    assert await written_state(roster.session, roster.company) == before
    assert agi_events(emitted) == []

  async def test_treats_a_receipt_on_its_own_row_as_filed_when_the_run_stamp_is_missing(self, roster: Roster) -> None:
    _, before = await self.filed_run(roster, agi_submitted_at=None)
    result = await roster.generate()
    assert (result.ok, result.xml, result.unchanged) == (True, FILED_XML, True)
    assert await written_state(roster.session, roster.company) == before

  async def test_a_filed_run_stays_filed_with_write_only_if_changed_too(self, roster: Roster) -> None:
    _, before = await self.filed_run(roster)
    result = await roster.generate(write_only_if_changed=True)
    assert (result.ok, result.xml, result.unchanged) == (True, FILED_XML, True)
    assert await written_state(roster.session, roster.company) == before

  async def test_a_correction_run_still_takes_over_the_filed_row_compared_on_what_it_read(
    self, roster: Roster, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    original = await insert_run(roster.session, roster.company, user.id, period_month=6, payment_date="2026-06-25", status="corrected")
    agi = await other_declaration(roster.session, user, roster.company, original, **FILED_ROW)
    run_id = await roster.run(status="booked", is_correction=True, corrects_run_id=original)
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    filters = record_update_filters(monkeypatch)
    result = await roster.generate()
    assert (result.ok, result.agi_declaration_id, result.unchanged) == (True, str(agi), False)
    stored = await declaration(roster.session, roster.company)
    assert (stored["salary_run_id"], stored["status"]) == (run_id, "generated")
    assert {"salary_run_id": str(original), "status": "submitted"}.items() <= filters[0].items()


def record_update_filters(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  """The compare half of each agi_declarations update."""
  seen: list[dict[str, Any]] = []
  original = generate_declaration.update_returning

  async def update(session: AsyncSession, table: str, values: Any, filters: Any, **kwargs: Any) -> Any:
    if table == "agi_declarations":
      seen.append(dict(filters))
    return await original(session, table, values, filters, **kwargs)

  monkeypatch.setattr(generate_declaration, "update_returning", update)
  return seen


class TestUnreadableStateRefusesInsteadOfWriting:
  async def refused(self, roster: Roster) -> AgiDeclarationResult:
    result = await roster.generate()
    assert (result.ok, result.code) == (False, "DATABASE_ERROR")
    assert (await row(roster.session, "salary_runs", roster.run_id))["agi_generated_at"] is None
    return result

  async def test_refuses_when_the_absence_days_cannot_be_read(self, roster: Roster, session: AsyncSession, company: UUID) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    await rename_table(session, "salary_absence_days")
    await self.refused(roster)
    assert [r for r in await written_state(session, company) if "xml_content" in r] == []

  async def test_refuses_when_the_periods_declaration_cannot_be_read(self, roster: Roster, session: AsyncSession) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    await rename_table(session, "agi_declarations")
    await self.refused(roster)

  async def test_refuses_when_the_other_run_holding_the_period_cannot_be_read(
    self, roster: Roster, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Corrected: had it been read, the declaration would have been taken over.
    other = await insert_run(session, company, user.id, period_month=5, payment_date="2026-06-10", status="corrected")
    await other_declaration(session, user, company, other, **FILED_ROW)
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    before = await written_state(session, company)
    fail_statement(monkeypatch, lambda sql, params: params.get("id") == str(other))
    await self.refused(roster)
    assert await written_state(session, company) == before

  async def test_treats_another_run_it_cannot_find_as_live(self, roster: Roster, session: AsyncSession, user: User, company: UUID) -> None:
    # A run of another company: the company-scoped read finds nothing.
    elsewhere = await make_company(session, user)
    other = await insert_run(session, elsewhere, user.id, period_month=6, payment_date="2026-06-25", status="corrected")
    await other_declaration(session, user, company, other, **FILED_ROW)
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    before = await written_state(session, company)
    result = await roster.generate()
    assert (result.ok, result.code, result.status) == (False, "AGI_PERIOD_CONFLICT", 409)
    assert result.details == {"period": "2026-06", "other_salary_run_id": str(other)}
    assert await written_state(session, company) == before


class TestEveryWriteComparesAndSets:
  async def own_row(self, roster: Roster) -> UUID:
    run_id = await roster.run()
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    return await other_declaration(roster.session, roster.user, roster.company, run_id, month=6)

  def before_insert(self, monkeypatch: pytest.MonkeyPatch, hook: Any) -> None:
    """Another writer commits between the period read and the insert: the insert then loses on the unique period key."""
    original = generate_declaration.insert_returning

    async def insert(session: AsyncSession, table: str, values: Any, **kwargs: Any) -> Any:
      await hook()
      return await original(session, table, values, **kwargs)

    monkeypatch.setattr(generate_declaration, "insert_returning", insert)

  async def test_updates_its_own_row_only_while_it_is_still_its_own_and_unchanged_in_status(self, roster: Roster, monkeypatch: pytest.MonkeyPatch) -> None:
    agi = await self.own_row(roster)
    filters = record_update_filters(monkeypatch)
    result = await roster.generate()
    assert (result.ok, result.agi_declaration_id) == (True, str(agi))
    assert {"id": str(agi), "salary_run_id": str(roster.run_id), "status": "generated"}.items() <= filters[0].items()
    assert (await row(roster.session, "salary_runs", roster.run_id))["agi_generated_at"] is not None

  async def test_an_insert_that_races_onto_another_live_run_answers_agi_period_conflict(
    self, roster: Roster, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, REGULAR)

    async def other_run_declares() -> None:
      other = await insert_run(roster.session, roster.company, user.id, period_month=5, payment_date="2026-06-10", status="booked")
      await other_declaration(roster.session, user, roster.company, other, month=6)

    self.before_insert(monkeypatch, other_run_declares)
    result = await roster.generate()
    assert (result.ok, result.code) == (False, "AGI_PERIOD_CONFLICT")
    assert (await declaration(roster.session, roster.company))["xml_content"] == "<x/>"
    assert (await row(roster.session, "salary_runs", roster.run_id))["agi_generated_at"] is None

  async def test_an_insert_that_races_its_own_run_updates_the_row_that_run_just_wrote(
    self, roster: Roster, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    run_id = await roster.run()
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    winner: list[UUID] = []

    async def same_run_declares() -> None:
      winner.append(await other_declaration(roster.session, user, roster.company, run_id, month=6))

    self.before_insert(monkeypatch, same_run_declares)
    result = await roster.generate()
    assert (result.ok, result.agi_declaration_id, result.is_correction) == (True, str(winner[0]), True)
    stored = await declaration(roster.session, roster.company)
    assert (stored["salary_run_id"], stored["is_correction"], stored["xml_content"]) == (run_id, True, result.xml)

  async def test_a_row_filed_while_the_xml_was_built_is_answered_with_its_stored_xml(
    self, roster: Roster, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await self.own_row(roster)
    original = generate_declaration.update_returning
    updates: list[str] = []

    async def update(session: AsyncSession, table: str, *args: Any, **kwargs: Any) -> Any:
      updates.append(table)
      sql = "UPDATE agi_declarations SET status = 'submitted', submitted_at = '2099-01-01T00:00:00Z', xml_content = 'filed meanwhile' WHERE company_id = :c"
      await session.execute(text(sql), {"c": company})
      return await original(session, table, *args, **kwargs)

    monkeypatch.setattr(generate_declaration, "update_returning", update)
    result = await roster.generate()
    assert (result.ok, result.xml, result.unchanged, result.filed) == (True, "filed meanwhile", True, True)
    assert updates == ["agi_declarations"]
    assert (await declaration(session, company))["xml_content"] == "filed meanwhile"
    assert (await row(session, "salary_runs", roster.run_id))["agi_generated_at"] is None

  async def test_two_missed_compare_and_sets_answer_agi_generation_conflict(
    self, roster: Roster, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await self.own_row(roster)
    await skip_writes(session, "agi_declarations")
    filters = record_update_filters(monkeypatch)
    result = await roster.generate()
    assert (result.ok, result.code, result.status) == (False, "AGI_GENERATION_CONFLICT", 409)
    assert len(filters) == 2
    assert (await row(session, "salary_runs", roster.run_id))["agi_generated_at"] is None


def stored_row(salary_run_id: str | None, status: str = "generated", submitted_at: str | None = None) -> dict[str, Any]:
  return {"salary_run_id": salary_run_id, "status": status, "submitted_at": submitted_at}


class TestDecideAgiWrite:
  RUN: dict[str, Any] = {"id": "run-1", "corrects_run_id": "run-0", "agi_generated_at": "2026-07-08T10:00:00Z", "agi_submitted_at": None}

  async def test_inserts_when_the_period_has_no_declaration(self) -> None:
    assert decide_agi_write(None, self.RUN, None) == "insert"

  async def test_updates_the_runs_own_unfiled_row_and_never_its_filed_one(self) -> None:
    assert decide_agi_write(stored_row("run-1"), self.RUN, None) == "update_own"
    assert decide_agi_write(stored_row("run-1", "pending_signature"), self.RUN, None) == "update_own"
    assert decide_agi_write(stored_row("run-1", "submitted", "2026-07-09T08:30:00Z"), self.RUN, None) == "filed"
    assert decide_agi_write(stored_row("run-1"), {**self.RUN, "agi_submitted_at": "2026-07-09T08:30:00Z"}, None) == "filed"
    # A receipt older than this run's XML is the original's, kept by an old takeover.
    assert decide_agi_write(stored_row("run-1", "submitted", "2026-07-01T08:30:00Z"), self.RUN, None) == "update_own"

  async def test_takes_over_the_row_of_the_run_it_corrects_of_a_corrected_run_or_of_no_run(self) -> None:
    assert decide_agi_write(stored_row("run-0", "submitted", "2026-07-09T08:30:00Z"), self.RUN, None) == "take_over"
    assert decide_agi_write(stored_row("run-9"), self.RUN, {"status": "corrected"}) == "take_over"
    assert decide_agi_write(stored_row(None), self.RUN, None) == "take_over"

  async def test_refuses_another_live_runs_row_and_one_whose_run_it_cannot_find(self) -> None:
    assert decide_agi_write(stored_row("run-9"), self.RUN, {"status": "booked"}) == "conflict"
    assert decide_agi_write(stored_row("run-9"), self.RUN, None) == "conflict"
    assert decide_agi_write(stored_row("run-9"), {**self.RUN, "corrects_run_id": None}, None) == "conflict"


class TestAnotherLiveRunPaidOutInTheSameMonth:
  """crm#1768: October's run paid 25 November and September's run paid 11 November are both redovisningsperiod 2026-11."""

  async def october(self, roster: Roster, **values: Any) -> UUID:
    run_id = await roster.run(**{"period_month": 10, "payment_date": "2026-11-25", "status": "booked", **values})
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    return run_id

  async def other(self, roster: Roster, *, period_month: int = 9, payment_date: str = "2026-11-11", **values: Any) -> UUID:
    return await insert_run(
      roster.session, roster.company, roster.user.id, period_month=period_month, payment_date=payment_date, **{"status": "booked", **values}
    )

  async def test_refuses_the_first_generation_of_the_month(self, roster: Roster, emitted: list[dict[str, Any]]) -> None:
    september = await self.other(roster)
    await self.october(roster)
    before = await written_state(roster.session, roster.company)
    result = await roster.generate()
    assert (result.ok, result.code, result.status) == (False, "AGI_PERIOD_CONFLICT", 409)
    assert {
      "period": "2026-11",
      "other_salary_run_id": str(september),
      "other_run_period": "2026-09",
      "other_runs": [{"salary_run_id": str(september), "run_period": "2026-09", "payment_date": "2026-11-11", "status": "booked"}],
    }.items() <= result.details.items()
    message = result.details["message"]
    assert "Lönekörningen för 2026-09 med utbetalning 2026-11-11 hör också till redovisningsperiod 2026-11" in message
    assert "Skatteverkets e-tjänst" in message
    assert await written_state(roster.session, roster.company) == before
    assert agi_events(emitted) == []

  async def test_reads_the_live_runs_of_the_company_paid_out_inside_the_payout_month(self, roster: Roster, user: User) -> None:
    # None of these is a live run of the company paid out in November.
    await self.other(roster, period_month=1, payment_date="2026-10-31")
    await self.other(roster, period_month=2, payment_date="2026-12-01")
    await self.other(roster, period_month=3, status="draft")
    await self.other(roster, period_month=4, status="corrected")
    elsewhere = await make_company(roster.session, user)
    await insert_run(roster.session, elsewhere, user.id, period_month=9, payment_date="2026-11-11", status="booked")
    await self.october(roster)
    assert (await roster.generate()).ok is True
    # Every live status counts, on the first and the last day of the month.
    live = [
      await self.other(roster, period_month=5 + i, payment_date=day, status=status)
      for i, (day, status) in enumerate([("2026-11-01", "review"), ("2026-11-02", "approved"), ("2026-11-03", "paid"), ("2026-11-30", "booked")])
    ]
    result = await roster.generate()
    assert [other["salary_run_id"] for other in result.details["other_runs"]] == [str(run) for run in live]

  @pytest.mark.parametrize("write_only_if_changed", [False, True], ids=["a regeneration", "the submit-time regeneration"])
  async def test_refuses_a_declaration_the_run_already_holds_and_leaves_it_as_it_is(self, roster: Roster, write_only_if_changed: bool) -> None:
    run_id = await self.october(roster)
    await other_declaration(roster.session, roster.user, roster.company, run_id, month=11)
    await self.other(roster)
    before = await written_state(roster.session, roster.company)
    result = await roster.generate(write_only_if_changed=write_only_if_changed)
    assert (result.ok, result.code, result.status) == (False, "AGI_PERIOD_CONFLICT", 409)
    assert await written_state(roster.session, roster.company) == before

  async def test_names_every_other_run_paid_out_in_the_month(self, roster: Roster) -> None:
    september = await self.other(roster)
    august = await self.other(roster, period_month=8, payment_date="2026-11-05")
    await self.october(roster)
    result = await roster.generate()
    assert result.ok is False
    assert [other["salary_run_id"] for other in result.details["other_runs"]] == [str(august), str(september)]
    assert result.details["other_salary_run_id"] == str(august)
    assert "Lönekörningarna för 2026-08 med utbetalning 2026-11-05 och 2026-09 med utbetalning 2026-11-11 hör också till" in result.details["message"]

  async def test_still_answers_a_filed_declaration_with_its_stored_xml(self, roster: Roster) -> None:
    await self.other(roster)
    stamps = {"agi_generated_at": ts("2026-11-09T10:00:00+00:00"), "agi_submitted_at": ts("2026-11-10T08:30:00+00:00")}
    run_id = await self.october(roster, **stamps)
    await other_declaration(roster.session, roster.user, roster.company, run_id, **{**FILED_ROW, "month": 11})
    before = await written_state(roster.session, roster.company)
    result = await roster.generate()
    assert (result.ok, result.xml, result.unchanged, result.filed) == (True, FILED_XML, True, True)
    assert await written_state(roster.session, roster.company) == before

  async def test_is_not_stopped_by_itself_the_run_it_corrects_or_its_own_correction(self, roster: Roster) -> None:
    corrected = await self.other(roster, period_month=8, payment_date="2026-11-25")
    run_id = await self.october(roster, corrects_run_id=corrected)
    await self.other(roster, payment_date="2026-11-25", corrects_run_id=run_id)
    result = await roster.generate()
    assert (result.ok, result.period_year, result.period_month) == (True, 2026, 11), result.details

  async def test_refuses_when_the_runs_of_the_month_cannot_be_read(self, roster: Roster, monkeypatch: pytest.MonkeyPatch) -> None:
    await self.october(roster)

    async def unreadable(*args: Any, **kwargs: Any) -> OtherRunsRead:
      return OtherRunsRead(error=RuntimeError("timeout"))

    monkeypatch.setattr(agi_period_runs, "read_other_runs_paid_in_period", unreadable)
    before = await written_state(roster.session, roster.company)
    result = await roster.generate()
    assert (result.ok, result.code) == (False, "DATABASE_ERROR")
    assert await written_state(roster.session, roster.company) == before


def franvaro_dates(xml: str) -> list[str]:
  return re.findall(r'<gem:FranvaroDatum faltkod="821">([^<]+)</gem:FranvaroDatum>', xml)


class TestLateDaysCarriedToTheRun:
  """TB 1.1.18.2, 5.6: a June run (window June); the late days are May's, carried to it."""

  async def test_declares_the_late_days_the_run_deducts_and_none_carried_to_another_run(self, roster: Roster, user: User, company: UUID) -> None:
    run_id = await roster.run()
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    later = await insert_run(roster.session, company, user.id, period_month=7, payment_date="2026-07-25")
    await roster.absence(1, "2026-06-02", kind="parental")
    await roster.absence(1, "2026-06-03", kind="parental", carried_to=later)
    await roster.absence(1, "2026-05-28", kind="parental", carried_to=run_id)
    await roster.absence(1, "2026-05-29", kind="parental", carried_to=run_id)
    # A day of June carried to June's own run is found by both reads and declared once.
    await roster.absence(1, "2026-06-04", kind="parental", carried_to=run_id)
    # May's own, already declared: not carried, so not June's.
    await roster.absence(1, "2026-05-27", kind="parental")
    assert franvaro_dates(await roster.filed_xml()) == ["2026-05-28", "2026-05-29", "2026-06-02", "2026-06-04"]

  async def test_a_correction_run_declares_the_late_days_carried_to_the_run_it_corrects(self, roster: Roster, user: User, company: UUID) -> None:
    original = await insert_run(roster.session, company, user.id, period_month=6, payment_date="2026-06-25", status="corrected")
    await roster.run(is_correction=True, corrects_run_id=original)
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    await roster.absence(1, "2026-05-28", kind="parental", carried_to=original)
    assert franvaro_dates(await roster.filed_xml()) == ["2026-05-28"]

  async def test_refuses_when_the_late_days_cannot_be_read(self, roster: Roster, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    fail_statement(monkeypatch, lambda sql, params: "carried_to_run_id = ANY" in sql)
    before = await written_state(session, company)
    result = await roster.generate()
    assert (result.ok, result.code) == (False, "DATABASE_ERROR")
    assert await written_state(session, company) == before


class TestAFiledMonthsRattelseCarriesNoFranvarouppgift:
  """Kontroller ba_824: frånvarouppgifter go in with the period's first declaration only (TB 1.1.18.2, 3 and 9.3)."""

  async def correction(self, roster: Roster, *, day: str = "2026-06-02", period_month: int = 6, held_by_original: bool, **stored: Any) -> UUID:
    """A correction of a June payout whose VAB day the original declared; the row is the original's or its own."""
    original = await insert_run(roster.session, roster.company, roster.user.id, period_month=period_month, payment_date="2026-06-25", status="corrected")
    run_id = await roster.run(period_month=period_month, status="booked", is_correction=True, corrects_run_id=original)
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    await roster.absence(1, day)
    await other_declaration(roster.session, roster.user, roster.company, original if held_by_original else run_id, month=6, **stored)
    return original

  async def kvittens(self, roster: Roster, month: int) -> None:
    await insert_row(
      roster.session,
      "agi_kvittenser",
      {"company_id": roster.company, "period_year": 2026, "period_month": month, "uuid_kvittens": f"kvittens-{month}", "receipt": "{}", "recorded_by": "cron"},
    )

  async def test_leaves_it_out_of_a_correction_that_takes_over_the_filed_row(self, roster: Roster, session: AsyncSession, company: UUID) -> None:
    await self.correction(roster, held_by_original=True, status="submitted", submitted_at=ts("2026-07-09T08:30:00+00:00"))
    # The row's own receipt answers: nothing more is read.
    await rename_table(session, "agi_kvittenser")
    result = await roster.generate()
    assert (result.ok, result.is_correction) == (True, True), result.details
    assert franvaro_dates(result.xml) == []
    assert '<gem:AvdrPrelSkatt faltkod="001">12000</gem:AvdrPrelSkatt>' in iu_block_for(result.xml, "199001011234")
    assert (await declaration(session, company))["xml_content"] == result.xml

  async def test_leaves_it_out_once_the_correction_holds_the_row_when_the_months_kvittens_is_on_record(self, roster: Roster) -> None:
    # Lön i efterskott: May's pay, paid out 25 June, is declared in 202606, so a kvittens for May says nothing.
    await self.correction(roster, held_by_original=False, period_month=5, day="2026-05-12")
    await self.kvittens(roster, 5)
    assert franvaro_dates(await roster.filed_xml()) == ["2026-05-12"]
    await self.kvittens(roster, 6)
    result = await roster.generate()
    assert (result.ok, result.period_year, result.period_month) == (True, 2026, 6)
    assert franvaro_dates(result.xml) == []

  async def test_leaves_it_out_when_a_run_of_the_month_carries_the_filing_stamp(self, roster: Roster, session: AsyncSession) -> None:
    original = await self.correction(roster, held_by_original=False)
    await session.execute(text("UPDATE salary_runs SET agi_submitted_at = '2026-07-09T08:30:00Z' WHERE id = :r"), {"r": original})
    assert franvaro_dates(await roster.filed_xml()) == []

  @pytest.mark.parametrize("status", ["generated", "pending_signature", "rejected"])
  async def test_keeps_it_in_a_correction_of_a_month_not_filed_yet(self, roster: Roster, status: str) -> None:
    await self.correction(roster, held_by_original=True, status=status)
    assert franvaro_dates(await roster.filed_xml()) == ["2026-06-02"]

  async def test_refuses_when_the_months_filing_cannot_be_read(self, roster: Roster, session: AsyncSession, company: UUID) -> None:
    await self.correction(roster, held_by_original=True)
    await rename_table(session, "agi_kvittenser")
    before = await written_state(session, company)
    result = await roster.generate()
    assert (result.ok, result.code) == (False, "DATABASE_ERROR")
    assert await written_state(session, company) == before

  async def test_reads_no_filing_for_a_run_with_no_franvarouppgift_to_leave_out(self, roster: Roster, session: AsyncSession) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    await rename_table(session, "agi_kvittenser")
    assert (await roster.generate()).ok is True

  async def test_reads_no_filing_for_the_day_of_a_removed_employee(self, roster: Roster, session: AsyncSession) -> None:
    await roster.run()
    await roster.add(REGULAR_EMPLOYEE, {**REGULAR, "removed_from_agi": True})
    await roster.absence(1, "2026-06-02")
    await rename_table(session, "agi_kvittenser")
    xml = await roster.filed_xml()
    assert franvaro_dates(xml) == []
    assert '<gem:Borttag faltkod="205">1</gem:Borttag>' in xml

  async def test_reads_no_filing_for_a_period_before_202501(self, roster: Roster, session: AsyncSession, company: UUID) -> None:
    await roster.run(period_year=2024, period_month=12, payment_date="2024-12-20")
    await roster.add(REGULAR_EMPLOYEE, REGULAR)
    await roster.absence(1, "2024-12-02")
    await rename_table(session, "agi_kvittenser")
    result = await roster.generate()
    assert (result.ok, result.period_year, result.period_month) == (True, 2024, 12), result.details
    assert franvaro_dates(result.xml) == []
    assert (await declaration(session, company))["xml_content"] == result.xml
