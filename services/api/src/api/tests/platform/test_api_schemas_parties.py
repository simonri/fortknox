"""Port of src/lib/api/__tests__/schemas.test.ts, part 2: customer and supplier schemas."""

import pytest
from api.common.api_schemas.parties import CreateCustomerSchema, CreateSupplierSchema, UpdateSupplierSchema
from api.tests.platform.api_schemas_helpers import SCHEMAS_AT_PIN, customer, data, issues, ok, supplier

COUNTRY_STUB = "api.vat.service.default_country_for_party"


@pytest.mark.needs_stub(COUNTRY_STUB)
class TestCreateCustomerSchemaAccepts:
  """CreateCustomerSchema cases that reach its country refinement (defaultCountryForParty, checkCountryConsistency)."""

  def test_accepts_valid_customer_with_minimal_fields(self) -> None:
    assert ok(CreateCustomerSchema, customer())

  def test_accepts_customer_with_all_optional_fields(self) -> None:
    raw = customer(
      email="billing@acme.se",
      phone="+46701234567",
      contact_person="Anna Andersson",
      invoice_email_cc_addresses=["finance@acme.se"],
      invoice_email_bcc_addresses=["archive@acme.se"],
      address_line1="Storgatan 1",
      address_line2="Box 123",
      postal_code="111 22",
      city="Stockholm",
      country="Sweden",
      org_number="556123-4567",
      vat_number="SE556123456701",
      default_payment_terms=30,
      notes="Key account",
    )
    assert ok(CreateCustomerSchema, raw)

  def test_accepts_valid_email(self) -> None:
    assert ok(CreateCustomerSchema, customer(email="test@example.com"))

  def test_accepts_zero_payment_terms(self) -> None:
    # betalning direkt, issue #2070
    assert ok(CreateCustomerSchema, customer(default_payment_terms=0))

  @SCHEMAS_AT_PIN
  def test_reads_an_empty_or_whitespace_only_email_as_no_email(self) -> None:
    for email in ["", "   "]:
      assert "email" not in data(CreateCustomerSchema, customer(email=email))

  def test_rejects_more_than_19_customer_invoice_copy_recipients_across_cc_and_bcc(self) -> None:
    raw = customer(
      invoice_email_cc_addresses=[f"copy-{i}@example.test" for i in range(10)],
      invoice_email_bcc_addresses=[f"archive-{i}@example.test" for i in range(10)],
    )
    assert not ok(CreateCustomerSchema, raw)


class TestCreateCustomerSchemaRejects:
  def test_rejects_empty_name(self) -> None:
    assert not ok(CreateCustomerSchema, customer(name=""))

  def test_rejects_missing_name(self) -> None:
    rest = customer()
    del rest["name"]
    assert not ok(CreateCustomerSchema, rest)

  def test_rejects_invalid_customer_type(self) -> None:
    assert not ok(CreateCustomerSchema, customer(customer_type="government"))

  def test_rejects_invalid_email_format(self) -> None:
    assert not ok(CreateCustomerSchema, customer(email="not-an-email"))

  def test_rejects_negative_payment_terms(self) -> None:
    assert not ok(CreateCustomerSchema, customer(default_payment_terms=-10))

  def test_rejects_payment_terms_above_365_days(self) -> None:
    assert not ok(CreateCustomerSchema, customer(default_payment_terms=366))

  def test_rejects_non_integer_payment_terms(self) -> None:
    assert not ok(CreateCustomerSchema, customer(default_payment_terms=30.5))


