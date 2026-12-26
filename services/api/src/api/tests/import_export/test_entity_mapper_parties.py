"""Port of the customer and supplier suites of src/extensions/general/arcim-migration/lib/__tests__/: entity-mapper-
country-type, -customer-metadata, -customer-number, -customer-type, -personal-number, -supplier-bank and
-supplier-default-account. A provider's DTO is what Accounted's own mapper made of the payload (provider_dtos)."""

import json
import re
from typing import Any

import pytest
from api.migration_providers.entity_mapper import (
  customer_identity_columns,
  fits_personal_number_column,
  infer_type_from_party,
  invoice_stub_customer_type,
  map_customer,
  map_supplier,
  party_country,
  proposed_expense_account,
  provider_customer_number,
  supplier_bank_account,
)
from api.migration_providers.fortnox_mapper import map_fortnox_to_supplier
from api.salary.personnummer import decrypt_personnummer
from api.tests.import_export.provider_dtos import provider_dto
from api.tests.import_export.provider_wires import WIRES
from api.transactions.payments.supplier_payee import resolve_supplier_payee

CIPHERTEXT = re.compile(r"[0-9a-f]{76,255}")


def _party(number: str | None = None, country: str | None = None, name: str = "Test Kund") -> dict[str, Any]:
  return {
    "name": name,
    "identifications": [{"schemeId": "SE:ORGNR", "id": number}] if number else [],
    "postalAddress": None if country is None else {"countryCode": country},
  }


def _customer(number: str | None = None, country: str | None = None, name: str = "Test Kund", **over: Any) -> dict[str, Any]:
  return {"id": "1", "customerNumber": "1", "active": True, "party": _party(number, country, name), "defaultPaymentTermsDays": 30, **over}


def _map(*args: Any, **over: Any) -> dict[str, Any]:
  return map_customer(_customer(*args, **over), "u", "c")


def _supplier(**over: Any) -> dict[str, Any]:
  return {"id": "7", "supplierNumber": "7", "active": True, "party": {"name": "Leverantör AB", "identifications": []}, **over}


def _map_supplier(dto: dict[str, Any], active_accounts: Any = ()) -> dict[str, Any]:
  return map_supplier(dto, "u", "c", active_accounts)


# ── entity-mapper-country-type.test.ts ────────────────────────────────────────────────────────────────────────────


class TestPartyCountry:
  @pytest.mark.parametrize(
    ("raw", "code"),
    [
      ("SE", "SE"),
      ("se", "SE"),
      (" SE ", "SE"),
      ("Sverige", "SE"),
      ("SVERIGE", "SE"),
      ("sverige ", "SE"),
      ("Sweden", "SE"),
      ("SWE", "SE"),
      ("swe", "SE"),
      ("Tyskland", "DE"),
      ("Germany", "DE"),
      ("EL", "GR"),
      ("Norge", "NO"),
      ("Norway", "NO"),
    ],
  )
  def test_reads_a_code_or_a_name(self, raw: str, code: str) -> None:
    assert party_country(raw) == code

  def test_treats_an_empty_value_as_no_country(self) -> None:
    assert [party_country(raw) for raw in ("", "   ", None)] == [None, None, None]

  def test_keeps_a_value_nothing_maps_as_written_trimmed(self) -> None:
    assert party_country(" Argentina ") == "Argentina"


