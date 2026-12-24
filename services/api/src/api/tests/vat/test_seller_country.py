"""Where the seller of a purchase is (port of src/lib/vat/__tests__/seller-country.test.ts, ported ahead by
banking.delta.17)."""

import pytest
from api.vat.seller_country import country_from_address, looks_foreign, seller_country, supplier_type_for_region, swedish_vat_number_abroad

NOTHING = {"country": None, "region": None, "source": None}
FOREIGN_SE = "SE502012345601"
SWEDISH = "SE556677889901"


def country(**identity: str) -> dict:
  return dict(seller_country(identity))


def abroad(vat_number: str, address: str | None = None) -> str | None:
  return swedish_vat_number_abroad({"vatNumber": vat_number, "address": address})


class TestSellerCountry:
  def test_reads_the_vat_numbers_prefix_first(self):
    assert country(vatNumber="IE3668997OH", address="San Francisco, CA 94107") == {"country": "IE", "region": "eu", "source": "vat_number"}
    assert country(vatNumber=SWEDISH) == {"country": "SE", "region": "se", "source": "vat_number"}
    assert country(vatNumber="EL094014201") == {"country": "GR", "region": "eu", "source": "vat_number"}

  def test_takes_no_country_from_a_value_that_is_not_its_member_states_vat_number(self):
    # crm#1411: a US seller's VAT-code label.
    assert country(vatNumber="SESL000D", address="101 Townsend St, San Francisco, CA 94107") == {"country": "US", "region": "non_eu", "source": "address"}
    assert country(vatNumber="SESL000D") == NOTHING
    assert country(vatNumber="SE5566778899", orgNumber="5566778899") == {"country": "SE", "region": "se", "source": "org_number"}

  def test_counts_the_united_kingdom_norway_and_switzerland_outside_the_eu(self):
    assert country(vatNumber="GB123456789")["region"] == "non_eu"
    assert country(vatNumber="NO923609016MVA")["region"] == "non_eu"
    assert country(vatNumber="XI123456789") == {"country": "GB", "region": "non_eu", "source": "vat_number"}
    assert country(iban="CH93 0076 2011 6238 5295 7") == {"country": "CH", "region": "non_eu", "source": "iban"}

  def test_then_the_iban_then_a_swedish_org_number(self):
    assert country(iban="DE89 3704 0044 0532 0130 00", orgNumber="5566778899") == {"country": "DE", "region": "eu", "source": "iban"}
    assert country(orgNumber="556677-8899", address="1 Main St, Dublin, Ireland") == {"country": "SE", "region": "se", "source": "org_number"}

  def test_then_the_address(self):
    assert country(address="2261 Market Street #4512, San Francisco, CA 94114") == {"country": "US", "region": "non_eu", "source": "address"}
    assert country(address="Unter den Linden 77, 10117 Berlin, Tyskland") == {"country": "DE", "region": "eu", "source": "address"}

  def test_answers_nothing_when_nothing_names_a_country(self):
    assert country(address="Box 12") == NOTHING
    assert seller_country(None) == NOTHING