@pytest.mark.needs_stub(COUNTRY_STUB)
class TestCreateCustomerSchemaPersonnummerPlacement:
  """Where an individual's personnummer lands (#1707 follow-up). Synthetic personnummer throughout."""

  def test_moves_a_personnummer_shaped_org_number_on_an_individual_into_personal_number(self) -> None:
    parsed = data(CreateCustomerSchema, {"name": "Anna Andersson", "customer_type": "individual", "org_number": "19900101-1234"})
    assert parsed["personal_number"] == "19900101-1234"
    assert "org_number" not in parsed

  def test_strips_whitespace_from_the_moved_value(self) -> None:
    parsed = data(CreateCustomerSchema, {"name": "Anna Andersson", "customer_type": "individual", "org_number": "19900101 1234"})
    assert parsed["personal_number"] == "199001011234"

  def test_drops_org_number_when_it_duplicates_personal_number(self) -> None:
    raw = {"name": "Anna Andersson", "customer_type": "individual", "org_number": "199001011234", "personal_number": "19900101-1234"}
    parsed = data(CreateCustomerSchema, raw)
    assert parsed["personal_number"] == "19900101-1234"
    assert "org_number" not in parsed

  def test_rejects_an_org_number_that_is_a_different_personnummer_than_personal_number(self) -> None:
    raw = {"name": "Anna Andersson", "customer_type": "individual", "org_number": "19850505-5555", "personal_number": "19900101-1234"}
    assert any(".".join(map(str, i.path)) == "org_number" for i in issues(CreateCustomerSchema, raw))

  def test_still_rejects_a_personnummer_shaped_org_number_on_a_foreign_business_customer(self) -> None:
    for customer_type in ["eu_business", "non_eu_business"]:
      raw = {"name": "Auslandsfirma GmbH", "customer_type": customer_type, "country": "DE", "org_number": "19900101-1234"}
      assert any(".".join(map(str, i.path)) == "org_number" for i in issues(CreateCustomerSchema, raw))

  def test_accepts_a_personnummer_shaped_org_number_on_a_swedish_business(self) -> None:
    # #2367: an enskild firma's org number is the owner's personnummer; it stays in org_number.
    parsed = data(CreateCustomerSchema, customer(org_number="19900101-1234"))
    assert parsed["org_number"] == "19900101-1234"
    assert "personal_number" not in parsed

  def test_leaves_a_legal_entity_organisationsnummer_alone_on_a_business(self) -> None:
    parsed = data(CreateCustomerSchema, {"name": "X", "customer_type": "swedish_business", "org_number": "556677-8899"})
    assert parsed["org_number"] == "556677-8899"
    assert "personal_number" not in parsed

  @SCHEMAS_AT_PIN
  def test_refuses_a_legal_entity_organisationsnummer_on_an_individual_which_has_no_org_number(self) -> None:
    assert issues(CreateCustomerSchema, {"name": "X", "customer_type": "individual", "org_number": "556677-8899"})[0].path == ["org_number"]

  def test_accepts_an_empty_org_number_on_an_individual(self) -> None:
    assert ok(CreateCustomerSchema, {"name": "X", "customer_type": "individual", "org_number": ""})


class TestCreateSupplierSchema:
  def test_accepts_valid_supplier_with_minimal_fields(self) -> None:
    assert ok(CreateSupplierSchema, supplier())

  def test_accepts_supplier_with_payment_details(self) -> None:
    raw = supplier(
      bankgiro="5050-1055",
      plusgiro="12345-6",
      iban="SE1234567890123456789",
      bic="ESSESESS",
      default_expense_account="4010",
      default_payment_terms=30,
      default_currency="SEK",
    )
    assert ok(CreateSupplierSchema, raw)

  def test_rejects_empty_name(self) -> None:
    assert not ok(CreateSupplierSchema, supplier(name=""))

  def test_rejects_invalid_supplier_type(self) -> None:
    assert not ok(CreateSupplierSchema, supplier(supplier_type="individual"))

  def test_rejects_invalid_expense_account_format(self) -> None:
    assert not ok(CreateSupplierSchema, supplier(default_expense_account="40"))

  def test_accepts_valid_4_digit_expense_account(self) -> None:
    assert ok(CreateSupplierSchema, supplier(default_expense_account="6200"))

  def test_treats_empty_string_expense_account_as_absent(self) -> None:
    # The web form submits untouched optional inputs as ''.
    assert "default_expense_account" not in data(CreateSupplierSchema, supplier(default_expense_account=""))

  def test_treats_empty_string_email_as_absent(self) -> None:
    assert "email" not in data(CreateSupplierSchema, supplier(email=""))

  def test_stores_a_swedish_org_number_as_its_10_digit_key_whatever_the_caller_typed(self) -> None:
    # #2391: storage is the 10-digit key so the matcher's exact key finds the row.
    for typed in ["556677-8899", "5566778899", "556677 8899", "165566778899"]:
      assert data(CreateSupplierSchema, supplier(org_number=typed))["org_number"] == "5566778899", typed

  @pytest.mark.needs_stub("api.vat.service.normalize_country_code")
  def test_stores_a_foreign_registration_number_or_a_vat_number_as_typed(self) -> None:
    for typed in ["DK12345678", "BE0123456789", "SE556677889901", "556677889901"]:
      parsed = data(CreateSupplierSchema, supplier(supplier_type="eu_business", country="DK", org_number=typed))
      assert parsed["org_number"] == typed, typed

  def test_canonicalises_org_number_on_update_too(self) -> None:
    assert data(UpdateSupplierSchema, {"org_number": "556677-8899"})["org_number"] == "5566778899"
    assert "org_number" not in data(UpdateSupplierSchema, {"name": "Renamed AB"})
