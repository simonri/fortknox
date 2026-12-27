"""Port of src/lib/invoices/__tests__/peppol-attention.test.ts (8 cases; the page's copy has them in
apps/web/src/lib/invoices/peppol-attention.test.ts)."""

from datetime import UTC, datetime, timedelta

import pytest
from api.invoices.peppol_attention import PEPPOL_OUTCOME_UNREPORTED_HINT, peppol_delivery_attention, peppol_outcome_unreported

ACCEPTED_AT = "2026-11-04T10:00:00.000Z"
ACCEPTED = {"status": "submission_accepted", "status_at": ACCEPTED_AT}
HOUR = timedelta(hours=1)
MS = timedelta(milliseconds=1)


def after(delta: timedelta) -> datetime:
  return datetime(2026, 11, 4, 10, tzinfo=UTC) + delta


class TestPeppolDeliveryAttention:
  def test_says_nothing_without_a_delivery_or_before_the_read_time_is_known(self) -> None:
    assert peppol_delivery_attention(None, after(48 * HOUR)) is None
    assert peppol_delivery_attention(ACCEPTED, None) is None

  def test_says_nothing_for_the_first_hour_after_the_access_point_accepted_the_document(self) -> None:
    assert peppol_delivery_attention(ACCEPTED, after(HOUR)) is None

  def test_is_unconfirmed_between_an_hour_and_a_day(self) -> None:
    assert peppol_delivery_attention(ACCEPTED, after(HOUR + MS)) == "unconfirmed"
    assert peppol_delivery_attention(ACCEPTED, after(24 * HOUR)) == "unconfirmed"

  def test_is_unreported_once_a_day_has_passed_without_an_outcome(self) -> None:
    assert peppol_delivery_attention(ACCEPTED, after(24 * HOUR + MS)) == "unreported"
    assert peppol_delivery_attention(ACCEPTED, after(24 * 20 * HOUR)) == "unreported"
    # The row's own timestamp, not only its JSON text.
    assert peppol_delivery_attention({**ACCEPTED, "status_at": after(timedelta())}, after(24 * HOUR + MS)) == "unreported"

  def test_is_failed_for_a_delivery_that_ended_without_reaching_the_buyer_whatever_its_age(self) -> None:
    assert peppol_delivery_attention({**ACCEPTED, "status": "failed"}, None) == "failed"
    assert peppol_delivery_attention({**ACCEPTED, "status": "no_route"}, after(48 * HOUR)) == "failed"

  @pytest.mark.parametrize("status", ["transport_succeeded", "recipient_acknowledged", "business_accepted", "business_rejected", "staged"])
  def test_says_nothing_once_an_outcome_is_recorded(self, status: str) -> None:
    assert peppol_delivery_attention({**ACCEPTED, "status": status}, after(48 * HOUR)) is None


class TestPeppolOutcomeUnreported:
  def test_carries_the_flag_and_the_hint_exactly_when_the_page_rule_says_unreported(self) -> None:
    assert peppol_outcome_unreported(ACCEPTED, after(24 * HOUR + MS)) == {"outcome_unreported": True, "outcome_hint": PEPPOL_OUTCOME_UNREPORTED_HINT}

  def test_adds_nothing_for_a_delivery_still_inside_the_day_a_failed_one_or_one_with_an_outcome(self) -> None:
    assert peppol_outcome_unreported(ACCEPTED, after(24 * HOUR)) is None
    assert peppol_outcome_unreported({**ACCEPTED, "status": "failed"}, after(48 * HOUR)) is None
    assert peppol_outcome_unreported({**ACCEPTED, "status": "transport_succeeded"}, after(48 * HOUR)) is None
