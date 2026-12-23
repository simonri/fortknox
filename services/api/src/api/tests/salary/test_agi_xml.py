"""Port of src/lib/salary/__tests__/agi-xml.test.ts (93 cases): generate_agi_xml (root, Avsandare, Blankettgemensamt,
HU, IU with its three underlag families, FK048, FK050/FK051 and the skattefält, fail-fast on missing data,
Frånvarouppgift, nolldeklaration), find_missing_company_data and build_individuppgifter_snapshot. The TS mocked decryptPersonnummer; here the generator's decrypt is faked the same way.
Byte-exact output over random inputs is pinned separately by tests/parity/salary/agi_xml."""

import re
from typing import Any, ClassVar

import pytest
from api.salary.agi import xml_generator
from api.salary.agi.xml_generator import AGIIncompleteDataError, build_individuppgifter_snapshot, find_missing_company_data, generate_agi_xml


@pytest.fixture(autouse=True)
def _decrypt(monkeypatch: pytest.MonkeyPatch) -> None:
  plain = {"emp1_encrypted": "199001011234", "emp2_encrypted": "198506159876"}
  monkeypatch.setattr(xml_generator, "decrypt_personnummer", lambda encrypted: plain.get(encrypted, "000000000000"))


COMPANY: dict[str, Any] = {
  "orgNumber": "556123-4567",
  "entityType": "aktiebolag",
  "companyName": "Test AB",
  "periodYear": 2026,
  "periodMonth": 4,
  "contactName": "Anna Admin",
  "contactPhone": "0701234567",
  "contactEmail": "anna@test.se",
}

EMPLOYEES: list[dict[str, Any]] = [
  {"personnummer": "emp1_encrypted", "specificationNumber": 1, "grossSalary": 40000, "taxWithheld": 12000, "avgifterBasis": 40000},
  {"personnummer": "emp2_encrypted", "specificationNumber": 2, "grossSalary": 35000, "taxWithheld": 10500, "avgifterBasis": 35000, "benefitCar": 5000},
]

TOTALS: dict[str, Any] = {
  "totalTax": 22500,
  "totalAvgifterBasis": 80000,
  "totalAvgifterAmount": 24075.5,
  "avgifterByCategory": {"standard": {"basis": 75000, "amount": 23565}, "reduced65plus": {"basis": 5000, "amount": 510.5}},
}


def xml(company: dict[str, Any] | None = None, employees: list[dict[str, Any]] | None = None, totals: dict[str, Any] | None = None) -> str:
  return generate_agi_xml(company or COMPANY, EMPLOYEES if employees is None else employees, totals or TOTALS)


def _has(out: str, code: str) -> bool:
  return f'faltkod="{code}"' in out


def _field(tag: str, code: str, value: Any) -> str:
  return f'<gem:{tag} faltkod="{code}">{value}</gem:{tag}>'


class TestRootStructure:
  def test_starts_with_the_xml_declaration(self) -> None:
    assert '<?xml version="1.0" encoding="UTF-8"?>' in xml()

  def test_uses_the_skatteverket_agi_namespace(self) -> None:
    out = xml()
    assert 'xmlns="http://xmls.skatteverket.se/se/skatteverket/da/instans/schema/1.1"' in out
    assert 'xmlns:gem="http://xmls.skatteverket.se/se/skatteverket/da/komponent/schema/1.1"' in out
    assert "infoForBeskworksgiv" not in out
    assert "/ai/instans/" not in out

  def test_sets_omrade_arbetsgivardeklaration_on_the_root(self) -> None:
    assert '<Skatteverket omrade="Arbetsgivardeklaration"' in xml()

  def test_closes_the_skatteverket_element(self) -> None:
    assert "</Skatteverket>" in xml()


class TestAvsandare:
  def test_includes_the_program_name(self) -> None:
    # A wire identifier (PLAN §1 decision 2): it stays "gnubok" across the rebrand.
    assert "<gem:Programnamn>gnubok</gem:Programnamn>" in xml()

  def test_emits_organisationsnummer_in_identitet_format(self) -> None:
    out = xml()
    assert "<gem:Organisationsnummer>165561234567</gem:Organisationsnummer>" in out
    assert "556123-4567" not in out

  def test_includes_the_technical_contact(self) -> None:
    out = xml()
    assert "<gem:Namn>Anna Admin</gem:Namn>" in out
    assert "<gem:Telefon>0701234567</gem:Telefon>" in out
    assert "<gem:Epostadress>anna@test.se</gem:Epostadress>" in out

  def test_emits_avsandare_in_the_komponent_namespace(self) -> None:
    out = xml()
    assert "<gem:Avsandare>" in out
    assert "</gem:Avsandare>" in out


