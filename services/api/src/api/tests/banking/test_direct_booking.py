"""Port of src/lib/transactions/__tests__/direct-booking.test.ts (24): the direct-booking policy."""

import hashlib
from pathlib import Path

from api.bookkeeping.counterparty_templates import resolve_source
from api.transactions import direct_booking
from api.transactions.direct_booking import (
  DIRECT_BOOKING_ON,
  DIRECT_BOOKING_POLICY_REVISION,
  DIRECT_BOOKING_POLICY_VERSION,
  asked_for_review,
  books_without_review,
  confidence_band,
  review_reason,
  review_required,
  rule_review_flags,
)

OFF = {"enabled": False}


class TestDirectBookingPolicyVersion:
  def test_spells_the_thresholds_into_the_recorded_policy_version(self) -> None:
    assert DIRECT_BOOKING_POLICY_VERSION == "direct-booking.6;assistant_sure=0.8;counterpart_seen=3;calibrator=none"

  def test_is_pinned_to_the_policy_file_an_edit_must_decide_whether_the_revision_moves(self) -> None:
    # Every decision records this version with its band. Edited direct_booking.py? If books_without_review now decides
    # differently for any proposal, bump DIRECT_BOOKING_POLICY_REVISION. Either way, pin the new content hash here.
    source = Path(direct_booking.__file__).read_text(encoding="utf-8")
    assert (DIRECT_BOOKING_POLICY_REVISION, hashlib.sha256(source.encode()).hexdigest()) == (
      6,
      "e95f344f3d297259f98bc46acd45f8c25e0e212656f66744ef52c41aaa5eb748",
    )

  def test_a_booking_review_rule_match_asks_first_whatever_the_switch_the_rule_or_the_evidence(self) -> None:
    settled = {"source": "rule", "confidence": 0.9, "rule_own": True}
    blocked = {**settled, "review_blocked": True}
    assert review_reason(settled, DIRECT_BOOKING_ON) is None
    assert review_reason(blocked, DIRECT_BOOKING_ON) == "booking_blocked"
    assert review_reason(blocked, OFF) == "booking_blocked"
    assert review_reason({**blocked, "rule_always_review": True}, DIRECT_BOOKING_ON) == "booking_blocked"
    assert asked_for_review({"review_blocked": True}, DIRECT_BOOKING_ON) == "booking_blocked"
    assert confidence_band(blocked, DIRECT_BOOKING_ON) == "review"

  def test_bands_a_proposal_by_whether_the_row_books_it_without_a_review_under_the_company_switch(self) -> None:
    assert confidence_band({"source": "rule", "confidence": 0.9, "rule_own": True}, DIRECT_BOOKING_ON) == "direct"
    assert confidence_band({"source": "rule", "confidence": 0.9, "rule_own": True}, OFF) == "review"
    assert confidence_band({"source": "recent", "confidence": 0.45}, DIRECT_BOOKING_ON) == "review"


HABIT = {"source": "counterparty", "seen_count": 9, "confidence": 0.95, "rule_mode": "propose"}


