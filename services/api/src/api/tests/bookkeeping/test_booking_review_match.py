"""Port of src/lib/booking-review/__tests__/match.test.ts: what a booking review rule matches, the VAT a verifikat's lines
carry, the counterparty identity, and the rules on a bank row's suggestions."""

from decimal import Decimal
from typing import Any, get_args

import pytest
from api.bookkeeping.booking_review import (
  BOOKING_REVIEW_SOURCES,
  BookingReviewBankRow,
  BookingReviewFacts,
  bank_row_facts,
  facts_from_lines,
  grant_counterparty_key,
  match_booking_review_rules,
  rule_matches,
  vat_classes_from_lines,
  vat_classes_of_treatment,
)
from api.bookkeeping.booking_review_proposals import mark_blocked_proposals, proposal_facts
from api.common.shared_types import JournalEntrySourceType


def rule(**overrides: Any) -> Any:
  return {
    "id": "r-1",
    "rule_id": "r-1",
    "version": 1,
    "accounts": None,
    "counterparty_key": None,
    "counterparty_label": None,
    "amount_from_sek": None,
    "vat_treatment": None,
    "note": None,
    "valid_from": "2026-10-29T00:00:00Z",
    "created_by": "u-1",
    "created_at": "2026-10-29T00:00:00Z",
    "revoked_at": None,
    "revoked_by": None,
    "revoked_reason": None,
    **overrides,
  }


def lines(*rows: tuple[str, Any, Any]) -> list[dict[str, Any]]:
  return [{"account_number": a, "debit_amount": d, "credit_amount": c} for a, d, c in rows]


# A 1 250 kr card purchase at 25 %: 1 000 on 5410, 250 moms, 1 250 from the bank.
PURCHASE_25 = lines(("5410", 1000, 0), ("2641", 250, 0), ("1930", 0, 1250))
SPOTIFY = BookingReviewFacts(["5410", "2641", "1930"], [BookingReviewBankRow("spotify", Decimal(1250))], ["standard_25"])


class TestVatClassesFromLines:
  def test_reads_the_rate_of_ingaende_moms_off_its_share_of_the_gross(self) -> None:
    assert vat_classes_from_lines(PURCHASE_25) == ["standard_25"]
    assert vat_classes_from_lines(lines(("5410", 892.86, 0), ("2641", 107.14, 0), ("1930", 0, 1000))) == ["reduced_12"]
    assert vat_classes_from_lines(lines(("5410", 943.4, 0), ("2641", 56.6, 0), ("1930", 0, 1000))) == ["reduced_6"]

  def test_gives_a_share_no_rate_gives_every_rate_so_a_block_on_a_rate_never_misses_it(self) -> None:
    # A car lease with half its moms deductible: 125 of 1 250 is 10 %.
    assert vat_classes_from_lines(lines(("5615", 1125, 0), ("2640", 125, 0), ("1930", 0, 1250))) == ["reduced_12", "reduced_6", "standard_25"]

  def test_sums_ingaende_moms_in_ore_so_lines_that_net_to_zero_carry_none(self) -> None:
    assert vat_classes_from_lines(lines(("2640", 0.1, 0), ("2640", 0.2, 0), ("2640", 0, 0.3), ("5410", 100, 0), ("1930", 0, 100))) == ["none"]
    # Added in the port, whose sums are decimal: what is left below an öre is no VAT either.
    assert vat_classes_from_lines(lines(("2640", 0.30000000000000004, 0), ("2640", 0, 0.3), ("5410", 100, 0), ("1930", 0, 100))) == ["none"]

  def test_reads_a_refund_as_its_purchase(self) -> None:
    assert vat_classes_from_lines(lines(("1930", 1250, 0), ("5410", 0, 1000), ("2641", 0, 250))) == ["standard_25"]

  def test_names_reverse_charge_utgaende_moms_by_rate_and_no_vat(self) -> None:
    assert vat_classes_from_lines(lines(("6540", 1000, 0), ("2645", 250, 0), ("2614", 0, 250), ("1930", 0, 1000))) == ["reverse_charge"]
    assert vat_classes_from_lines(lines(("1930", 1120, 0), ("3001", 0, 1000), ("2621", 0, 120))) == ["reduced_12"]
    assert vat_classes_from_lines(lines(("6570", 100, 0), ("1930", 0, 100))) == ["none"]
    assert vat_classes_from_lines([]) == ["none"]