class TestBlankettgemensamt:
  def test_includes_ag_registrerad_id_in_identitet_format(self) -> None:
    assert "<gem:AgRegistreradId>165561234567</gem:AgRegistreradId>" in xml()

  def test_emits_blankettgemensamt_in_the_komponent_namespace(self) -> None:
    out = xml()
    assert "<gem:Blankettgemensamt>" in out
    assert "</gem:Blankettgemensamt>" in out


def _hu(out: str) -> str:
  match = re.search(r"<gem:HU>[\s\S]*?</gem:HU>", out)
  assert match is not None
  return match.group(0)


class TestHuvuduppgift:
  def test_includes_ag_registrerad_id_fk201(self) -> None:
    assert '<gem:AgRegistreradId faltkod="201">165561234567</gem:AgRegistreradId>' in xml()

  def test_includes_redovisnings_period_fk006(self) -> None:
    assert '<gem:RedovisningsPeriod faltkod="006">202604</gem:RedovisningsPeriod>' in xml()

  def test_emits_total_tax_as_summa_skatteavdr_fk497(self) -> None:
    out = xml()
    assert '<gem:SummaSkatteavdr faltkod="497">22500</gem:SummaSkatteavdr>' in out
    assert not re.search(r"<gem:HU>[\s\S]*<AvdragenSkatt[\s\S]*</gem:HU>", out)

  def test_emits_employer_contributions_as_fk487_with_ore_truncated(self) -> None:
    # 24 075,50 declares as 24 075: öretal bortfaller (SFF 2011:1261 22 kap. 1 §), truncation, never rounding.
    assert '<gem:SummaArbAvgSlf faltkod="487">24075</gem:SummaArbAvgSlf>' in xml()

  def test_truncates_ore_on_every_hu_amount_even_at_99(self) -> None:
    out = xml(totals={**TOTALS, "totalTax": 12268, "totalAvgifterAmount": 16073.84})
    assert '<gem:SummaSkatteavdr faltkod="497">12268</gem:SummaSkatteavdr>' in out
    assert '<gem:SummaArbAvgSlf faltkod="487">16073</gem:SummaArbAvgSlf>' in out

  def test_does_not_let_ieee_drift_under_an_exact_krona_lose_it(self) -> None:
    out = xml(totals={**TOTALS, "totalAvgifterAmount": 16073.999999999998})
    assert '<gem:SummaArbAvgSlf faltkod="487">16074</gem:SummaArbAvgSlf>' in out

  def test_does_not_emit_fk060_061_062_in_hu(self) -> None:
    hu = _hu(xml())
    for code in ("060", "061", "062"):
      assert f'faltkod="{code}"' not in hu

  def test_emits_regionalt_stod_as_fk471_underlag_and_fk476_avdrag(self) -> None:
    # FK487 is the avgift after the avdrag (IK587, kontroll B_006).
    hu = _hu(xml(totals={**TOTALS, "totalAvgifterAmount": 24075 - 7100, "regionalSupport": {"underlag": 75000, "deduction": 7100}}))
    assert _field("UlagRegionaltStod", "471", 75000) in hu
    assert _field("AvdragRegionaltStod", "476", 7100) in hu
    assert _field("SummaArbAvgSlf", "487", 16975) in hu

  def test_emits_neither_fk471_nor_fk476_without_regionalt_stod(self) -> None:
    for totals in (TOTALS, {**TOTALS, "regionalSupport": None}, {**TOTALS, "regionalSupport": {"underlag": 9, "deduction": 0}}):
      out = xml(totals=totals)
      assert not _has(out, "471")
      assert not _has(out, "476")

  def test_never_emits_fk499_total_sjuklonekostnad(self) -> None:
    out = xml()
    assert 'faltkod="499"' not in out
    assert "TotalSjuklonekostnad" not in out