class TestInferTypeFromPartyByCountry:
  @pytest.mark.parametrize("country", ["SE", "se", "Sverige", "SVERIGE", "Sweden", "SWE"])
  def test_a_swedish_country_is_swedish_business(self, country: str) -> None:
    assert infer_type_from_party(_party(country=country)) == "swedish_business"

  @pytest.mark.parametrize("country", ["Tyskland", "Germany", "DE", "Estonia", "Danmark", "EL"])
  def test_an_eu_country_is_eu_business(self, country: str) -> None:
    assert infer_type_from_party(_party(country=country)) == "eu_business"

  @pytest.mark.parametrize("country", ["Norge", "Norway", "NO", "USA", "GB"])
  def test_a_country_outside_the_eu_is_non_eu_business(self, country: str) -> None:
    assert infer_type_from_party(_party(country=country)) == "non_eu_business"

  def test_still_reads_a_country_nothing_maps_as_foreign(self) -> None:
    assert infer_type_from_party(_party(country="Argentina")) == "non_eu_business"

  def test_falls_through_to_the_number_when_the_country_is_empty(self) -> None:
    assert infer_type_from_party(_party("556055-1234", "")) == "swedish_business"
    assert infer_type_from_party(_party("12345678", "  ")) == "non_eu_business"
    assert infer_type_from_party(_party()) == "swedish_business"

  def test_lets_the_vat_number_win_over_the_country(self) -> None:
    assert infer_type_from_party(_party(country="Sverige"), "DE123456789") == "eu_business"
    assert infer_type_from_party(_party(country="Tyskland"), "SE556055123401") == "swedish_business"


class TestASwedishPartyFromEveryProvider:
  @pytest.mark.parametrize("wire", [name for name in WIRES if name.startswith("se_customer_")])
  def test_customer(self, wire: str) -> None:
    row = map_customer(provider_dto(wire), "u", "c")
    assert (row["customer_type"], row["country"]) == ("swedish_business", "SE")

  @pytest.mark.parametrize("wire", [name for name in WIRES if name.startswith("se_supplier_")])
  def test_supplier(self, wire: str) -> None:
    row = _map_supplier(provider_dto(wire))
    assert (row["supplier_type"], row["country"]) == ("swedish_business", "SE")

  def test_an_invoice_customer_stub(self) -> None:
    """Fortnox writes the country on the invoice by name."""
    customer = provider_dto("fortnox_invoice_customer")["customer"]
    assert invoice_stub_customer_type(customer) == "swedish_business"
    assert infer_type_from_party(customer) == "swedish_business"
    assert party_country(customer["postalAddress"]["countryCode"]) == "SE"

  def test_a_foreign_party_keeps_its_foreign_type(self) -> None:
    customer = map_customer(provider_dto("de_customer_fortnox"), "u", "c")
    assert (customer["customer_type"], customer["country"]) == ("eu_business", "DE")
    supplier = _map_supplier(provider_dto("no_supplier_fortnox"))
    assert (supplier["supplier_type"], supplier["country"]) == ("non_eu_business", "NO")

  def test_a_fortnox_supplier_record_is_typed_by_its_country_code(self) -> None:
    """crm#1436: a name no reader knows used to be typed foreign outside the EU; the record's ISO code says Germany."""
    supplier = _map_supplier(provider_dto("de_supplier_fortnox"))
    assert (supplier["supplier_type"], supplier["country"]) == ("eu_business", "DE")

  def test_stores_no_country_for_an_empty_one(self) -> None:
    row = map_customer(provider_dto("customer_empty_country"), "u", "c")
    assert (row["country"], row["customer_type"]) == (None, "swedish_business")

  def test_a_visma_customer_is_typed_by_its_invoice_country_code(self) -> None:
    row = map_customer(provider_dto("de_customer_visma"), "u", "c")
    assert (row["customer_type"], row["country"]) == ("eu_business", "DE")


# ── entity-mapper-customer-metadata.test.ts ───────────────────────────────────────────────────────────────────────


class TestCustomerMetadata:
  def test_maps_contact_person_and_customer_specific_invoice_recipients(self) -> None:
    dto = _customer(type="company", invoiceEmailCcAddresses=["finance@example.test"], invoiceEmailBccAddresses=["archive@example.test"])
    dto["party"]["contact"] = {"name": "Anna Andersson", "email": "invoice@example.test"}
    row = map_customer(dto, "user-1", "company-1")
    assert row["contact_person"] == "Anna Andersson"
    assert row["email"] == "invoice@example.test"
    assert row["invoice_email_cc_addresses"] == ["finance@example.test"]
    assert row["invoice_email_bcc_addresses"] == ["archive@example.test"]

  def test_uses_none_for_provider_fields_that_were_not_supplied(self) -> None:
    row = _map()
    assert [row[c] for c in ("contact_person", "invoice_email_cc_addresses", "invoice_email_bcc_addresses")] == [None] * 3

  @pytest.mark.parametrize(("days", "expected"), [(0, 0), (10, 10), (365, 365), (None, 30), (float("nan"), 30), (10.5, 30), (-1, 30), (400, 30)])
  def test_imports_stated_payment_terms(self, days: Any, expected: int) -> None:
    assert _map(defaultPaymentTermsDays=days)["default_payment_terms"] == expected