class TestVatClassesOfTreatment:
  def test_maps_a_treatment_to_what_its_lines_would_carry_and_an_unknown_one_to_none(self) -> None:
    assert vat_classes_of_treatment("standard_25") == ["standard_25"]
    assert vat_classes_of_treatment("reverse_charge_domestic") == ["reverse_charge"]
    assert vat_classes_of_treatment("export") == ["none"]
    assert vat_classes_of_treatment("exempt") == ["none"]
    assert vat_classes_of_treatment(None) is None
    assert vat_classes_of_treatment("okänd") is None


class TestGrantCounterpartyKey:
  def test_keys_a_named_counterparty_and_gives_no_key_to_bank_wording_or_a_payment_rail(self) -> None:
    assert grant_counterparty_key("Spotify AB", None, "x") == "spotify"
    assert grant_counterparty_key(None, None, "PAYPAL") == ""
    assert grant_counterparty_key("", "INTERNET BET 4", "x") == ""
    assert grant_counterparty_key(None, None, "PAYPAL *SPOTIFY") == "spotify"

  def test_reads_the_merchant_name_else_the_original_description_else_the_description(self) -> None:
    assert grant_counterparty_key(None, "Telia Sverige AB", "KORTKÖP 1234") == grant_counterparty_key("Telia Sverige AB", None, None) != ""

  def test_takes_the_row_amount_in_kronor_without_sign(self) -> None:
    assert bank_row_facts({"merchant_name": "Spotify", "amount": -10, "amount_sek": -109.5}) == BookingReviewBankRow("spotify", Decimal("109.5"))
    assert bank_row_facts({"merchant_name": "Spotify", "amount": -250, "amount_sek": None}).amount_sek == 250


class TestRuleMatches:
  @pytest.mark.parametrize(
    ("criteria", "matches"),
    [
      ({"accounts": ["5410"]}, True),
      ({"accounts": ["6250", "5410"]}, True),
      ({"accounts": ["6250"]}, False),
      ({"counterparty_key": "spotify"}, True),
      ({"counterparty_key": "telia"}, False),
      ({"amount_from_sek": Decimal(1250)}, True),
      ({"amount_from_sek": Decimal("1250.01")}, False),
      ({"vat_treatment": "standard_25"}, True),
      ({"vat_treatment": "reverse_charge"}, False),
      ({"accounts": ["5410"], "vat_treatment": "reverse_charge"}, False),
    ],
  )
  def test_matches_when_every_criterion_it_sets_matches(self, criteria: dict[str, Any], matches: bool) -> None:
    assert rule_matches(rule(**criteria), SPOTIFY) is matches

  def test_judges_the_counterparty_and_the_amount_on_one_bank_row_together(self) -> None:
    two = BookingReviewFacts(SPOTIFY.accounts, [BookingReviewBankRow("spotify", Decimal(100)), BookingReviewBankRow("telia", Decimal(5000))], ["standard_25"])
    assert not rule_matches(rule(counterparty_key="spotify", amount_from_sek=Decimal(1000)), two)
    assert rule_matches(rule(counterparty_key="telia", amount_from_sek=Decimal(1000)), two)

  def test_counts_an_unknown_vat_as_meeting_a_vat_criterion_so_the_booking_asks(self) -> None:
    assert rule_matches(rule(vat_treatment="reduced_6"), BookingReviewFacts(SPOTIFY.accounts, SPOTIFY.bank_rows, None))

  def test_never_matches_an_archived_version(self) -> None:
    assert not rule_matches(rule(accounts=["5410"], revoked_at="2026-10-29T01:00:00Z", revoked_reason="archived"), SPOTIFY)

  def test_names_every_matching_rule_with_its_version(self) -> None:
    rules = [rule(id="a", rule_id="a", accounts=["5410"]), rule(id="b2", rule_id="b", version=2, counterparty_key="telia")]
    assert match_booking_review_rules(rules, SPOTIFY) == [{"id": "a", "rule_id": "a", "version": 1}]

  def test_judges_a_verifikat_on_its_lines_and_the_rows_it_books(self) -> None:
    facts = facts_from_lines(PURCHASE_25, [bank_row_facts({"merchant_name": "Spotify", "amount": -1250})])
    assert facts.accounts == ["5410", "2641", "1930"]
    assert rule_matches(rule(counterparty_key="spotify", vat_treatment="standard_25", amount_from_sek=Decimal(1000)), facts)