class TestIndividuppgift:
  def test_uses_betalningsmottagar_id_fk215(self) -> None:
    out = xml()
    assert '<gem:BetalningsmottagarId faltkod="215">199001011234</gem:BetalningsmottagarId>' in out
    assert '<gem:BetalningsmottagarId faltkod="215">198506159876</gem:BetalningsmottagarId>' in out
    assert '<Personnummer faltkod="215">' not in out

  def test_wraps_betalningsmottagar_id_in_iugroup_and_idchoice(self) -> None:
    out = xml()
    for tag in (
      "<gem:BetalningsmottagareIUGROUP>",
      "<gem:BetalningsmottagareIDChoice>",
      "</gem:BetalningsmottagareIDChoice>",
      "</gem:BetalningsmottagareIUGROUP>",
    ):
      assert tag in out
    assert re.search(r"<gem:BetalningsmottagareIUGROUP>\s*<gem:BetalningsmottagareIDChoice>\s*<gem:BetalningsmottagarId", out)

  def test_wraps_ag_registrerad_id_in_arbetsgivare_iugroup(self) -> None:
    out = xml()
    assert "<gem:ArbetsgivareIUGROUP>" in out
    assert "</gem:ArbetsgivareIUGROUP>" in out

  def test_preserves_specifikationsnummer_fk570_per_employee(self) -> None:
    out = xml()
    assert '<gem:Specifikationsnummer faltkod="570">1</gem:Specifikationsnummer>' in out
    assert '<gem:Specifikationsnummer faltkod="570">2</gem:Specifikationsnummer>' in out

  def test_uses_kontant_ersattning_ulag_ag_fk011_for_gross_salary(self) -> None:
    out = xml()
    assert '<gem:KontantErsattningUlagAG faltkod="011">40000</gem:KontantErsattningUlagAG>' in out
    assert '<gem:KontantErsattningUlagAG faltkod="011">35000</gem:KontantErsattningUlagAG>' in out
    assert "KontantBruttoloen" not in out

  def test_uses_avdr_prel_skatt_fk001_for_withheld_tax(self) -> None:
    out = xml()
    assert '<gem:AvdrPrelSkatt faltkod="001">12000</gem:AvdrPrelSkatt>' in out
    assert '<gem:AvdrPrelSkatt faltkod="001">10500</gem:AvdrPrelSkatt>' in out

  def test_includes_ag_registrerad_id_and_period_in_every_iu(self) -> None:
    out = xml()
    assert len(re.findall(r'AgRegistreradId faltkod="201"', out)) == 3
    assert len(re.findall(r'RedovisningsPeriod faltkod="006"', out)) == 3

  def test_maps_benefit_car_to_fk013(self) -> None:
    out = xml()
    assert '<gem:SkatteplBilformanUlagAG faltkod="013">5000</gem:SkatteplBilformanUlagAG>' in out
    assert "FormanBil" not in out

  def test_omits_empty_or_zero_fields(self) -> None:
    # Both fixtures withhold tax: FK001 is the one field declared even at 0 (kontroll S_183).
    for line in xml().split("\n"):
      if "faltkod" in line:
        assert not re.search(r">0</", line)

  def test_escapes_xml_special_characters_in_contact_info(self) -> None:
    out = xml(company={**COMPANY, "contactName": "A&B <Admin>"})
    assert "A&B <Admin>" not in out
    assert "A&amp;B &lt;Admin&gt;" in out


EJ_ULAG_SA_EMPLOYEE: dict[str, Any] = {
  "personnummer": "emp2_encrypted",
  "specificationNumber": 3,
  "grossSalary": 15000,
  "taxWithheld": 0,
  "avgifterBasis": 0,
  "underlag": "ej_socialavgifter",
}


class TestEjUnderlagForSocialavgifterIu:
  """FK131: the underlag picks the cash field, so the same payment never appears as both FK011 and FK131."""

  def test_emits_fk131_with_the_payment_amount(self) -> None:
    assert _field("KontantErsattningEjUlagSA", "131", 15000) in xml(employees=[EJ_ULAG_SA_EMPLOYEE])

  def test_does_not_emit_fk011_and_declares_fk001_as_0(self) -> None:
    out = xml(employees=[EJ_ULAG_SA_EMPLOYEE])
    assert not _has(out, "011")
    assert _field("AvdrPrelSkatt", "001", 0) in out

  def test_declares_every_benefit_in_its_ej_ulag_sa_field(self) -> None:
    benefits = {"grossSalary": 600, "benefitOther": 450, "benefitCar": 900, "benefitFuel": 120, "housingBenefit": "smahus"}
    out = xml(employees=[{**EJ_ULAG_SA_EMPLOYEE, **benefits}])
    assert _field("KontantErsattningEjUlagSA", "131", 600) in out
    assert _field("SkatteplOvrigaFormanerEjUlagSA", "132", 450) in out
    assert _field("SkatteplBilformanEjUlagSA", "133", 900) in out
    assert _field("DrivmVidBilformanEjUlagSA", "134", 120) in out
    assert _field("BostadsformanSmahusEjUlagSA", "137", 1) in out
    assert [code for code in ("011", "012", "013", "018", "041", "043") if _has(out, code)] == []

  def test_keeps_the_default_underlag_on_the_ulag_ag_fields(self) -> None:
    benefits = {"grossSalary": 600, "benefitOther": 450, "benefitCar": 900, "benefitFuel": 120, "housingBenefit": "ej_smahus"}
    out = xml(employees=[{**{k: v for k, v in EJ_ULAG_SA_EMPLOYEE.items() if k != "underlag"}, **benefits}])
    assert _field("KontantErsattningUlagAG", "011", 600) in out
    assert _field("SkatteplOvrigaFormanerUlagAG", "012", 450) in out
    assert _field("SkatteplBilformanUlagAG", "013", 900) in out
    assert _field("DrivmVidBilformanUlagAG", "018", 120) in out
    assert _field("BostadsformanEjSmahusUlagAG", "043", 1) in out
    assert [code for code in ("131", "132", "133", "134", "137", "138") if _has(out, code)] == []