# ── entity-mapper-customer-number.test.ts ─────────────────────────────────────────────────────────────────────────


def _number(provider: str, wire: str) -> Any:
  return map_customer(provider_dto(wire), "u", "c", provider)["customer_number"]


class TestCustomerNumber:
  def test_writes_fortnoxs_and_vismas_customer_number(self) -> None:
    assert _number("fortnox", "number_fortnox") == "1001"
    assert _number("visma", "number_visma") == "27"

  def test_writes_brioxs_customer_number_never_its_id(self) -> None:
    assert _number("briox", "number_briox") == "K-12"
    assert _number("briox", "no_number_briox") is None

  def test_writes_bokios_customer_number_never_the_record_id(self) -> None:
    assert provider_dto("number_bokio")["customerNumber"] == "55c899c5-82b2-47fa-9c51-e35fc9b26443"
    assert _number("bokio", "number_bokio") == "17"
    assert _number("bokio", "no_number_bokio") is None

  def test_writes_none_for_a_provider_whose_id_is_not_known_to_be_the_number(self) -> None:
    assert _number("bjornlunden", "number_bjornlunden") is None
    assert _number("wint", "number_wint") is None

  def test_writes_none_without_a_provider_and_for_a_stub_without_a_number(self) -> None:
    assert map_customer(provider_dto("number_fortnox"), "u", "c")["customer_number"] is None
    assert map_customer(_customer(customerNumber=""), "u", "c", "fortnox")["customer_number"] is None


class TestProviderCustomerNumber:
  def test_trims_and_reads_a_blank_number_as_none(self) -> None:
    assert provider_customer_number("fortnox", _customer(customerNumber="  1001 ")) == "1001"
    assert provider_customer_number("fortnox", _customer(customerNumber="   ")) is None

  def test_leaves_out_a_number_longer_than_the_form_accepts(self) -> None:
    assert provider_customer_number("fortnox", _customer(customerNumber="9" * 32)) == "9" * 32
    assert provider_customer_number("fortnox", _customer(customerNumber="9" * 33)) is None

  def test_reads_a_number_a_provider_sends_as_a_json_number(self) -> None:
    assert provider_customer_number("bokio", _customer(_raw={"customerNumber": 17})) == "17"
    assert provider_customer_number("briox", _customer(_raw={"customernumber": 5})) == "5"


# ── entity-mapper-customer-type.test.ts ───────────────────────────────────────────────────────────────────────────