class TestSuggestions:
  TX = {"merchant_name": "Spotify AB", "description": "KORTKÖP SPOTIFY", "amount": Decimal(-119), "amount_sek": None}
  ACCOUNT_PROPOSAL: dict[str, Any] = {
    "template_id": "account:6540",
    "source": "assistant",
    "booking": {"kind": "account", "account": "6540", "vat_treatment": "standard_25", "category": "expense_software"},
    "name_sv": "IT-tjänster",
    "name_en": "IT services",
    "group": "account",
    "debit_account": "6540",
    "credit_account": "1930",
    "confidence": 0.9,
    "description_sv": "",
    "risk_level": "low",
    "requires_review": False,
  }

  def test_judges_a_suggestion_on_the_accounts_it_names_and_the_vat_its_treatment_books(self) -> None:
    assert proposal_facts(self.ACCOUNT_PROPOSAL, self.TX) == BookingReviewFacts(
      ["6540", "1930"], [BookingReviewBankRow("spotify", Decimal(119))], ["standard_25"]
    )

  def test_reads_a_learned_patterns_vat_lines_when_the_suggestion_names_no_treatment(self) -> None:
    learned = {
      **self.ACCOUNT_PROPOSAL,
      "template_id": "cp:1",
      "source": "counterparty",
      "booking": {"kind": "counterparty", "counterparty_template_id": "cp-1"},
      "line_pattern": [
        {"account": "6540", "type": "business", "side": "debit", "ratio": 1},
        {"account": "2641", "type": "vat", "side": "debit", "vat_rate": 0.25},
      ],
      "vat_treatment": None,
    }
    assert proposal_facts(learned, self.TX).vat_classes == ["standard_25"]
    assert proposal_facts({**learned, "line_pattern": None}, self.TX).vat_classes is None
    # Added in the port: the pattern's other answers.
    for vat_line, expected in (
      ({"account": "2645", "vat_rate": 0.25}, ["reverse_charge"]),
      ({"account": "2614", "vat_rate": 0.25}, ["reverse_charge"]),
      ({"account": "2641", "vat_rate": 0.12}, ["reduced_12"]),
      ({"account": "2641", "vat_rate": 0.06}, ["reduced_6"]),
      ({"account": "2641"}, None),
      ({"account": "2641", "vat_rate": 0}, None),
    ):
      assert proposal_facts({**learned, "line_pattern": [{"type": "vat", "side": "debit", **vat_line}]}, self.TX).vat_classes == expected
    assert proposal_facts({**learned, "line_pattern": learned["line_pattern"][:1]}, self.TX).vat_classes == ["none"]

  def test_marks_the_suggestions_a_rule_matches_review_blocked_and_leaves_the_rest(self) -> None:
    other = {
      **self.ACCOUNT_PROPOSAL,
      "template_id": "account:5410",
      "debit_account": "5410",
      "booking": {**self.ACCOUNT_PROPOSAL["booking"], "account": "5410"},
    }
    marked = mark_blocked_proposals([self.ACCOUNT_PROPOSAL, other], self.TX, [rule(accounts=["6540"])])
    assert marked[0]["review_blocked"] is True
    assert "review_blocked" not in marked[1]
    assert mark_blocked_proposals([self.ACCOUNT_PROPOSAL], self.TX, []) == [self.ACCOUNT_PROPOSAL]


def test_every_source_type_is_decided() -> None:
  """The TS's Record<JournalEntrySourceType, ...>, which did not compile with a source type missing."""
  assert set(BOOKING_REVIEW_SOURCES) == set(get_args(JournalEntrySourceType.__value__))