F_SKATT_EMPLOYEE: dict[str, Any] = {
  "personnummer": "emp2_encrypted",
  "specificationNumber": 3,
  "grossSalary": 15000,
  "taxWithheld": 0,
  "avgifterBasis": 0,
  "underlag": "egenavgifter",
  "benefitOther": 1200,
  "benefitCar": 900,
  "benefitFuel": 120,
  "housingBenefit": "smahus",
}


class TestFSkattPayeeIu:
  """FK125 (#82): underlag for the recipient's egenavgifter, not FK131 (no underlag for SA at all)."""

  def test_declares_cash_in_fk125_and_every_benefit_in_its_ulag_ea_field(self) -> None:
    out = xml(employees=[F_SKATT_EMPLOYEE])
    assert _field("KontantErsattningUlagEA", "125", 15000) in out
    assert _field("SkatteplOvrigaFormanerUlagEA", "126", 1200) in out
    assert _field("SkatteplBilformanUlagEA", "127", 900) in out
    assert _field("DrivmVidBilformanUlagEA", "128", 120) in out
    # S_157: FK123/FK124 need FK126, which carries the housing amount.
    assert _field("BostadsformanSmahusUlagEA", "123", 1) in out
    assert _field("AvdrPrelSkatt", "001", 0) in out
    assert [code for code in ("011", "012", "013", "018", "041", "131", "132", "133", "134", "137") if _has(out, code)] == []

  def test_uses_fk124_for_a_housing_benefit_outside_a_smahus(self) -> None:
    out = xml(employees=[{**F_SKATT_EMPLOYEE, "housingBenefit": "ej_smahus"}])
    assert _field("BostadsformanEjSmahusUlagEA", "124", 1) in out
    assert not _has(out, "123")


PAID: dict[str, Any] = {"personnummer": "emp1_encrypted", "specificationNumber": 1, "grossSalary": 30000, "taxWithheld": 9000, "avgifterBasis": 30000}


class TestFk048OnlyNextToABenefitS017Accepts:
  """Kontroll S_017: FK048 needs one of FK012, FK013, FK132, FK133, FK126 or FK127 (#82)."""

  BASE: ClassVar[dict[str, Any]] = {**PAID, "benefitsAdjusted": True}
  FK048 = _field("FormanHarJusterats", "048", 1)

  @staticmethod
  def _passes_s_017(out: str) -> bool:
    return not _has(out, "048") or any(_has(out, code) for code in ("012", "013", "132", "133", "126", "127"))

  @pytest.mark.parametrize(
    ("fields", "code"),
    [
      ({"benefitOther": 1200}, "012"),
      ({"benefitCar": 4000}, "013"),
      ({"underlag": "egenavgifter", "benefitOther": 1200}, "126"),
      ({"underlag": "egenavgifter", "benefitCar": 4000}, "127"),
      ({"underlag": "ej_socialavgifter", "benefitOther": 450}, "132"),
      ({"underlag": "ej_socialavgifter", "benefitCar": 4000}, "133"),
    ],
  )
  def test_emits_fk048_next_to_the_benefit(self, fields: dict[str, Any], code: str) -> None:
    out = xml(employees=[{**self.BASE, **fields}])
    assert self.FK048 in out
    assert _has(out, code)
    assert self._passes_s_017(out)

  @pytest.mark.parametrize("fields", [{}, {"benefitFuel": 600}, {"underlag": "egenavgifter"}, {"underlag": "ej_socialavgifter"}])
  def test_drops_fk048_where_s_017_would_reject_it(self, fields: dict[str, Any]) -> None:
    out = xml(employees=[{**self.BASE, **fields}])
    assert not _has(out, "048")
    assert self._passes_s_017(out)

  def test_never_emits_fk048_when_no_decision_is_recorded(self) -> None:
    assert not _has(xml(employees=[{**self.BASE, "benefitsAdjusted": False, "benefitOther": 1200}]), "048")


