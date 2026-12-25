"""Port of src/lib/collections/__tests__/eligibility.test.ts."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any, cast

import pytest
from api.invoices.collections_eligibility import (
  EligibilityFacts,
  collection_claim,
  debtor_country_code,
  evaluate_eligibility,
  missing_address_fields,
)

TODAY = "2026-10-06"

INVOICE: Mapping[str, Any] = {
  "id": "inv-1",
  "status": "sent",
  "document_type": "invoice",
  "credited_invoice_id": None,
  "is_self_billed": False,
  "currency": "SEK",
  "invoice_number": "1042",
  "invoice_date": "2026-08-01",
  "due_date": "2026-08-31",
  "total": Decimal(1250),
  "vat_amount": Decimal(250),
  "paid_amount": Decimal(0),
  "remaining_amount": Decimal(1250),
  "deduction_total": None,
  "deduction_reclaimed_total": None,
  "ore_rounding": None,
}
CUSTOMER: Mapping[str, Any] = {
  "id": "cust-1",
  "name": "Kund AB",
  "customer_type": "swedish_business",
  "country": "SE",
  "address_line1": "Storgatan 1",
  "postal_code": "111 22",
  "city": "Stockholm",
  "org_number": "556012-5790",
  "personalNumber": {"status": "none"},
}
CONSUMER: Mapping[str, Any] = {**CUSTOMER, "customer_type": "individual", "org_number": None}


def facts(**overrides: Any) -> EligibilityFacts:
  base: dict[str, Any] = {
    "invoice": INVOICE,
    "customer": CUSTOMER,
    "today": TODAY,
    "companyOreRounding": None,
    "connection": {"minimum_amount": Decimal(100), "reminder_fee_terms_since": None},
    "features": None,
    "openCase": None,
    "creditNotes": [],
    "delivery": "delivered",
    "imported": False,
    "reminderResponse": None,
  }
  return cast(EligibilityFacts, {**base, **overrides})


def invoice(**values: Any) -> dict[str, Any]:
  return {**INVOICE, **values}


def customer(**values: Any) -> dict[str, Any]:
  return {**CUSTOMER, **values}


def codes(**overrides: Any) -> list[str]:
  return [b["code"] for b in evaluate_eligibility(facts(**overrides))["blocks"]]


class TestEvaluateEligibility:
  @pytest.mark.parametrize("org", ["556012-5790", "165560125790", "198003740118", "19800374-0118", "800374-0118"])
  def test_reads_the_debtors_number_in_every_form_the_register_holds_it(self, org: str) -> None:
    assert "debtor_invalid_org_number" not in codes(customer=customer(org_number=org))

  @pytest.mark.parametrize("org", ["556012-5791", "835560125790", "BE5560125790"])
  def test_refuses_a_wrong_check_digit_and_a_12_digit_value_that_is_no_swedish_number(self, org: str) -> None:
    assert "debtor_invalid_org_number" in codes(customer=customer(org_number=org))

  def test_passes_a_delivered_overdue_business_invoice_with_complete_data(self) -> None:
    result = evaluate_eligibility(facts())
    assert (result["eligible"], result["blocks"]) == (True, [])
    assert result["claim"] == {"amount": 1250, "vatAmount": 250, "remaining": 1250}
    assert result["overdueDays"] == 36
    assert result["debtorKind"] == "business"
    assert result["deliveryAttestation"] is None

  def test_refuses_a_credit_note_a_quote_a_self_billed_invoice(self) -> None:
    assert "elig_credit_note" in codes(invoice=invoice(credited_invoice_id="orig"))
    assert "elig_not_invoice" in codes(invoice=invoice(document_type="quote"))
    assert "elig_not_invoice" in codes(invoice=invoice(is_self_billed=True))

  def test_refuses_a_credit_note_imported_without_a_link(self) -> None:
    assert "elig_credit_note" in codes(invoice=invoice(total=Decimal(-1250)))

  def test_refuses_an_invoice_with_a_draft_credit_note_or_one_already_credited(self) -> None:
    assert "elig_credit_draft" in codes(creditNotes=[{"status": "draft"}])
    assert "elig_credited" in codes(creditNotes=[{"status": "sent"}])

  def test_refuses_drafts_and_paid_invoices(self) -> None:
    paid = {"paid_amount": Decimal(1250), "remaining_amount": Decimal(0)}
    assert "elig_not_sent" in codes(invoice=invoice(status="draft"))
    assert "elig_paid" in codes(invoice=invoice(status="paid", **paid))
    assert "elig_paid" in codes(invoice=invoice(status="partially_paid", **paid))

  def test_computes_overdue_from_the_due_date_never_from_status(self) -> None:
    assert "elig_not_overdue" in codes(invoice=invoice(due_date=TODAY))
    assert "elig_not_overdue" in codes(invoice=invoice(status="overdue", due_date="2026-10-30"))
    assert evaluate_eligibility(facts(invoice=invoice(due_date="2026-10-05")))["overdueDays"] == 1

  def test_refuses_other_currencies_and_foreign_customers(self) -> None:
    assert "elig_currency" in codes(invoice=invoice(currency="EUR"))
    assert "elig_foreign" in codes(customer=customer(country="NO"))
    assert "elig_foreign" in codes(customer=customer(customer_type="eu_business"))

  def test_reads_a_swedish_customer_whose_country_is_stored_as_a_name_or_padded_code_as_swedish(self) -> None:
    for country in ("Sverige", "Sweden", "sverige", " SE ", "se", "SWE"):
      assert "elig_foreign" not in codes(customer=customer(country=country)), country
    # A Swedish business stored as "Sverige" still needs its org number.
    assert "debtor_missing_org_number" in codes(customer=customer(country="Sverige", org_number=None))
    for country in ("Norge", "Norway", " no ", "Atlantis"):
      assert "elig_foreign" in codes(customer=customer(country=country)), country

  def test_follows_the_provider_features_when_the_catalogue_gives_them(self) -> None:
    features = {"currencies": ["SEK"], "debtorCountries": ["SE"], "privateDebtors": False, "minimumAmount": Decimal(2000)}
    assert {"elig_private_unsupported", "elig_below_minimum"} <= set(codes(features=features, customer=CONSUMER))

  def test_refuses_a_claim_below_the_company_minimum_naming_the_minimum(self) -> None:
    result = evaluate_eligibility(facts(connection={"minimum_amount": Decimal(5000), "reminder_fee_terms_since": None}))
    assert {"code": "elig_below_minimum", "params": {"amount": 5000}} in result["blocks"]

  def test_refuses_an_invoice_that_already_has_an_open_case(self) -> None:
    assert "elig_open_case" in codes(openCase={"id": "case-1", "stage": "reminder"})

  def test_refuses_a_customer_marked_skicka_aldrig_till_inkasso_and_only_that_customer(self) -> None:
    marked = evaluate_eligibility(facts(customer=customer(collections_excluded=True)))
    assert (marked["eligible"], [b["code"] for b in marked["blocks"]]) == (False, ["debtor_excluded"])
    assert "debtor_excluded" not in codes(customer=customer(collections_excluded=False))
    assert evaluate_eligibility(facts())["eligible"] is True

  def test_refuses_a_second_handover_while_the_provider_closed_the_latest_case_as_paid_and_the_books_still_show_it_owed(self) -> None:
    assert codes(latestCaseClosedPaid=True) == ["elig_collected_unbooked"]
    assert evaluate_eligibility(facts(latestCaseClosedPaid=True))["eligible"] is False
    # Once the collected payment is booked the invoice is paid: that reason stands alone.
    booked = codes(latestCaseClosedPaid=True, invoice=invoice(status="paid", remaining_amount=Decimal(0)))
    assert "elig_paid" in booked
    assert "elig_collected_unbooked" not in booked
    assert "elig_collected_unbooked" not in codes(latestCaseClosedPaid=False)

  def test_needs_a_complete_postal_address_and_a_valid_org_number_for_a_swedish_business(self) -> None:
    missing = evaluate_eligibility(facts(customer=customer(address_line1=None, city=" ")))
    assert {"code": "debtor_missing_address", "params": {"fields": "address_line1,city"}} in missing["blocks"]
    assert "debtor_missing_org_number" in codes(customer=customer(org_number=None))
    assert "debtor_invalid_org_number" in codes(customer=customer(org_number="556012-5791"))
    assert "debtor_missing_customer" in codes(customer=None)

  def test_hands_a_consumer_over_without_a_personnummer_with_a_hint_and_refuses_a_minor(self) -> None:
    def consumer(personal_number: dict[str, Any]) -> Any:
      return evaluate_eligibility(facts(customer={**CONSUMER, "personalNumber": personal_number}))

    none = consumer({"status": "none"})
    assert (none["eligible"], none["debtorKind"], none["hints"]) == (True, "private", ["debtor_missing_personal_number"])
    invalid = consumer({"status": "invalid"})
    assert (invalid["eligible"], invalid["hints"]) == (True, ["debtor_invalid_personal_number"])
    minor = consumer({"status": "valid", "digits": "201212121212", "age": 13})
    assert "elig_minor" in [b["code"] for b in minor["blocks"]]
    assert consumer({"status": "valid", "digits": "198001011231", "age": 46})["eligible"] is True

  @pytest.mark.parametrize(
    ("debtor", "issued", "due", "barred"),
    [
      (CONSUMER, "2023-09-01", "2023-10-05", True),
      (CONSUMER, "2023-09-01", "2023-10-06", False),
      (CUSTOMER, "2023-09-01", "2023-10-05", False),
      (CUSTOMER, "2016-09-01", "2016-10-05", True),
    ],
  )
  def test_refuses_a_claim_that_may_be_time_barred_three_years_for_a_consumer_ten_for_a_business(
    self, debtor: Mapping[str, Any], issued: str, due: str, barred: bool
  ) -> None:
    assert ("elig_time_barred" in codes(customer=debtor, invoice=invoice(invoice_date=issued, due_date=due))) is barred

  def test_refuses_a_rot_rut_invoice_whose_deduction_was_refused_and_claims_the_customer_share_of_others(self) -> None:
    assert "elig_rot_rut_reclaimed" in codes(invoice=invoice(deduction_reclaimed_total=Decimal(500)))
    rot = evaluate_eligibility(facts(invoice=invoice(total=Decimal(10000), vat_amount=Decimal(2000), deduction_total=Decimal(3000))))
    assert (rot["claim"]["amount"], rot["claim"]["vatAmount"]) == (7000, 1400)

  def test_asks_for_the_delivery_or_import_attestation_instead_of_refusing(self) -> None:
    assert evaluate_eligibility(facts(delivery="not_delivered"))["deliveryAttestation"] == "not_delivered"
    assert evaluate_eligibility(facts(delivery="no_history"))["deliveryAttestation"] == "imported"
    imported = evaluate_eligibility(facts(imported=True))
    assert (imported["deliveryAttestation"], imported["eligible"]) == ("imported", True)

  def test_carries_the_customer_answer_to_a_reminder_as_an_attestation(self) -> None:
    assert evaluate_eligibility(facts(reminderResponse="disputed"))["responseAttestation"] == "disputed"

  def test_agrees_a_reminder_fee_per_invoice_issued_on_or_after_the_terms_date_never_on_an_import(self) -> None:
    def agreed(since: str, **overrides: Any) -> bool:
      connection = {"minimum_amount": Decimal(100), "reminder_fee_terms_since": since}
      return evaluate_eligibility(facts(connection=connection, **overrides))["reminderFeeAgreed"]

    assert agreed("2026-07-01") is True
    assert agreed("2026-08-01") is True
    assert agreed("2026-08-02") is False
    assert agreed("2026-07-01", imported=True) is False
    assert evaluate_eligibility(facts())["reminderFeeAgreed"] is False


class TestCollectionClaim:
  def test_is_the_printed_amount_less_what_the_customer_paid_rounded_to_the_krona_when_oresavrundning_is_on(self) -> None:
    printed = invoice(total=Decimal("1250.4"), vat_amount=Decimal("250.08"), paid_amount=Decimal(200))
    rounded = collection_claim(printed, True)
    assert (rounded.amount, rounded.vat_amount, rounded.remaining) == (1250, 250, 1050)
    exact = collection_claim(printed, False)
    assert (exact.amount, exact.vat_amount, exact.remaining) == (Decimal("1250.4"), Decimal("250.08"), Decimal("1050.4"))

  def test_never_answers_a_remaining_above_the_claim_or_below_zero(self) -> None:
    small = invoice(total=Decimal(100), vat_amount=Decimal(20), ore_rounding=False)
    assert collection_claim({**small, "paid_amount": Decimal(150)}, False).remaining == 0
    assert collection_claim({**small, "paid_amount": Decimal(-10)}, False).remaining == 100


class TestDebtorHelpers:
  @pytest.mark.parametrize(
    ("stored", "code"),
    [("Sverige", "SE"), (" SE ", "SE"), ("SWE", "SE"), ("Tyskland", "DE"), ("Atlantis", "ATLANTIS"), ("  ", ""), (None, "")],
  )
  def test_turns_the_stored_country_into_the_alpha_2_code_the_provider_uses(self, stored: str | None, code: str) -> None:
    assert debtor_country_code(stored) == code

  def test_lists_the_address_fields_a_handover_needs(self) -> None:
    assert missing_address_fields({"address_line1": "Gatan 1", "postal_code": "12", "city": "Ort", "country": None}) == ["postal_code", "country"]
