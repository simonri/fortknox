"""Port of src/lib/salary/__tests__/ku10-generator.test.ts (4 cases): Skatteverket KU 12.0's identity contract.

The KU schema defines OrganisationsnummerTYPE as a 12-digit value with prefix `16`; UppgiftslamnarId is the exact
FK201 element name. The XSD intentionally does not validate the identity's check digit. The whole document is pinned
byte for byte by the parity fixture ku10_xml.
"""

import pytest
from api.salary.ku10_generator import KU10OrgNumberError, generate_ku10_xml


def _company(org_number: str) -> dict[str, object]:
  return {
    "orgNumber": org_number,
    "companyName": "Testbolaget AB",
    "year": 2026,
    "contactName": "Test Testsson",
    "contactPhone": "0700000000",
    "contactEmail": "test@example.com",
  }


class TestGenerateKU10XmlIdentityContract:
  @pytest.mark.parametrize("org_number", ["5560125790", "556012-5790", "556012 5790", "165560125790"])
  def test_emits_the_org_number_as_a_12_digit_organisation_identity(self, org_number: str) -> None:
    xml = generate_ku10_xml(_company(org_number), [])
    assert "<Organisationsnummer>165560125790</Organisationsnummer>" in xml
    assert "<UppgiftslamnarId>165560125790</UppgiftslamnarId>" in xml

  def test_uses_the_schema_element_name_instead_of_the_misspelled_legacy_tag(self) -> None:
    xml = generate_ku10_xml(_company("5560125790"), [])
    assert "UppgijftslamnareId" not in xml
    assert "UppgiftslamnareId" not in xml
    assert "UppgiftslamnarId" in xml

  @pytest.mark.parametrize(
    "org_number",
    [
      pytest.param("", id="missing"),
      pytest.param("55601", id="too short"),
      pytest.param("5560125790x", id="contains a stray character"),
      pytest.param("195560125790", id="has a non-organisation century prefix"),
      pytest.param("1100125790", id="has an invalid organisation-number group digit"),
      pytest.param("\u0665\u06656\u0660\u0661\u0662\u0665\u0667\u0669\u0660", id="has non-ASCII digits (JS \\d is ASCII)"),
    ],
  )
  def test_rejects_a_malformed_org_number(self, org_number: str) -> None:
    with pytest.raises(KU10OrgNumberError, match="organisationsnumret måste innehålla 10 siffror eller 12 siffror med prefixet 16"):
      generate_ku10_xml(_company(org_number), [])

  def test_does_not_add_check_digit_validation_that_the_ku_schema_does_not_perform(self) -> None:
    xml = generate_ku10_xml(_company("5560125791"), [])
    assert "<Organisationsnummer>165560125791</Organisationsnummer>" in xml