class TestABenefitPaidInFullIsDeclaredAs0:
  """Teknisk beskrivning 5.3: paid in full by nettolöneavdrag, the field is still declared, with 0."""

  def test_emits_fk013_and_fk012_as_0_for_a_benefit_valued_at_0(self) -> None:
    out = xml(employees=[{**PAID, "benefitCar": 0, "benefitOther": 0}])
    assert _field("SkatteplBilformanUlagAG", "013", 0) in out
    assert _field("SkatteplOvrigaFormanerUlagAG", "012", 0) in out

  def test_uses_the_family_field_for_the_0_as_well(self) -> None:
    assert _field("SkatteplBilformanUlagEA", "127", 0) in xml(employees=[{**PAID, "underlag": "egenavgifter", "benefitCar": 0}])
    assert _field("SkatteplBilformanEjUlagSA", "133", 0) in xml(employees=[{**PAID, "underlag": "ej_socialavgifter", "benefitCar": 0}])

  def test_leaves_both_fields_out_when_there_is_no_benefit(self) -> None:
    out = xml(employees=[PAID])
    assert not _has(out, "012")
    assert not _has(out, "013")

  def test_keeps_fk048_next_to_an_fk013_of_0(self) -> None:
    assert _field("FormanHarJusterats", "048", 1) in xml(employees=[{**PAID, "benefitCar": 0, "benefitsAdjusted": True}])


class TestBilersattningAndTraktamenteFlags:
  """FK050 and FK051 are KRYSS fields: 1 when ticked, otherwise left out."""

  FK050 = _field("Bilersattning", "050", 1)
  FK051 = _field("Traktamente", "051", 1)
  BOTH: ClassVar[dict[str, Any]] = {**PAID, "mileageAllowancePaid": True, "traktamentePaid": True}

  def test_emits_fk050_when_a_tax_free_milersattning_was_paid(self) -> None:
    out = xml(employees=[{**PAID, "mileageAllowancePaid": True}])
    assert self.FK050 in out
    assert not _has(out, "051")

  def test_emits_fk051_when_a_tax_free_traktamente_was_paid(self) -> None:
    out = xml(employees=[{**PAID, "traktamentePaid": True}])
    assert self.FK051 in out
    assert not _has(out, "050")

  def test_emits_both_flags_once_each_when_both_were_paid(self) -> None:
    out = xml(employees=[self.BOTH])
    assert (out.count(self.FK050), out.count(self.FK051)) == (1, 1)

  def test_leaves_both_fields_out_when_neither_was_paid(self) -> None:
    for emp in (PAID, {**PAID, "mileageAllowancePaid": False, "traktamentePaid": False}):
      out = xml(employees=[emp])
      assert not _has(out, "050")
      assert not _has(out, "051")

  def test_sets_the_flags_in_every_underlag_family(self) -> None:
    for underlag in ("egenavgifter", "ej_socialavgifter"):
      out = xml(employees=[{**self.BOTH, "underlag": underlag}])
      assert self.FK050 in out
      assert self.FK051 in out

  def test_keeps_a_borttag_iu_free_of_the_flags(self) -> None:
    out = xml(employees=[{**self.BOTH, "removed": True}])
    assert _field("Borttag", "205", 1) in out
    assert not _has(out, "050")
    assert not _has(out, "051")


class TestEveryIuCarriesASkattefalt:
  """Kontroll S_183 (crm#1265): without FK205 one of the skattefält must have a value; S_175: at most one."""

  ZERO_TAX: ClassVar[dict[str, Any]] = {
    "personnummer": "emp2_encrypted",
    "specificationNumber": 2,
    "grossSalary": 9000,
    "taxWithheld": 0,
    "avgifterBasis": 9000,
  }

  @staticmethod
  def _ius(out: str) -> list[str]:
    return [block.split("</gem:IU>")[0] for block in out.split("<gem:IU>")[1:]]

  @staticmethod
  def _skattefalt(iu: str) -> list[str]:
    return [code for code in ("001", "274", "275", "094", "114", "253", "276") if _has(iu, code)]

  def test_declares_fk001_as_0_for_a_paid_employee_with_no_tax_withheld(self) -> None:
    [iu] = self._ius(xml(employees=[self.ZERO_TAX]))
    assert _field("KontantErsattningUlagAG", "011", 9000) in iu
    assert _field("AvdrPrelSkatt", "001", 0) in iu

  def test_declares_fk001_as_0_on_a_benefit_only_iu(self) -> None:
    [iu] = self._ius(xml(employees=[{**self.ZERO_TAX, "grossSalary": 0, "avgifterBasis": 0, "benefitOther": 1200}]))
    assert not _has(iu, "011")
    assert _field("SkatteplOvrigaFormanerUlagAG", "012", 1200) in iu
    assert _field("AvdrPrelSkatt", "001", 0) in iu

  def test_declares_fk001_as_0_when_the_withheld_tax_is_below_one_krona(self) -> None:
    [iu] = self._ius(xml(employees=[{**self.ZERO_TAX, "taxWithheld": 0.6}]))
    assert _field("AvdrPrelSkatt", "001", 0) in iu

  def test_leaves_a_normal_employee_unchanged(self) -> None:
    [iu] = self._ius(xml(employees=[EMPLOYEES[0]]))
    assert _field("KontantErsattningUlagAG", "011", 40000) in iu
    assert _field("AvdrPrelSkatt", "001", 12000) in iu

  def test_keeps_a_borttag_iu_free_of_fk001(self) -> None:
    [iu] = self._ius(xml(employees=[{**self.ZERO_TAX, "removed": True}]))
    assert _field("Borttag", "205", 1) in iu
    assert self._skattefalt(iu) == []

  def test_gives_every_non_borttag_iu_of_a_mixed_roster_exactly_one_skattefalt(self) -> None:
    roster = [
      *EMPLOYEES,
      {**self.ZERO_TAX, "specificationNumber": 3},
      {**self.ZERO_TAX, "specificationNumber": 4, "grossSalary": 5000, "avgifterBasis": 0, "underlag": "ej_socialavgifter"},
      {**self.ZERO_TAX, "specificationNumber": 5, "removed": True},
    ]
    ius = self._ius(xml(employees=roster))
    assert [self._skattefalt(iu) for iu in ius] == [["001"], ["001"], ["001"], ["001"], []]
    assert _has(ius[4], "205")


