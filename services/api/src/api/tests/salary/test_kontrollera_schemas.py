"""Port of src/lib/salary/__tests__/kontrollera-schemas.test.ts (5 cases): the växa-stöd fields (FK062/FK063) of
AGIKontrolleraIUSchema."""

from typing import Any

from api.common.zod import safe_parse
from api.salary.agi.kontrollera_schemas import AGIKontrolleraHUSchema, AGIKontrolleraIUSchema

IU: dict[str, Any] = {
  "agRegistreradId": "165560000167",
  "redovisningsPeriod": "202609",
  "betalningsmottagarId": "198001019876",
  "specifikationsnummer": 1,
  "kontantErsattningUlagAG": 35000,
  "avdrPrelSkatt": 8200,
}


class TestVaxaStodFields:
  def test_refuses_vaxa_stod_from_202601_with_the_rule_in_swedish(self) -> None:
    parsed = safe_parse(AGIKontrolleraIUSchema, {**IU, "redovisningsPeriod": "202601", "vaxaStod": True})
    assert parsed.success is False
    issues = parsed.error.issues
    assert len(issues) == 1
    assert issues[0].path == ["vaxaStod"]
    assert "redovisas inte i arbetsgivardeklarationen från redovisningsperiod 202601" in issues[0].message
    assert "ansök om återbetalning" in issues[0].message

  def test_refuses_forsta_anstalld_for_a_later_period_too(self) -> None:
    parsed = safe_parse(AGIKontrolleraIUSchema, {**IU, "forstaAnstalld": True})
    assert parsed.success is False
    assert [i.path for i in parsed.error.issues] == [["forstaAnstalld"]]

  def test_accepts_an_explicit_false_and_an_iu_without_the_fields(self) -> None:
    assert safe_parse(AGIKontrolleraIUSchema, {**IU, "vaxaStod": False, "forstaAnstalld": False}).success is True
    assert safe_parse(AGIKontrolleraIUSchema, IU).success is True

  def test_still_accepts_the_fields_for_202512_the_last_valid_period(self) -> None:
    assert safe_parse(AGIKontrolleraIUSchema, {**IU, "redovisningsPeriod": "202512", "vaxaStod": True}).success is True
    assert safe_parse(AGIKontrolleraIUSchema, {**IU, "redovisningsPeriod": "202512", "forstaAnstalld": True}).success is True

  def test_keeps_them_mutually_exclusive_in_the_periods_they_were_valid_in(self) -> None:
    parsed = safe_parse(AGIKontrolleraIUSchema, {**IU, "redovisningsPeriod": "202512", "forstaAnstalld": True, "vaxaStod": True})
    assert parsed.success is False
    assert "ömsesidigt uteslutande" in parsed.error.issues[0].message


class TestStrictness:
  """Not in the TS test: the strict() guard and the field checks the schema's comment promises."""

  def test_refuses_an_unknown_property(self) -> None:
    parsed = safe_parse(AGIKontrolleraIUSchema, {**IU, "personnummer": "190101010101"})
    assert parsed.success is False
    assert parsed.error.issues[0].code == "unrecognized_keys"

  def test_refuses_a_bogus_identitet_and_an_early_period(self) -> None:
    parsed = safe_parse(AGIKontrolleraHUSchema, {"agRegistreradId": "5561234567", "redovisningsPeriod": "201806"})
    assert parsed.success is False
    assert [(i.path, i.message) for i in parsed.error.issues] == [
      (["agRegistreradId"], "Förväntat 12-siffrigt IDENTITET (orgnr eller personnummer)."),
      (["redovisningsPeriod"], "Redovisningsperioden är tidigare än 201807 (AGI API minimum)."),
    ]

  def test_refuses_a_fractional_or_negative_amount(self) -> None:
    assert safe_parse(AGIKontrolleraHUSchema, {"agRegistreradId": "165560000167", "redovisningsPeriod": "202609", "summaSkatteavdr": 1.5}).success is False
    assert safe_parse(AGIKontrolleraHUSchema, {"agRegistreradId": "165560000167", "redovisningsPeriod": "202609", "summaArbAvgSlf": -1}).success is False
