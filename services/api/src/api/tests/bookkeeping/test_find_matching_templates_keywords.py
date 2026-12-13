"""Port of src/lib/bookkeeping/__tests__/find-matching-templates-keywords.test.ts (15 cases, 40 runs).

The cases new at f55bc8614 (accounted#92: a gift is not a meal; a provider name proposes only the thing the template
books; a landline bill is not a mobile subscription) run against booking-templates.ts, which bookkeeping.delta.18
brings to that pin: those the old-pin keywords still get wrong are strict xfails behind it.
"""

from typing import Any

import pytest
from api.bookkeeping.booking_templates import find_matching_templates
from api.tests.fixtures.accounted_rows import make_transaction
from api.tests.port_manifest import behind_pin

TEMPLATES_HEAD = behind_pin("files", "src/lib/bookkeeping/booking-templates.ts", "whole-word keywords and the exclusions (accounted#92)")
MEALS = ("representation_external", "representation_internal")


def _top(description: str) -> str | None:
  matches = find_matching_templates(make_transaction(description=description, merchant_name=None, amount=-1230.97, mcc_code=None))
  return matches[0]["template"]["id"] if matches else None


def _head(*values: Any) -> Any:
  return pytest.param(*values, marks=TEMPLATES_HEAD)


class TestFindMatchingTemplatesKeywordMatching:
  def test_does_not_read_el_out_of_vercel_or_hotel(self) -> None:
    assert _top("Vercel Aug") != "premises_electricity"
    assert _top("HOTEL HANSSON K3667") != "premises_electricity"

  def test_still_matches_a_whole_word_short_keyword_and_the_long_ones(self) -> None:
    assert _top("Vattenfall el 2026-08") == "premises_electricity"
    assert _top("Fjärrvärme Göteborg Energi") == "premises_electricity"


# accounted#92: "representation" and "kund" matched anywhere inside a word, so a gift was still proposed as a meal
# (6072, 12 %) after accounted#86.
def _gift_matches(description: str, mcc_code: int | None = None) -> list[Any]:
  return list(find_matching_templates(make_transaction(description=description, merchant_name=None, amount=-450, mcc_code=mcc_code)))


def _gift_ids(description: str, mcc_code: int | None = None) -> list[str]:
  return [m["template"]["id"] for m in _gift_matches(description, mcc_code)]


def _confidence_of(description: str, template_id: str) -> Any:
  return next((m["confidence"] for m in _gift_matches(description) if m["template"]["id"] == template_id), None)


class TestAGiftIsNotAMeal:
  @pytest.mark.parametrize(
    "description",
    [
      _head("Representationsgåva"),
      _head("Gåva till kund"),
      _head("Representation, gåva till kund"),
      "Julgåvor personal",
      _head("Present till kund"),
      "Gift card",
    ],
  )
  def test_no_meal_template_matches(self, description: str) -> None:
    assert [i for i in _gift_ids(description) if i in MEALS] == []

  @TEMPLATES_HEAD
  def test_keeps_the_meal_templates_out_of_a_gift_bought_at_a_restaurant_mcc_5812(self) -> None:
    assert [i for i in _gift_ids("Presentkort", 5812) if i in MEALS] == []
    # The restaurant MCC alone still proposes the meal.
    assert "representation_external" in _gift_ids("PIZZERIA EXEMPEL", 5812)

  @TEMPLATES_HEAD
  def test_counts_representation_only_as_a_whole_word(self) -> None:
    assert "representation_external" in _gift_ids("Representation 3/10")
    # A compound is what its last part names: "representationsmiddag" is a middag, matched through 'middag' alone;
    # the modifier adds nothing.
    assert "representation_external" in _gift_ids("Representationsmiddag")
    assert _confidence_of("Representationsmiddag", "representation_external") == _confidence_of("Middag", "representation_external")

  @TEMPLATES_HEAD
  def test_no_longer_reads_a_meal_out_of_kund(self) -> None:
    assert "representation_external" not in _gift_ids("Telebolaget kundreskontra")
    assert "representation_external" not in _gift_ids("Kund betalade två gånger")

  def test_still_matches_the_meals(self) -> None:
    assert "representation_external" in _gift_ids("Kundlunch Restaurang Exempel")
    assert "representation_external" in _gift_ids("Affärslunch")
    assert "representation_external" in _gift_ids("Representation lunch")
    assert "representation_internal" in _gift_ids("Teamlunch")


# A provider's name inside another word, or a provider that sells something other than the template's thing,
# proposed that template's VAT: a ride at 6 % for a meal delivery, an exempt payment fee for Stripe's taxable
# software, Betald F-skatt for a tax-calculation fee.
def _provider_ids(description: str, entity_type: Any = "aktiebolag") -> list[str]:
  transaction = make_transaction(description=description, merchant_name=None, amount=-95, mcc_code=None)
  return [m["template"]["id"] for m in find_matching_templates(transaction, entity_type)]