class TestFailFastOnMissingData:
  def test_throws_when_the_org_number_is_missing(self) -> None:
    with pytest.raises(AGIIncompleteDataError, match="organisationsnummer"):
      xml(company={**COMPANY, "orgNumber": ""})

  def test_throws_when_the_org_number_has_too_few_digits(self) -> None:
    with pytest.raises(AGIIncompleteDataError):
      xml(company={**COMPANY, "orgNumber": "12345"})

  def test_throws_when_the_contact_phone_is_missing(self) -> None:
    with pytest.raises(AGIIncompleteDataError, match="telefon"):
      xml(company={**COMPANY, "contactPhone": ""})

  def test_throws_when_the_contact_email_is_missing(self) -> None:
    with pytest.raises(AGIIncompleteDataError, match="e-post"):
      xml(company={**COMPANY, "contactEmail": ""})

  def test_lists_all_missing_fields_on_the_error(self) -> None:
    with pytest.raises(AGIIncompleteDataError) as raised:
      xml(company={**COMPANY, "orgNumber": "", "contactPhone": "", "contactEmail": ""})
    assert {"organisationsnummer", "telefon", "e-post"} <= set(raised.value.missing_fields)


class TestFindMissingCompanyData:
  """The check generation and staging share (crm#1435)."""

  def test_finds_nothing_when_the_company_data_is_complete(self) -> None:
    assert find_missing_company_data(COMPANY) is None

  def test_names_each_missing_field_and_the_settings_label_it_is_filled_in_under(self) -> None:
    gap = find_missing_company_data({**COMPANY, "orgNumber": "", "contactPhone": " "})
    assert isinstance(gap, AGIIncompleteDataError)
    assert gap.missing_fields == ["organisationsnummer", "telefon"]
    assert str(gap) == (
      "AGI kan inte genereras, följande uppgifter saknas: organisationsnummer, telefon. "
      + "Fyll i organisationsnummer under Inställningar → Företagsuppgifter; telefon under Inställningar → Moms och skatt → "
      + "Kontaktperson för skatteärenden (eller Telefon under Inställningar → Företagsuppgifter)."
    )


class TestBuildIndividuppgifterSnapshot:
  def test_stores_no_personnummer_in_clear_or_sealed(self) -> None:
    # FK570 rides on specificationNumber (#58). The exact rows leave no room for a personnummer.
    assert build_individuppgifter_snapshot(EMPLOYEES) == [
      {"specificationNumber": 1, "grossSalary": 40000, "taxWithheld": 12000, "avgifterBasis": 40000, "removed": False},
      {"specificationNumber": 2, "grossSalary": 35000, "taxWithheld": 10500, "avgifterBasis": 35000, "removed": False},
    ]

  def test_preserves_specification_number_for_correction_reference(self) -> None:
    assert [s["specificationNumber"] for s in build_individuppgifter_snapshot(EMPLOYEES)] == [1, 2]

  def test_includes_the_core_iu_amounts(self) -> None:
    first = build_individuppgifter_snapshot(EMPLOYEES)[0]
    assert (first["grossSalary"], first["taxWithheld"], first["avgifterBasis"]) == (40000, 12000, 40000)