class TestReviewReason:
  """The one decision (accounted#130)."""

  def test_asks_for_a_settled_habit_matched_on_money_against_its_learned_direction_a_likely_refund(self) -> None:
    assert review_reason(HABIT, DIRECT_BOOKING_ON) is None
    assert review_reason({**HABIT, "direction_mismatch": True}, DIRECT_BOOKING_ON) == "evidence"
    assert review_reason({**HABIT, "rule_mode": "auto", "direction_mismatch": True}, DIRECT_BOOKING_ON) == "evidence"

  def test_books_a_settled_habit_with_one_click_while_nothing_else_asks(self) -> None:
    assert review_reason(HABIT, DIRECT_BOOKING_ON) is None
    assert review_required(HABIT, DIRECT_BOOKING_ON) is False

  def test_asks_for_every_suggestion_when_the_company_switched_one_click_off_the_surest_included(self) -> None:
    assert review_reason(HABIT, OFF) == "company_off"
    assert review_reason({"source": "rule", "confidence": 0.9, "rule_own": True}, OFF) == "company_off"
    assert review_reason({**HABIT, "rule_mode": "auto"}, OFF) == "company_off"
    assert review_reason({"source": "assistant", "confidence": 0.95, "has_underlag": True}, OFF) == "company_off"

  def test_asks_for_a_rule_a_person_set_to_always_review_however_settled_even_on_auto(self) -> None:
    assert review_reason({**HABIT, "rule_always_review": True}, DIRECT_BOOKING_ON) == "rule_always_review"
    assert review_reason({**HABIT, "rule_mode": "auto", "rule_always_review": True}, DIRECT_BOOKING_ON) == "rule_always_review"

  def test_asks_once_for_a_rule_learned_from_an_imported_history_whatever_its_count(self) -> None:
    assert review_reason({**HABIT, "seen_count": 140, "rule_import_unconfirmed": True}, DIRECT_BOOKING_ON) == "rule_import_unconfirmed"

  def test_names_the_company_first_then_the_rule_then_the_evidence(self) -> None:
    both = {**HABIT, "rule_always_review": True, "rule_import_unconfirmed": True}
    assert review_reason(both, OFF) == "company_off"
    assert review_reason(both, DIRECT_BOOKING_ON) == "rule_always_review"
    assert review_reason({**HABIT, "seen_count": 2}, DIRECT_BOOKING_ON) == "evidence"
    assert review_reason({**HABIT, "contested": True}, DIRECT_BOOKING_ON) == "evidence"

  def test_asked_for_review_is_the_company_and_rule_half_alone_no_evidence_read(self) -> None:
    assert asked_for_review({}, DIRECT_BOOKING_ON) is None
    assert asked_for_review({}, OFF) == "company_off"
    assert asked_for_review({"rule_always_review": True}, DIRECT_BOOKING_ON) == "rule_always_review"


class TestRuleReviewFlags:
  def test_reads_always_review_and_an_import_nobody_has_confirmed_off_the_template(self) -> None:
    assert rule_review_flags({"source": "sie_import", "always_review": False}) == {"rule_always_review": False, "rule_import_unconfirmed": True}
    assert rule_review_flags({"source": "user_approved", "always_review": True}) == {"rule_always_review": True, "rule_import_unconfirmed": False}

  def test_treats_a_template_read_before_the_column_existed_as_not_always_asking(self) -> None:
    assert rule_review_flags({"source": "auto_learned"}) == {"rule_always_review": False, "rule_import_unconfirmed": False}

  def test_a_booking_here_lifts_the_import_for_good_it_is_learned_as_user_approved_which_a_re_import_never_outranks(self) -> None:
    # The categorize door learns every booking as 'user_approved'; resolve_source keeps the higher source.
    assert rule_review_flags({"source": resolve_source("sie_import", "user_approved")})["rule_import_unconfirmed"] is False
    assert rule_review_flags({"source": resolve_source("user_approved", "sie_import")})["rule_import_unconfirmed"] is False
    # An import over a rule nobody booked here (learned on arrival) still asks.
    assert rule_review_flags({"source": resolve_source("auto_learned", "sie_import")})["rule_import_unconfirmed"] is True


def test_books_a_matched_rule_of_the_companys_own_not_a_system_default_or_one_asking_for_review() -> None:
  assert books_without_review({"source": "rule", "confidence": 0.9, "rule_own": True}) is True
  assert books_without_review({"source": "rule", "confidence": 0.9, "rule_own": False}) is False
  assert books_without_review({"source": "rule", "confidence": 0.9, "rule_own": True, "rule_requires_review": True}) is False


def test_never_books_a_template_merely_used_lately() -> None:
  assert books_without_review({"source": "recent", "confidence": 0.45}) is False


