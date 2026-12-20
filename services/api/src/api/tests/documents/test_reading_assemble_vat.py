"""Port of src/lib/documents/reading/__tests__/assemble-vat.test.ts: the seller VAT identifier and country off an
extraction."""

import pytest
from api.documents.reading.assemble import country_from_vat_identifier, project_extraction
from api.tests.documents.reading_fixtures import fake_seller_country


class TestTheSellerVatIdentifierAndCountryOffAnExtraction:
  """crm#1411"""

  def test_neither_shows_a_vat_code_label_as_the_seller_vat_number_nor_takes_the_country_from_it(self) -> None:
    values = project_extraction({"supplier": {"name": "Synthetic Hosting Inc.", "vatNumber": "SESL000D"}})

    assert values["seller_name"] == "Synthetic Hosting Inc."
    assert "seller_vat_identifier" not in values
    assert "seller_country_code" not in values
    assert country_from_vat_identifier("SESL000D") is None

  def test_keeps_a_real_vat_number_and_its_country(self) -> None:
    values = project_extraction({"supplier": {"vatNumber": "SE556677889901"}})

    assert values["seller_vat_identifier"] == "SE556677889901"
    assert values["seller_country_code"] == "SE"
    assert country_from_vat_identifier("EL094014201") == "GR"
    assert country_from_vat_identifier("GB123456789") == "GB"


class TestTheSellerCountryOfASwedishVatNumberBesideAnAddressAbroad:
  @pytest.mark.needs_stub("api.vat.service.swedish_vat_number_abroad")
  def test_shows_the_addresss_country_not_sweden(self) -> None:
    values = project_extraction({"supplier": {"vatNumber": "SE502012345601", "address": "1 Example Road\nSingapore 123456\nSingapore"}})

    assert values["seller_vat_identifier"] == "SE502012345601"
    assert values["seller_country_code"] == "SG"

  def test_keeps_sweden_for_a_swedish_vat_number_with_a_swedish_address(self, monkeypatch: pytest.MonkeyPatch) -> None:
    # vat's answer for a Swedish address is null; faked only while vat's stub stands.
    fake_seller_country(monkeypatch)
    values = project_extraction({"supplier": {"vatNumber": "SE556677889901", "address": "Storgatan 1, 111 22 Stockholm"}})

    assert values["seller_country_code"] == "SE"