WITH_ABSENCE: list[dict[str, Any]] = [
  {
    **EMPLOYEES[0],
    "absenceEvents": [
      {"date": "2026-04-15", "type": "vab", "hours": 8, "specifikationsnummer": 1},
      {"date": "2026-04-16", "type": "vab", "hours": 4, "specifikationsnummer": 2},
    ],
  },
  {
    "personnummer": "emp2_encrypted",
    "specificationNumber": 2,
    "grossSalary": 35000,
    "taxWithheld": 10500,
    "avgifterBasis": 35000,
    "absenceEvents": [{"date": "2026-04-20", "type": "parental", "hours": 8, "specifikationsnummer": 1}],
  },
]


FRANVARO_BLOCK = re.compile(r" {2}<gem:Franvarouppgift>\n[\s\S]*?\n {2}</gem:Franvarouppgift>\n")


def _one_event(event: dict[str, Any], base: dict[str, Any] = WITH_ABSENCE[0]) -> list[dict[str, Any]]:
  return [{**base, "absenceEvents": [event]}]


class TestFranvarouppgift:
  def test_emits_one_franvarouppgift_per_absence_event(self) -> None:
    assert len(re.findall(r"<gem:Franvarouppgift>", xml(employees=WITH_ABSENCE))) == 3

  def test_emits_tillfallig_foraldrapenning_with_timmar_tfp_for_vab(self) -> None:
    out = xml(employees=WITH_ABSENCE)
    assert '<gem:FranvaroTyp faltkod="823">TILLFALLIG_FORALDRAPENNING</gem:FranvaroTyp>' in out
    assert '<gem:FranvaroTimmarTFP faltkod="825">8</gem:FranvaroTimmarTFP>' in out
    assert '<gem:FranvaroTimmarTFP faltkod="825">4</gem:FranvaroTimmarTFP>' in out

  def test_emits_foraldrapenning_with_timmar_fp_for_parental_leave(self) -> None:
    out = xml(employees=WITH_ABSENCE)
    assert '<gem:FranvaroTyp faltkod="823">FORALDRAPENNING</gem:FranvaroTyp>' in out
    assert '<gem:FranvaroTimmarFP faltkod="827">8</gem:FranvaroTimmarFP>' in out

  def test_does_not_emit_tfp_hour_fields_for_parental_events(self) -> None:
    out = xml(employees=_one_event({"date": "2026-04-20", "type": "parental", "hours": 8, "specifikationsnummer": 1}, WITH_ABSENCE[1]))
    assert not re.search(r"FranvaroTimmarTFP|FranvaroProcentTFP", out)

  def test_emits_the_persisted_specifikationsnummer_per_event(self) -> None:
    out = xml(employees=WITH_ABSENCE)
    assert '<gem:FranvaroSpecifikationsnummer faltkod="822">1</gem:FranvaroSpecifikationsnummer>' in out
    assert '<gem:FranvaroSpecifikationsnummer faltkod="822">2</gem:FranvaroSpecifikationsnummer>' in out

  def test_preserves_the_persisted_specnummer_when_an_earlier_event_is_removed(self) -> None:
    out = xml(employees=_one_event({"date": "2026-04-16", "type": "vab", "hours": 4, "specifikationsnummer": 2}))
    assert '<gem:FranvaroSpecifikationsnummer faltkod="822">2</gem:FranvaroSpecifikationsnummer>' in out
    assert '<gem:FranvaroSpecifikationsnummer faltkod="822">1</gem:FranvaroSpecifikationsnummer>' not in out

  def test_formats_fractional_hours_with_up_to_2_decimals(self) -> None:
    out = xml(employees=_one_event({"date": "2026-04-15", "type": "vab", "hours": 4.5, "specifikationsnummer": 1}))
    assert '<gem:FranvaroTimmarTFP faltkod="825">4.5</gem:FranvaroTimmarTFP>' in out

  def test_clamps_hours_into_the_spec_range(self) -> None:
    out = xml(employees=_one_event({"date": "2026-04-15", "type": "vab", "hours": 50, "specifikationsnummer": 1}))
    assert '<gem:FranvaroTimmarTFP faltkod="825">24</gem:FranvaroTimmarTFP>' in out

  def test_skips_franvarouppgift_entirely_before_202501(self) -> None:
    assert "Franvarouppgift" not in xml(company={**COMPANY, "periodYear": 2024, "periodMonth": 12}, employees=WITH_ABSENCE)

  def test_emits_franvarouppgift_for_the_boundary_period_202501(self) -> None:
    out = xml(
      company={**COMPANY, "periodYear": 2025, "periodMonth": 1},
      employees=_one_event({"date": "2025-01-15", "type": "vab", "hours": 8, "specifikationsnummer": 1}),
    )
    assert "<gem:Franvarouppgift>" in out
    assert '<gem:FranvaroDatum faltkod="821">2025-01-15</gem:FranvaroDatum>' in out

  def test_places_franvarouppgift_after_the_iu_blanketts_and_before_the_root_close(self) -> None:
    out = xml(employees=WITH_ABSENCE)
    first = out.index("<gem:Franvarouppgift>")
    assert first > out.rindex("</gem:Blankett>")
    assert out.index("</Skatteverket>") > first

  def test_never_emits_fk820_824_826(self) -> None:
    out = xml(employees=WITH_ABSENCE)
    for code in ("820", "824", "826"):
      assert f'faltkod="{code}"' not in out

  def test_preserves_date_order_across_employees_with_mixed_types(self) -> None:
    out = xml(employees=WITH_ABSENCE)
    assert out.index("2026-04-15") < out.index("2026-04-16") < out.index("2026-04-20")

  def test_emits_the_required_fields_per_franvarouppgift(self) -> None:
    out = xml(employees=_one_event({"date": "2026-04-15", "type": "vab", "hours": 8, "specifikationsnummer": 1}))
    block = out[out.index("<gem:Franvarouppgift>") : out.index("</gem:Franvarouppgift>")]
    for code in ("201", "006", "821", "215", "822", "823"):
      assert f'faltkod="{code}"' in block

  def test_emits_franvaro_typ_as_a_direct_child_never_inside_a_franvaro_choice_wrapper(self) -> None:
    """PH 217: Franvarouppgift is an xs:all in komponent schema 1.1. The blocks mirror Skatteverket's example files."""
    out = xml(employees=WITH_ABSENCE)
    assert "FranvaroChoice" not in out
    blocks = FRANVARO_BLOCK.findall(out)
    assert len(blocks) == 3

    def block(day: str, person: str, *typ: str) -> str:
      lines = [
        _field("AgRegistreradId", "201", "165561234567"),
        _field("RedovisningsPeriod", "006", "202604"),
        _field("FranvaroDatum", "821", day),
        _field("BetalningsmottagarId", "215", person),
        _field("FranvaroSpecifikationsnummer", "822", 1),
        *typ,
      ]
      return "\n".join(["  <gem:Franvarouppgift>", *(f"    {line}" for line in lines), "  </gem:Franvarouppgift>", ""])

    vab = (_field("FranvaroTyp", "823", "TILLFALLIG_FORALDRAPENNING"), _field("FranvaroTimmarTFP", "825", 8))
    parental = (_field("FranvaroTyp", "823", "FORALDRAPENNING"), _field("FranvaroTimmarFP", "827", 8))
    assert blocks[0] == block("2026-04-15", "199001011234", *vab)
    assert blocks[2] == block("2026-04-20", "198506159876", *parental)

  def test_omits_the_section_when_no_employee_has_absence_events(self) -> None:
    assert "Franvarouppgift" not in xml()

  def test_emits_none_once_the_first_declaration_is_filed_and_nothing_else_changes(self) -> None:
    """Kontroll ba_824: a file with a Frånvarouppgift for a filed period is not uploaded at all."""
    first = generate_agi_xml(COMPANY, WITH_ABSENCE, TOTALS)
    rattelse = generate_agi_xml(COMPANY, WITH_ABSENCE, TOTALS, True)
    assert first.count("<gem:Franvarouppgift>") == 3
    assert "Franvarouppgift" not in rattelse

    def without_franvaro(out: str) -> str:
      return re.sub(r"<gem:Skapad>[^<]*</gem:Skapad>", "", FRANVARO_BLOCK.sub("", out), count=1)

    assert without_franvaro(rattelse) == without_franvaro(first)


ZERO_TOTALS: dict[str, Any] = {"totalTax": 0, "totalAvgifterBasis": 0, "totalAvgifterAmount": 0, "avgifterByCategory": {}}


class TestNolldeklaration:
  def test_produces_an_hu_but_no_individuppgifter_for_an_empty_roster(self) -> None:
    out = generate_agi_xml(COMPANY, [], ZERO_TOTALS)
    assert '<Skatteverket omrade="Arbetsgivardeklaration"' in out
    assert "</Skatteverket>" in out
    assert '<gem:RedovisningsPeriod faltkod="006">202604</gem:RedovisningsPeriod>' in out
    assert '<gem:AgRegistreradId faltkod="201">165561234567</gem:AgRegistreradId>' in out
    assert "<gem:IU>" not in out
    assert "Franvarouppgift" not in out

  def test_omits_every_zero_hu_total_field(self) -> None:
    out = generate_agi_xml(COMPANY, [], ZERO_TOTALS)
    for code in ("497", "487", "499"):
      assert f'faltkod="{code}"' not in out

  def test_still_validates_required_company_data(self) -> None:
    with pytest.raises(AGIIncompleteDataError):
      generate_agi_xml({**COMPANY, "orgNumber": ""}, [], ZERO_TOTALS)