def test_books_a_counterpart_on_auto_or_a_confirmed_one_once_it_is_a_habit() -> None:
  assert books_without_review({"source": "counterparty", "seen_count": 1, "confidence": 0.9, "rule_mode": "auto"}) is True
  assert books_without_review({"source": "counterparty", "seen_count": 2, "confidence": 0.9, "rule_mode": "propose"}) is False
  assert books_without_review({"source": "counterparty", "seen_count": 3, "confidence": 0.9, "rule_mode": "propose"}) is True
  assert books_without_review({"source": "counterparty", "seen_count": 9, "confidence": 0.9, "rule_mode": "proposed"}) is False


def test_books_the_assistant_only_when_sure_and_a_receipt_was_read() -> None:
  assert books_without_review({"source": "assistant", "confidence": 0.9, "has_underlag": False}) is False
  assert books_without_review({"source": "assistant", "confidence": 0.7, "has_underlag": True}) is False
  assert books_without_review({"source": "assistant", "confidence": 0.85, "has_underlag": True}) is True


def test_never_books_a_catalog_keyword_match_without_a_review() -> None:
  assert books_without_review({"source": "catalog", "confidence": 0.95}) is False
  assert books_without_review({"source": "manual", "confidence": 1}) is False


def test_never_books_a_counterpart_match_the_assistants_read_took_off_the_row() -> None:
  assert books_without_review({**HABIT, "rule_mode": "auto", "contested": True}) is False
  assert books_without_review({**HABIT, "contested": True}) is False


def test_never_books_a_proposal_the_assistants_read_puts_in_another_reverse_charge_box() -> None:
  # accounted#37
  assert books_without_review({**HABIT, "rule_mode": "auto", "read_reverse_charge_kind": "non_eu_services"}) is False
  assert books_without_review({"source": "rule", "confidence": 0.9, "rule_own": True, "read_reverse_charge_kind": "eu_services"}) is False


def test_never_books_a_learned_box_nothing_confirms() -> None:
  # Not in the TS suite: reverse_charge_box_unconfirmed has no case there.
  assert books_without_review({**HABIT, "reverse_charge_box_unconfirmed": True}) is False


def test_never_books_a_read_that_stands_where_an_auto_learned_mapping_row_no_longer_read_would_have_proposed() -> None:
  sure = {"source": "assistant", "confidence": 0.95, "has_underlag": True}
  assert books_without_review(sure) is True
  assert books_without_review({**sure, "replaces_learned_rule": True}) is False
  assert review_reason({**sure, "replaces_learned_rule": True}, DIRECT_BOOKING_ON) == "evidence"


def test_never_books_a_counterpart_whose_moms_is_unknown_an_auto_rule_included_the_underlag_states_it() -> None:
  habit = {"source": "counterparty", "seen_count": 7, "confidence": 0.75, "rule_mode": "propose"}
  assert books_without_review(habit) is True
  assert books_without_review({**habit, "vat_unknown": True}) is False
  assert books_without_review({**habit, "rule_mode": "auto", "vat_unknown": True}) is False
  assert review_reason({**habit, "vat_unknown": True}, DIRECT_BOOKING_ON) == "evidence"


def test_never_books_the_companys_own_earlier_booking_of_the_counterparty_whatever_the_count_of_earlier_bookings() -> None:
  for seen_count in (1, 3, 20, 500):
    precedent = {"source": "precedent", "confidence": 0.95, "seen_count": seen_count}
    assert books_without_review(precedent) is False
    assert review_reason(precedent, DIRECT_BOOKING_ON) == "evidence"
    assert confidence_band(precedent, DIRECT_BOOKING_ON) == "review"
  # No flag a rule or a read books by lifts it.
  every_flag = {"source": "precedent", "confidence": 1, "seen_count": 50, "rule_mode": "auto", "rule_own": True, "has_underlag": True}
  assert books_without_review(every_flag) is False
  assert review_reason({"source": "precedent", "confidence": 1, "seen_count": 50}, OFF) == "company_off"