class TestTypeInferenceAndIdentityRouting:
  def test_a_company_with_its_16_prefix_is_swedish(self) -> None:
    assert _map("165566778899", type="company")["customer_type"] == "swedish_business"
    assert invoice_stub_customer_type(_party("16556677-8899")) == "swedish_business"

  def test_a_swedish_vat_number_in_the_org_number_field_is_swedish(self) -> None:
    assert _map("556677889901", type="company")["customer_type"] == "swedish_business"
    assert invoice_stub_customer_type(_party("556677889901")) == "swedish_business"
    assert _map("SE556677889901", type="company")["customer_type"] == "swedish_business"
    assert invoice_stub_customer_type(_party("se 5566778899 01")) == "swedish_business"

  def test_a_12_digit_number_that_is_no_swedish_number_stays_foreign(self) -> None:
    assert _map("556677889902", type="company")["customer_type"] == "non_eu_business"
    assert _map("836677889901", type="company")["customer_type"] == "non_eu_business"

  def test_a_12_digit_personnummer_typed_company_is_swedish_business(self) -> None:
    row = _map("19121212-1212", type="company")
    assert (row["customer_type"], row["org_number"], row["personal_number"]) == ("swedish_business", "19121212-1212", None)

  def test_provider_type_private_encrypts_the_personnummer(self) -> None:
    row = _map("930722-3207", type="private")
    assert (row["customer_type"], row["org_number"]) == ("individual", None)
    assert CIPHERTEXT.fullmatch(row["personal_number"])
    assert decrypt_personnummer(row["personal_number"]) == "930722-3207"

  def test_leaves_personal_number_none_for_a_business(self) -> None:
    assert _map("556055-1234", type="company")["personal_number"] is None

  def test_a_10_digit_personnummer_typed_company_is_swedish_business(self) -> None:
    row = _map("930722-3207", type="company")
    assert (row["customer_type"], row["org_number"]) == ("swedish_business", "930722-3207")

  def test_a_10_digit_org_number_is_swedish_business(self) -> None:
    assert _map("556055-1234", type="company")["customer_type"] == "swedish_business"

  def test_a_number_not_in_swedish_format_is_non_eu_business(self) -> None:
    assert _map("12345678", type="company")["customer_type"] == "non_eu_business"

  def test_an_eu_vat_prefix_wins_over_number_heuristics(self) -> None:
    assert _map(type="company", vatNumber="DE123456789")["customer_type"] == "eu_business"


class TestAnUntypedInvoiceStub:
  def test_stores_a_12_digit_personnummer_encrypted_never_in_org_number(self) -> None:
    row = _map("19850101-1234", name="Anna Andersson")
    assert (row["customer_type"], row["org_number"]) == ("individual", None)
    assert CIPHERTEXT.fullmatch(row["personal_number"])
    assert decrypt_personnummer(row["personal_number"]) == "19850101-1234"
    assert "1985010" not in json.dumps(row)

  def test_a_10_digit_personnummer_in_sverige_is_a_privatperson_too(self) -> None:
    row = _map("850101-1234", "Sverige")
    assert (row["customer_type"], row["org_number"]) == ("individual", None)
    assert decrypt_personnummer(row["personal_number"]) == "850101-1234"

  def test_treats_a_samordningsnummer_the_same_way(self) -> None:
    row = _map("850161-1234")
    assert (row["customer_type"], row["org_number"]) == ("individual", None)

  def test_keeps_an_organisationsnummer_on_a_business_unencrypted(self) -> None:
    row = _map("556055-1234")
    assert (row["customer_type"], row["org_number"], row["personal_number"]) == ("swedish_business", "556055-1234", None)
    # The 16-prefixed 12-digit form is an organisationsnummer, not a person.
    prefixed = _map("165560551234")
    assert prefixed["customer_type"] != "individual"
    assert (prefixed["org_number"], prefixed["personal_number"]) == ("165560551234", None)

  def test_keeps_a_personnummer_with_a_vat_number_on_a_business(self) -> None:
    row = _map("850101-1234", vatNumber="SE850101123401")
    assert (row["customer_type"], row["org_number"], row["personal_number"]) == ("swedish_business", "850101-1234", None)

  def test_leaves_a_number_under_a_foreign_country_to_the_foreign_rules(self) -> None:
    row = _map("850101-1234", "NO")
    assert (row["customer_type"], row["personal_number"]) == ("non_eu_business", None)

  def test_a_record_the_source_typed_company_keeps_its_personnummer_as_org_number(self) -> None:
    row = _map("850101-1234", type="company")
    assert (row["customer_type"], row["org_number"]) == ("swedish_business", "850101-1234")