class TestAProviderNameProposesOnlyTheThingTheTemplateBooks:
  @TEMPLATES_HEAD
  def test_reads_uber_and_bolt_only_as_whole_words(self) -> None:
    assert "travel_transport" not in _provider_ids("HUBER GMBH")
    assert "travel_transport" not in _provider_ids("Boltzmann Instruments")
    assert "travel_transport" in _provider_ids("UBER *TRIP HELP.UBER.COM")
    assert "travel_transport" in _provider_ids("BOLT.EU/O/2611")

  @TEMPLATES_HEAD
  def test_does_not_propose_a_ride_for_a_meal_delivery(self) -> None:
    assert "travel_transport" not in _provider_ids("UBER *EATS")
    assert "travel_transport" not in _provider_ids("Uber Eats Stockholm")
    assert "travel_transport" not in _provider_ids("BOLT FOOD")

  @pytest.mark.parametrize(
    "description",
    [
      _head("Stripe: Billing - Usage Fee (2026-10-01 - 2026-10-31)"),
      _head("Stripe: Automatic Taxes (2026-10-01 - 2026-10-31): Automatic tax"),
      _head("Stripe: Radar (2026-10-01 - 2026-10-31): Radar for Fraud Teams"),
      _head("Stripe: Invoicing (2026-10-01 - 2026-10-31): Invoicing Starter"),
      _head("Stripe: Tax Api Calculation (2026-10-01 - 2026-10-31)"),
      _head("Stripe: Identity (2026-10-01 - 2026-10-31): Identity verification"),
      _head("Stripe Tax calculation fee"),
      _head("STRIPE BILLING"),
    ],
  )
  def test_keeps_the_exempt_stripe_fee_off_its_taxable_software(self, description: str) -> None:
    assert "payment_fees_eu" not in _provider_ids(description)

  def test_still_proposes_the_exempt_stripe_fee_for_a_processing_fee(self) -> None:
    assert "payment_fees_eu" in _provider_ids("Stripe-avgift (Stripe-betalning ch_3Q)")
    assert "payment_fees_eu" in _provider_ids("STRIPE")
    # The payer's name on a fee row is not Stripe's software.
    assert "payment_fees_eu" in _provider_ids("Stripe-avgift (Stripe-betalning Tax Billing Radar AB)")

  @pytest.mark.parametrize(
    "description",
    [
      _head("Stripe: Automatic Taxes (2026-10-01 - 2026-10-31): Automatic tax"),
      _head("Tax Api Calculation (2026-10-01 - 2026-10-31)"),
      _head("Stripe Tax calculation fee"),
      _head("Fee-transfer-1234 for Skatteverket tax payment"),
      _head("Avalara Tax Calculation"),
      _head("Avalara Tax service charge"),
    ],
  )
  def test_does_not_propose_betald_f_skatt_for_a_provider_fee(self, description: str) -> None:
    assert "personnel_preliminary_tax" not in _provider_ids(description)

  def test_still_proposes_betald_f_skatt_for_a_tax_payment(self) -> None:
    assert "personnel_preliminary_tax" in _provider_ids("Tax payment on profit 2026")
    assert "personnel_preliminary_tax" in _provider_ids("Preliminary tax Skatteverket")


# BAS 2026: 6211 Fast telefoni, 6212 Mobiltelefon. The mobile subscription template books 6212, so a landline, VoIP
# or switchboard bill must not match it: "telefon" alone sits inside "fast telefoni" and "IP-telefoni".
def _telecom_ids(description: str, mcc_code: int | None = None) -> list[str]:
  transaction = make_transaction(description=description, merchant_name=None, amount=-399, mcc_code=mcc_code)
  return [m["template"]["id"] for m in find_matching_templates(transaction)]


class TestALandlineBillIsNotAMobileSubscription:
  @pytest.mark.parametrize(
    "description",
    [
      _head("Telia fast telefoni faktura"),
      _head("IP-telefoni Telavox"),
      _head("Telavox VoIP"),
      _head("Telefonväxel november"),
      _head("Telenor växel"),
      _head("Telefon växeltjänst"),
      _head("Telia molnväxel"),
    ],
  )
  def test_the_mobile_template_does_not_match(self, description: str) -> None:
    assert "telecom_mobile" not in _telecom_ids(description)
    assert "telecom_mobile" not in _telecom_ids(description, 4814)

  @pytest.mark.parametrize("description", [_head("Hallon mobilabonnemang"), _head("Tele2 mobil"), _head("Comviq")])
  def test_a_mobile_bill_still_matches_it(self, description: str) -> None:
    matches = find_matching_templates(make_transaction(description=description, merchant_name=None, amount=-199, mcc_code=None))
    match = matches[0] if matches else None
    assert match is not None
    assert match["template"]["id"] == "telecom_mobile"
    assert match["template"]["debit_account"] == "6212"
