"""Port of src/lib/commitments/__tests__/schedule.test.ts (11)."""

from decimal import Decimal
from typing import Any

import pytest
from api.arkiv.agreements.derive import DeadlineDraft, ObligationDraft
from api.corporate.commitments.schedule import manual_agreement_schedule, manual_deadline_note

TODAY = "2026-10-29"
RENT: dict[str, Any] = {
  "kind": "rental",
  "title": "Hyresavtal kontor",
  "status": "active",
  "starts_on": "2026-01-01",
  "ends_on": "2028-12-31",
  "first_due_on": None,
  "notice_months": 9,
  "renewal_terms": "Förlängs tre år i taget",
  "amount": 12500,
  "currency": "SEK",
  "period": "monthly",
}


def payments(**changed: Any) -> list[ObligationDraft]:
  return manual_agreement_schedule({**RENT, **changed}, TODAY).obligations


def dates(**changed: Any) -> list[DeadlineDraft]:
  return manual_agreement_schedule({**RENT, **changed}, TODAY).deadlines


class TestManualAgreementSchedule:
  def test_lays_out_monthly_payments_from_60_days_back_to_a_year_ahead_money_leaving_the_company(self) -> None:
    laid_out = payments()
    assert (laid_out[0].due_on, laid_out[-1].due_on, len(laid_out)) == ("2026-09-01", "2027-10-01", 14)
    assert {(o.amount, o.direction, o.kind, o.estimate) for o in laid_out} == {(12500, "out", "payment", False)}
    assert laid_out[0].fields == ["amount", "period", "starts_on"]

  def test_follows_the_first_due_date_and_the_period_and_stops_at_the_end(self) -> None:
    quarterly = payments(period="quarterly", first_due_on="2026-03-25", ends_on="2027-04-30")
    assert [o.due_on for o in quarterly] == ["2026-09-25", "2026-12-25", "2027-03-25"]
    assert "first_due_on" in quarterly[0].fields

  def test_expects_a_customer_fee_to_arrive_rather_than_leave(self) -> None:
    assert {o.direction for o in payments(kind="customer")} == {"in"}

  def test_places_a_one_time_payment_only_inside_the_window_and_before_the_end(self) -> None:
    assert [o.due_on for o in payments(period="one_time", starts_on="2026-11-15")] == ["2026-11-15"]
    assert payments(period="one_time", starts_on="2025-01-01") == []

  @pytest.mark.parametrize("missing", [{"amount": None}, {"amount": 0}, {"period": None}, {"starts_on": None}])
  def test_expects_nothing_without_an_amount_a_period_or_a_date_to_count_from(self, missing: dict[str, Any]) -> None:
    assert payments(**missing) == []

  def test_rounds_the_amount_to_the_ore(self) -> None:
    assert payments(amount=Decimal("100.005"))[0].amount == Decimal("100.01")

  def test_gives_the_notice_date_and_the_end_date_with_the_renewal_named(self) -> None:
    assert dates() == [
      DeadlineDraft("notice", "Sista dag att säga upp: Hyresavtal kontor", "2028-03-31", "important", ["ends_on", "notice_months"]),
      DeadlineDraft("end", "Hyresavtal kontor löper ut, förlängs annars", "2028-12-31", "normal", ["ends_on"]),
    ]

  def test_gives_a_loan_its_maturity_instead_of_a_notice_and_an_end(self) -> None:
    maturity = DeadlineDraft("maturity", "Lån Handelsbanken förfaller till slutbetalning", "2028-12-31", "important", ["ends_on"])
    assert dates(kind="loan", title="Lån Handelsbanken", renewal_terms=None) == [maturity]

  def test_leaves_out_dates_that_have_passed_and_every_date_of_an_ended_agreement(self) -> None:
    assert [d.key for d in dates(ends_on="2027-03-31")] == ["end"]
    assert dates(status="ended") == []

  def test_a_permit_or_a_domain_expires_an_end_date_without_payments(self) -> None:
    unpaid = dict.fromkeys(["amount", "period", "notice_months", "renewal_terms"])
    obligations, deadlines = manual_agreement_schedule({**RENT, **unpaid, "kind": "domain", "title": "Domänen exempel.se", "ends_on": "2027-05-01"}, TODAY)
    assert obligations == []
    assert deadlines == [DeadlineDraft("end", "Domänen exempel.se löper ut", "2027-05-01", "normal", ["ends_on"])]


def test_the_note_names_the_agreement_and_the_fields_the_date_was_computed_from() -> None:
  draft = DeadlineDraft("notice", "", "2028-03-31", "important", ["ends_on", "notice_months"])
  expected = "Från avtalet Hyresavtal kontor i Avtal och åtaganden. Datumet räknas fram från ends_on, notice_months."
  assert manual_deadline_note(" Hyresavtal kontor ", draft) == expected