class TestTheLegacyStubPath:
  def test_types_a_personnummer_party_as_a_privatperson_and_an_org_numbered_one_as_a_business(self) -> None:
    assert invoice_stub_customer_type(_party("19850101-1234")) == "individual"
    assert invoice_stub_customer_type(_party("556055-1234")) == "swedish_business"
    assert invoice_stub_customer_type(_party()) == "swedish_business"
    assert invoice_stub_customer_type(_party("850101-1234", "DE")) == "eu_business"

  def test_routes_the_number_to_the_column_its_type_expects(self) -> None:
    person = customer_identity_columns("individual", "19850101-1234")
    assert person["org_number"] is None
    assert decrypt_personnummer(person["personal_number"] or "") == "19850101-1234"
    assert customer_identity_columns("swedish_business", "556055-1234") == {"org_number": "556055-1234", "personal_number": None}
    assert customer_identity_columns("individual", "850101") == {"org_number": None, "personal_number": None}


# ── entity-mapper-personal-number.test.ts ─────────────────────────────────────────────────────────────────────────


class TestFitsPersonalNumberColumn:
  def test_accepts_every_personnummer_spelling_mistyped_ones_included(self) -> None:
    spellings = "8501011234 850101-1234 198501011234 19850101-1234 850101+1234 19850101-123 85010112345 K-12345678".split()
    assert all(fits_personal_number_column(value) for value in spellings)

  def test_rejects_only_what_the_column_cannot_hold(self) -> None:
    assert not any(fits_personal_number_column(value) for value in ("850101", "1234", "", "x" * 100))

  def test_matches_the_check_constraint_on_the_ciphertext_length(self) -> None:
    for value in ("8501011234", "x" * 99):
      assert CIPHERTEXT.fullmatch(_map(value, type="private")["personal_number"])


class TestPersonalNumberShapeGuard:
  def test_encrypts_a_mistyped_personnummer_too(self) -> None:
    row = _map("19850101-123", type="private")
    assert CIPHERTEXT.fullmatch(row["personal_number"])
    assert row["notes"] is None

  def test_encrypts_a_personnummer_shaped_identity_number(self) -> None:
    row = _map("850101-1234", type="private")
    assert (row["org_number"], row["notes"]) == (None, None)
    assert CIPHERTEXT.fullmatch(row["personal_number"])
    assert decrypt_personnummer(row["personal_number"]) == "850101-1234"

  def test_omits_a_short_identity_number_entirely(self) -> None:
    row = _map("850101", type="private")
    assert (row["personal_number"], row["org_number"], row["notes"]) == (None, None, None)
    assert "850101" not in json.dumps(row)

  def test_leaves_the_provider_note_untouched_when_the_number_is_omitted(self) -> None:
    row = _map("1234", type="private", note="Betalar alltid sent")
    assert row["notes"] == "Betalar alltid sent"
    assert "1234" not in json.dumps(row)

  def test_leaves_both_none_when_there_is_no_identity_number(self) -> None:
    row = _map(type="private")
    assert (row["personal_number"], row["notes"]) == (None, None)


# ── entity-mapper-supplier-bank.test.ts ───────────────────────────────────────────────────────────────────────────

IBAN = {"iban": "DE89370400440532013000", "bic": "COBADEFFXXX"}
NO_IBAN = {"iban": None, "bic": None}
ACCOUNT = {"clearing_number": "8327-9", "account_number": "1234567"}
NO_ACCOUNT = {"clearing_number": None, "account_number": None}


def _bank(row: dict[str, Any]) -> dict[str, Any]:
  assert "bank_account" not in row
  return {column: row[column] for column in ("clearing_number", "account_number", "iban", "bic", "default_currency")}