class TestASwedishVatNumberBesideAnAddressAbroad:
  SINGAPORE = {"vatNumber": FOREIGN_SE, "address": "1 Example Road\nSingapore 123456\nSingapore"}

  def test_decides_no_country(self):
    assert seller_country(self.SINGAPORE) == NOTHING
    assert seller_country({**self.SINGAPORE, "iban": "SE45 5000 0000 0583 9825 7466"}) == NOTHING

  def test_names_the_addresss_country(self):
    assert swedish_vat_number_abroad(self.SINGAPORE) == "SG"
    assert abroad(FOREIGN_SE, "One Microsoft Place, Dublin 18, Ireland") == "IE"

  def test_leaves_a_swedish_vat_number_with_a_swedish_address_or_none_swedish(self):
    assert abroad(SWEDISH, "Storgatan 1, 111 22 Stockholm, Sverige") is None
    assert abroad(SWEDISH, "Storgatan 1, 111 22 Stockholm") is None
    assert abroad(SWEDISH) is None
    assert country(vatNumber=SWEDISH, address="Storgatan 1, 111 22 Stockholm") == {"country": "SE", "region": "se", "source": "vat_number"}

  def test_reads_the_country_code_a_peppol_delivery_ends_the_address_with(self):
    assert abroad(FOREIGN_SE, "Hauptstr. 1, 10117 Berlin, DE") == "DE"
    assert abroad(SWEDISH, "Storgatan 1, 111 22 Stockholm") is None

  def test_takes_no_country_inside_a_swedish_address(self):
    # A person, a street, or a country after Sweden.
    assert abroad(SWEDISH, "c/o Israel Andersson, Storgatan 1, 111 22 Stockholm") is None
    assert abroad(SWEDISH, "Danmark 1, 755 91 Uppsala") is None
    assert abroad(SWEDISH, "Mässans gata 1, 411 19 Göteborg, Sweden. Offices in Oslo, Norway") is None
    assert country(vatNumber=SWEDISH, address="c/o Israel Andersson, Storgatan 1, 111 22 Stockholm") == {
      "country": "SE",
      "region": "se",
      "source": "vat_number",
    }

  def test_lets_a_postcode_follow_the_country_letters_in_it_included(self):
    assert abroad(FOREIGN_SE, "Example Strasse 2, Berlin, Germany 10117") == "DE"
    assert abroad(FOREIGN_SE, "10 Example Road, London, United Kingdom SW1A 1AA") == "GB"
    assert abroad(FOREIGN_SE, "1 Example Street, Dublin, Ireland D02 X285") == "IE"
    assert abroad(FOREIGN_SE, "Voorbeeldstraat 1, Amsterdam, Netherlands 1011 AB.") == "NL"
    assert abroad(FOREIGN_SE, "1 Example Way\nCupertino, CA\nUSA 95014-2083") == "US"

  def test_takes_no_prose_after_a_country_for_a_postcode(self):
    assert abroad(SWEDISH, "Storgatan 1, 111 22 Stockholm, Norge AB") is None
    assert abroad(SWEDISH, "Kina 5 12345 Ankeby") is None

  @pytest.mark.parametrize(
    ("address", "expected"),
    [
      ("10 Example Street, London EC1A 1BB, UK", "GB"),
      ("Office 1, Example Tower, Dubai, UAE", "AE"),
      ("1 Example Road, Central, Hong Kong SAR", "HK"),
      ("Voorbeeldstraat 1, 1011 AB Amsterdam, Nederland", "NL"),
      ("Calle Ejemplo 1, 28001 Madrid, España", "ES"),
      ("ul. Przykładowa 1, 00-001 Warszawa, Polska", "PL"),
      ("1 Jalan Contoh, 50000 Kuala Lumpur, Malaysia", "MY"),
      ("1 Example Road, Taipei 110, Taiwan", "TW"),
      ("1 Example Street, Riyadh 12345, Saudi Arabia", "SA"),
      ("1 Example Street, Doha, Qatar", "QA"),
      ("1 Example Street, 10117 Berlin, DEUTSCHLAND", "DE"),
    ],
  )
  def test_reads_a_printed_country_as_abroad(self, address: str, expected: str):
    assert abroad(FOREIGN_SE, address) == expected
    assert country(vatNumber=FOREIGN_SE, address=address) == NOTHING

  def test_reads_the_country_before_a_phone_number_an_email_or_a_web_address(self):
    assert abroad(FOREIGN_SE, "1 Example Road, Singapore 123456, Tel +65 6123 4567") == "SG"
    assert abroad(FOREIGN_SE, "1 Example Road\nSingapore 123456\n+65 6123 4567") == "SG"
    assert abroad(FOREIGN_SE, "1 Example Road, Kuala Lumpur, Malaysia\nbilling@example.com\nwww.example.com") == "MY"
    assert abroad(FOREIGN_SE, "1 Example Street, Tel Aviv, Israel") == "IL"

  @pytest.mark.parametrize(
    ("address", "expected"),
    [
      ("Example Ltd, Tel: +44 20 7946 0000, London, UK", "GB"),
      ("1 Example Road, Singapore 123456, Ph. +65 6123 4567", "SG"),
      ("1 Example Road, Kuala Lumpur, Malaysia, Email: billing@example.com", "MY"),
      ("1 Example Road, Kuala Lumpur, Malaysia\nVAT: SE502012345601", "MY"),
      ("10 Example Street, London, U.K.", "GB"),
      ("Office 1, Dubai, U.A.E.", "AE"),
      ("Beispielstrasse 1, 8001 Zürich, Schweiz/Suisse", "CH"),
      ("Rue Exemple 1, 1000 Bruxelles, Belgique", "BE"),
      ("Eksempelveien 1, 0150 Oslo, Norway (NO)", "NO"),
      ("Beispielstr. 1, 10117 Berlin, Germany - DE", "DE"),
    ],
  )
  def test_reads_a_country_among_contact_details_or_written_twice(self, address: str, expected: str):
    assert abroad(FOREIGN_SE, address) == expected

  def test_reads_a_country_beside_a_postcode_in_another_scripts_digits(self):
    assert abroad(FOREIGN_SE, "1 Example Street, Cairo\n١١٥١١ مصر") == "EG"

  def test_takes_no_floor_giro_or_box_beside_a_number_for_a_country_code(self):
    assert abroad(SWEDISH, "Kungsgatan 12, 4 tr") is None
    assert abroad(SWEDISH, "Storgatan 1, 111 22 Stockholm, 2 tr") is None
    assert abroad(SWEDISH, "Storgatan 1, 111 22 Stockholm, BG 5050-1055") is None
    assert abroad(SWEDISH, "Storgatan 1, 111 22 Stockholm, PG 12 34 56-7") is None
    assert abroad(SWEDISH, "Storgatan 1, Pl 3") is None
    assert country(vatNumber=SWEDISH, address="Kungsgatan 12, 4 tr") == {"country": "SE", "region": "se", "source": "vat_number"}

  def test_still_takes_no_country_from_a_swedish_address_that_ends_in_contact_details_or_a_town(self):
    assert abroad(SWEDISH, "Storgatan 1, 111 22 Stockholm, Tel 08-123 45 67") is None
    assert abroad(SWEDISH, "Storgatan 1, Stockholm, 111 22") is None
    assert abroad(SWEDISH, "Storgatan 1, 111 22 Stockholm, info@example.se") is None
    assert abroad(SWEDISH, "Box 1, 755 91 Uppsala, SE") is None

  def test_is_about_a_swedish_number_only(self):
    assert abroad("IE3668997OH", "San Francisco, CA 94107") is None
    assert country(vatNumber="IE3668997OH", address="San Francisco, CA 94107")["source"] == "vat_number"


