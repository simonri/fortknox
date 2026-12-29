"""Port of src/lib/bolaget/owner-tax/__tests__/ku20-xml.test.ts (3)."""

from typing import Any, cast

import pytest
from api.corporate.capital.ku31_xml import KU31_NAMESPACE, file_org_number, luhn_valid
from api.corporate.owner_tax.ku20_xml import KU20_BLANKETT_NUMBER, Ku20FileInput, Ku20ValidationError, build_ku20_xml, validate_ku20_file


def _with_check(nine: str) -> str:
  return next(f"{nine}{digit}" for digit in range(10) if luhn_valid(f"{nine}{digit}"))


ORG = _with_check("556000000")
PERSON_1, PERSON_2, COORDINATION = (f"19{_with_check(nine)}" for nine in ("800101123", "750615234", "900171456"))


def recipient(**over: Any) -> dict[str, Any]:
  row = {"specification_number": 1, "identity": PERSON_1, "first_name": "Anna", "last_name": "Ek", "street": None, "postal_code": None}
  return {**row, "city": None, "interest": 8_000, "tax_withheld": 2_400, "delagare": True, **over}


def file(*recipients: dict[str, Any], **over: Any) -> Ku20FileInput:
  input_ = {
    "income_year": 2026,
    "payer_org_number": ORG,
    "payer_name": "Exempel AB",
    "contact": {"name": "Anna Ek", "phone": "+46701234567", "email": "anna@exempel.se"},
    "created_at": "2027-01-10T09:30:00",
    "program_name": "Accounted",
    "recipients": list(recipients),
  }
  return cast(Ku20FileInput, {**input_, **over})


class TestBuildKu20Xml:
  def test_writes_one_blankett_2323_per_recipient_in_the_ku31_envelope(self) -> None:
    bo = recipient(specification_number=2, identity=PERSON_2, first_name="Bo", tax_withheld=0, delagare=False, interest=1_200)
    xml = build_ku20_xml(file(recipient(), bo))
    assert xml.startswith('<?xml version="1.0" encoding="UTF-8" standalone="no"?>')
    assert f'xmlns="{KU31_NAMESPACE}"' in xml
    assert KU20_BLANKETT_NUMBER == "2323"
    assert xml.count('<ku:Blankett nummer="2323">') == 2
    first, second = (block.split("</ku:KU20>")[0] for block in xml.split("<ku:KU20>")[1:])
    for element in (
      '<ku:AvdragenSkatt faltkod="001">2400</ku:AvdragenSkatt>',
      '<ku:Delagare faltkod="061">1</ku:Delagare>',
      '<ku:Inkomstar faltkod="203">2026</ku:Inkomstar>',
      '<ku:RanteinkomstEjKonto faltkod="503">8000</ku:RanteinkomstEjKonto>',
      '<ku:Specifikationsnummer faltkod="570">1</ku:Specifikationsnummer>',
      f'<ku:Inkomsttagare faltkod="215">{PERSON_1}</ku:Inkomsttagare>',
      f'<ku:UppgiftslamnarId faltkod="201">{file_org_number(ORG)}</ku:UppgiftslamnarId>',
    ):
      assert element in first
    # No tax withheld and not a delägare: neither 001 nor 061 is written; 502 never is (control 071).
    assert 'faltkod="001"' not in second
    assert 'faltkod="061"' not in second
    assert 'faltkod="502"' not in xml
    assert 'faltkod="500"' not in xml
    assert xml.strip().endswith("</Skatteverket>")

  def test_a_samordningsnummer_carries_name_and_address_controls_142_146(self) -> None:
    issues = validate_ku20_file(file(recipient(identity=COORDINATION)))
    assert [i["code"] for i in issues] == ["KU20_ADDRESS_REQUIRED"]
    xml = build_ku20_xml(file(recipient(identity=COORDINATION, street="Storgatan 1", postal_code="11122", city="Stockholm")))
    assert '<ku:Gatuadress faltkod="218">Storgatan 1</ku:Gatuadress>' in xml

  def test_refuses_an_invalid_identity_tax_above_the_interest_a_duplicate_specification_number_or_no_contact(self) -> None:
    contact = {"name": "", "phone": "", "email": "nope"}
    issues = validate_ku20_file(file(recipient(identity="191212121213"), recipient(tax_withheld=9_000), contact=contact))
    assert sorted(i["code"] for i in issues) == [
      "KU20_CONTACT_EMAIL",
      "KU20_CONTACT_NAME",
      "KU20_CONTACT_PHONE",
      "KU20_IDENTITY_INVALID",
      "KU20_SPECIFICATION_DUPLICATE",
      "KU20_TAX",
    ]
    with pytest.raises(Ku20ValidationError):
      build_ku20_xml(file())
