"""Port of src/lib/salary/__tests__/agi-xml.test.ts (56 cases): generate_agi_xml (root, Avsandare, Blankettgemensamt,
HU, IU, the F-skatt FK125 IU, fail-fast on missing data, Frånvarouppgift, nolldeklaration) and
build_individuppgifter_snapshot. The TS mocked decryptPersonnummer; here the generator's decrypt is faked the same way.
Byte-exact output over random inputs is pinned separately by tests/parity/salary/agi_xml."""

import re
from typing import Any

import pytest
from api.salary.agi import xml_generator
from api.salary.agi.xml_generator import AGIIncompleteDataError, build_individuppgifter_snapshot, generate_agi_xml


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
    for line in xml().split("\n"):
      if "faltkod" in line:
        assert not re.search(r">0</", line)

  def test_escapes_xml_special_characters_in_contact_info(self) -> None:
    out = xml(company={**COMPANY, "contactName": "A&B <Admin>"})
    assert "A&B <Admin>" not in out
    assert "A&amp;B &lt;Admin&gt;" in out


F_SKATT_EMPLOYEE: dict[str, Any] = {
  "personnummer": "emp2_encrypted",
  "specificationNumber": 3,
  "grossSalary": 15000,
  "taxWithheld": 0,
  "avgifterBasis": 0,
  "underlag": "egenavgifter",
}


class TestFSkattPayeeIu:
  def test_emits_kontant_ersattning_ulag_ea_fk125(self) -> None:
    assert '<gem:KontantErsattningUlagEA faltkod="125">15000</gem:KontantErsattningUlagEA>' in xml(employees=[F_SKATT_EMPLOYEE])

  def test_emits_no_fk011_or_fk131_and_fk001_as_0_for_the_f_skatt_payment(self) -> None:
    out = xml(employees=[F_SKATT_EMPLOYEE])
    assert 'faltkod="011"' not in out
    assert 'faltkod="131"' not in out
    assert '<gem:AvdrPrelSkatt faltkod="001">0</gem:AvdrPrelSkatt>' in out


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


class TestBuildIndividuppgifterSnapshot:
  def test_builds_the_snapshot_without_a_personnummer(self) -> None:
    snapshot = build_individuppgifter_snapshot(EMPLOYEES)
    assert len(snapshot) == 2
    assert all("personnummer" not in s for s in snapshot)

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
    # The element group is not an element of the schema.
    assert "FranvaroChoice" not in block

  def test_omits_the_section_when_no_employee_has_absence_events(self) -> None:
    assert "Franvarouppgift" not in xml()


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