class TestCountryFromAddress:
  def test_lets_the_last_country_named_win(self):
    assert country_from_address("Ireland Road 4, London, United Kingdom") == "GB"

  def test_never_counts_a_name_inside_a_longer_one(self):
    assert country_from_address("1 Harbour Lane, Belfast, Northern Ireland") == "GB"

  def test_reads_a_us_state_by_its_two_letters_before_a_zip_or_by_name(self):
    assert country_from_address("500 Howard St, San Francisco, CA 94105-3000") == "US"
    assert country_from_address("100 Congress Ave, Austin, Texas 78701") == "US"
    # Georgia before a ZIP is the state, never the country.
    assert country_from_address("1 Example St, Atlanta, Georgia 30303") == "US"
    assert abroad(FOREIGN_SE, "1 Example St, Atlanta, Georgia 30303") == "US"
    assert country_from_address("Washington Street 4") is None

  def test_reads_swedish_and_english_names(self):
    assert country_from_address("Storgatan 1, 111 22 Stockholm, Sverige") == "SE"
    assert country_from_address("Karl Johans gate 1, Oslo, Norge") == "NO"
    assert country_from_address("Rue de Rivoli 1, Paris, France") == "FR"

  def test_a_street_named_after_a_country_in_a_us_address(self):
    assert country_from_address("1 Ireland Ave, Boston, MA 02110") == "US"

  def test_a_us_state_that_contains_a_countrys_name(self):
    assert country_from_address("100 Main St, Santa Fe, New Mexico 87501") == "US"

  def test_an_english_island_for_iceland(self):
    assert country_from_address("30-30 Thomson Ave, Long Island City, NY 11101") == "US"

  def test_a_german_postcode_with_its_country_prefix_for_delaware(self):
    assert country_from_address("Unter den Linden 77, DE 10117 Berlin") is None


class TestLooksForeign:
  def test_a_foreign_currency_or_an_address_that_does_not_read_swedish(self):
    assert looks_foreign("USD", None) is True
    assert looks_foreign("SEK", "12 Harbour Road, Unit 4") is True

  def test_a_kronor_document_with_a_swedish_address_or_none(self):
    assert looks_foreign("SEK", "Storgatan 1, 111 22 Stockholm") is False
    assert looks_foreign("SEK", "Drottninggatan 5, Göteborg") is False
    assert looks_foreign("SEK", None) is False


def test_supplier_type_for_region_maps_the_regions_onto_supplier_type():
  assert supplier_type_for_region("se") == "swedish_business"
  assert supplier_type_for_region("eu") == "eu_business"
  assert supplier_type_for_region("non_eu") == "non_eu_business"