class TestSupplierBankDetails:
  def test_writes_the_clearing_and_account_number_and_the_payee_resolves_to_them(self) -> None:
    row = _map_supplier(_supplier(clearingNumber="8327-9", bankAccount="123 456 789-0"))
    assert _bank(row) == {"clearing_number": "8327-9", "account_number": "123 456 789-0", **NO_IBAN, "default_currency": "SEK"}
    payee = {"type": "bank_account", "clearing": "83279", "account": "1234567890"}
    assert resolve_supplier_payee({"bank_account": None, **row}) == {"ok": True, "payee": payee}

  def test_splits_an_account_typed_with_its_clearing_number_in_front(self) -> None:
    assert supplier_bank_account({"bankAccount": "3300-1234567"}) == {"clearing_number": "3300", "account_number": "1234567"}
    assert supplier_bank_account({"bankAccount": "1234567"}) == {"clearing_number": None, "account_number": "1234567"}
    assert supplier_bank_account({"clearingNumber": "3300"}) == NO_ACCOUNT

  def test_writes_a_valid_iban_and_bic_normalised_and_leaves_out_a_malformed_one(self) -> None:
    row = _map_supplier(_supplier(iban="de89 3704 0044 0532 0130 00", bic="cobadeffxxx"))
    assert {"iban": row["iban"], "bic": row["bic"]} == IBAN
    malformed = _map_supplier(_supplier(iban="DE00 1234", bic="X"))
    assert (malformed["iban"], malformed["bic"]) == (None, None)

  def test_keeps_the_currency_the_supplier_bills_in_and_sek_for_one_not_booked(self) -> None:
    assert _map_supplier(_supplier(currencyCode="eur"))["default_currency"] == "EUR"
    assert _map_supplier(_supplier(currencyCode="JPY"))["default_currency"] == "SEK"
    assert _map_supplier(_supplier())["default_currency"] == "SEK"

  @pytest.mark.parametrize("wire", ["bank_fortnox", "bank_visma"])
  def test_fortnox_and_visma_suppliers(self, wire: str) -> None:
    assert _bank(_map_supplier(provider_dto(wire))) == {**ACCOUNT, **IBAN, "default_currency": "EUR"}

  def test_bokio_which_pays_a_supplier_one_way(self) -> None:
    assert _bank(_map_supplier(provider_dto("bank_bokio_transfer"))) == {**ACCOUNT, **NO_IBAN, "default_currency": "EUR"}
    assert _bank(_map_supplier(provider_dto("bank_bokio_international"))) == {**NO_ACCOUNT, **IBAN, "default_currency": "EUR"}


# ── entity-mapper-supplier-default-account.test.ts ────────────────────────────────────────────────────────────────


@pytest.mark.needs_stub("api.migration_providers.fortnox_mapper.map_fortnox_to_supplier")
def test_fortnox_reads_pre_defined_account_and_an_empty_one_as_none() -> None:
  assert map_fortnox_to_supplier(WIRES["predefined_account"][1])["defaultExpenseAccount"] == "5410"
  assert map_fortnox_to_supplier(WIRES["predefined_account_empty"][1]).get("defaultExpenseAccount") is None


class TestDefaultExpenseAccount:
  def test_writes_the_proposed_account_the_chart_holds_active(self) -> None:
    assert _map_supplier(_supplier(defaultExpenseAccount="5410"), {"5410"})["default_expense_account"] == "5410"
    assert _map_supplier(provider_dto("predefined_account"), {"5410"})["default_expense_account"] == "5410"

  def test_writes_none_when_the_chart_does_not_hold_it_or_was_not_read(self) -> None:
    proposed = _supplier(defaultExpenseAccount="5410")
    assert _map_supplier(proposed, {"6110"})["default_expense_account"] is None
    assert _map_supplier(proposed, set())["default_expense_account"] is None
    assert _map_supplier(proposed)["default_expense_account"] is None
    assert _map_supplier(_supplier(), {"5410"})["default_expense_account"] is None

  @pytest.mark.parametrize("account", ["1220", "2440", "3010", "8410"])
  def test_writes_no_account_outside_the_cost_classes(self, account: str) -> None:
    assert _map_supplier(_supplier(defaultExpenseAccount=account), {account})["default_expense_account"] is None

  def test_answers_a_four_digit_account_of_class_4_to_7_trimmed(self) -> None:
    assert proposed_expense_account({"defaultExpenseAccount": " 4010 "}) == "4010"
    assert proposed_expense_account({"defaultExpenseAccount": "7699"}) == "7699"

  def test_answers_none_for_anything_else(self) -> None:
    for account in (None, "", "401", "40100", "3010", "8410", "abcd"):
      assert proposed_expense_account({"defaultExpenseAccount": account}) is None
