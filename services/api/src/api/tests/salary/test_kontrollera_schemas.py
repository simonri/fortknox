"""Port of src/lib/salary/__tests__/kontrollera-schemas.test.ts (12 cases): AGIKontrolleraIUSchema's växa-stöd
fields (FK062/FK063), kostförmån without a field of its own, and an F-skatt payee's IU (FK123-FK128)."""

import re
from decimal import Decimal
from typing import Any

import pytest
from api.common.zod import safe_parse
from api.salary.agi import xml_generator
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


class TestKostformanHasNoField:
  """Skatteverket's schema and AGI API define no kostförmån property: kost is summed into FK012 / FK132 (#81)."""

  @pytest.mark.parametrize("field", ["kostformanUlagAG", "kostformanEjUlagSA"])
  def test_refuses_the_kostforman_fields_locally(self, field: str) -> None:
    parsed = safe_parse(AGIKontrolleraIUSchema, {**IU, field: 1200})
    assert parsed.success is False
    assert parsed.error.issues[0].code == "unrecognized_keys"

  def test_accepts_kost_declared_in_fk012_and_fk132(self) -> None:
    assert safe_parse(AGIKontrolleraIUSchema, {**IU, "skatteplOvrigaFormanerUlagAG": 1200}).success is True
    assert safe_parse(AGIKontrolleraIUSchema, {**IU, "skatteplOvrigaFormanerEjUlagSA": 1200}).success is True


COMPANY: dict[str, Any] = {
  "orgNumber": "556123-4567",
  "entityType": "aktiebolag",
  "companyName": "Test AB",
  "periodYear": 2026,
  "periodMonth": 9,
  "contactName": "Anna Admin",
  "contactPhone": "0701234567",
  "contactEmail": "anna@test.se",
}
TOTALS: dict[str, Any] = {"totalTax": 0, "totalAvgifterBasis": 0, "totalAvgifterAmount": 0, "avgifterByCategory": {}}
KRYSS = {
  "BostadsformanSmahusUlagAG",
  "BostadsformanEjSmahusUlagAG",
  "BostadsformanSmahusUlagEA",
  "BostadsformanEjSmahusUlagEA",
  "BostadsformanSmahusEjUlagSA",
  "BostadsformanEjSmahusEjUlagSA",
  "FormanHarJusterats",
  "Borttag",
}
IDENTITY_STRINGS = {"AgRegistreradId", "BetalningsmottagarId", "RedovisningsPeriod"}

F_SKATT_PAYEE: dict[str, Any] = {
  "personnummer": "encrypted",
  "specificationNumber": 3,
  "grossSalary": Decimal(15000),
  "taxWithheld": Decimal(0),
  "avgifterBasis": Decimal(0),
  "underlag": "egenavgifter",
  "benefitCar": Decimal(4000),
  "benefitFuel": Decimal(600),
  "housingBenefit": "smahus",
  "benefitOther": Decimal(5200),
  "benefitsAdjusted": True,
}


def _generated_iu_payload(employee: dict[str, Any]) -> dict[str, Any]:
  """A generated IU as its kontrollera JSON: the property is the XML element name with a lower-case first letter
  (Tjänstebeskrivning 8.2)."""
  xml = xml_generator.generate_agi_xml(COMPANY, [employee], TOTALS)
  iu = xml.split("<gem:IU>")[1].split("</gem:IU>")[0]
  payload: dict[str, Any] = {}
  for element, value in re.findall(r'<gem:(\w+) faltkod="\d+">([^<]*)</gem:\1>', iu):
    prop = element[0].lower() + element[1:]
    payload[prop] = value == "1" if element in KRYSS else value if element in IDENTITY_STRINGS else int(value)
  return payload


@pytest.fixture
def _decrypt(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(xml_generator, "decrypt_personnummer", lambda _encrypted: "198506159876")


@pytest.mark.usefixtures("_decrypt")
class TestFSkattPayee:
  """The AGI declares an F-skatt payee's pay in FK125 with benefits in FK126-FK128 and the housing flags FK123/FK124
  (#82): the pre-check accepts exactly what the generator writes (#91)."""

  def test_accepts_a_generated_iu_with_cash_car_fuel_and_housing(self) -> None:
    payload = _generated_iu_payload(F_SKATT_PAYEE)
    assert payload == {
      "agRegistreradId": "165561234567",
      "betalningsmottagarId": "198506159876",
      "redovisningsPeriod": "202609",
      "specifikationsnummer": 3,
      "kontantErsattningUlagEA": 15000,
      "avdrPrelSkatt": 0,
      "skatteplBilformanUlagEA": 4000,
      "drivmVidBilformanUlagEA": 600,
      "bostadsformanSmahusUlagEA": True,
      "skatteplOvrigaFormanerUlagEA": 5200,
      "formanHarJusterats": True,
    }
    assert safe_parse(AGIKontrolleraIUSchema, payload).success is True

  def test_accepts_the_ej_smahus_flag_and_a_cash_only_iu(self) -> None:
    ej_smahus = _generated_iu_payload({**F_SKATT_PAYEE, "housingBenefit": "ej_smahus"})
    benefits = ("benefitCar", "benefitFuel", "housingBenefit", "benefitOther")
    cash_only = _generated_iu_payload({**{k: v for k, v in F_SKATT_PAYEE.items() if k not in benefits}, "benefitsAdjusted": False})
    assert safe_parse(AGIKontrolleraIUSchema, ej_smahus).success is True
    assert safe_parse(AGIKontrolleraIUSchema, cash_only).success is True
    assert ej_smahus["bostadsformanEjSmahusUlagEA"] is True

  @pytest.mark.parametrize("underlag", ["arbetsgivaravgifter", "egenavgifter", "ej_socialavgifter"])
  def test_accepts_what_the_generator_writes_in_every_underlag_family(self, underlag: str) -> None:
    payload = _generated_iu_payload({**F_SKATT_PAYEE, "underlag": underlag, "taxWithheld": Decimal(4500)})
    assert safe_parse(AGIKontrolleraIUSchema, payload).success is True, payload

  @pytest.mark.parametrize(
    ("field", "value"),
    [
      pytest.param("kontantErsattningUlagEA", 15000.5, id="ore-in-FK125"),
      pytest.param("skatteplBilformanUlagEA", -4000, id="negative-FK127"),
      pytest.param("drivmVidBilformanUlagEA", "600", id="FK128-as-string"),
      pytest.param("bostadsformanSmahusUlagEA", 5200, id="FK123-as-amount"),
      pytest.param("bostadsformanEjSmahusUlagEA", "ja", id="FK124-as-string"),
      pytest.param("skatteplOvrigaFormanerUlagEA", 10_000_000_000, id="FK126-above-BELOPP10"),
    ],
  )
  def test_refuses_a_malformed_iu_locally(self, field: str, value: Any) -> None:
    parsed = safe_parse(AGIKontrolleraIUSchema, {**_generated_iu_payload(F_SKATT_PAYEE), field: value})
    assert parsed.success is False
    assert field in [i.path[0] for i in parsed.error.issues if i.path]

  def test_refuses_a_misspelt_ulag_ea_property_as_unknown(self) -> None:
    parsed = safe_parse(AGIKontrolleraIUSchema, {**IU, "kontantErsattningUlagEa": 15000})
    assert parsed.success is False
    assert parsed.error.issues[0].code == "unrecognized_keys"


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
