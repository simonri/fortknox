"""Ports of src/lib/invoices/__tests__/rot-rut-payout-matching.test.ts (15), rot-rut-payout-set-matching.test.ts (12)
and rot-rut-overview.test.ts (3): pure functions, same scenarios and expected values."""

from itertools import count
from typing import Any

from api.invoices.rot_rut_overview import ready_tile_of
from api.invoices.rot_rut_payout_matching import (
  expected_rot_rut_payout_amount,
  find_rot_rut_payout_match,
  get_rot_rut_payout_match_target_state,
  is_matchable_rot_rut_payout_request,
  mentions_skatteverket,
)
from api.invoices.rot_rut_payout_set_matching import find_rot_rut_payout_set_match, match_transactions_to_rot_rut_payout_sets

_ids = count(1)


def make_transaction(**overrides: Any) -> dict[str, Any]:
  """tests/helpers.ts makeTransaction: the fields the matchers read."""
  return {
    "id": f"tx-{next(_ids)}",
    "date": "2024-06-15",
    "description": "ICA MAXI STOCKHOLM",
    "amount": -299.0,
    "currency": "SEK",
    "is_business": None,
    "journal_entry_id": None,
    "merchant_name": "ICA Maxi",
    **overrides,
  }


def make_request(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "rr-1",
    "name": "ROT 2026-07",
    "deduction_type": "rot",
    "status": "submitted",
    "requested_total": 3000,
    "decided_total": None,
    "settlement_journal_entry_id": None,
    **overrides,
  }


class TestExpectedRotRutPayoutAmount:
  def test_prefers_the_recorded_beslut_over_the_requested_total(self) -> None:
    assert expected_rot_rut_payout_amount(make_request()) == 3000
    assert expected_rot_rut_payout_amount(make_request(decided_total=2500)) == 2500

  def test_coerces_postgrest_numeric_strings(self) -> None:
    assert expected_rot_rut_payout_amount(make_request(requested_total="3000.00")) == 3000
    assert expected_rot_rut_payout_amount(make_request(decided_total="2499.995")) == 2500


class TestGetRotRutPayoutMatchTargetState:
  def test_is_matchable_for_open_unsettled_requests_including_a_voucher_less_paid_beslut(self) -> None:
    for status in ("generated", "submitted", "partially_paid", "paid"):
      assert get_rot_rut_payout_match_target_state(make_request(status=status)) == "matchable"

  def test_is_settled_only_once_a_settlement_voucher_exists(self) -> None:
    assert get_rot_rut_payout_match_target_state(make_request(settlement_journal_entry_id="je-1")) == "settled"
    assert get_rot_rut_payout_match_target_state(make_request(status="paid", settlement_journal_entry_id="je-1")) == "settled"

  def test_suggests_a_voucher_less_paid_request_for_its_payout(self) -> None:
    tx = make_transaction(amount=2500, description="Skatteverket")
    request = make_request(status="paid", decided_total=2500)
    match = find_rot_rut_payout_match(tx, [request])
    assert match is not None
    assert match["request"]["id"] == "rr-1"

  def test_is_not_open_for_cancelled_rejected_or_missing_requests(self) -> None:
    assert get_rot_rut_payout_match_target_state(make_request(status="cancelled")) == "not_open"
    assert get_rot_rut_payout_match_target_state(make_request(status="rejected")) == "not_open"
    assert get_rot_rut_payout_match_target_state(None) == "not_open"
    assert is_matchable_rot_rut_payout_request(None) is False


class TestMentionsSkatteverket:
  def test_matches_the_agency_name_or_the_skv_abbreviation_in_description_or_merchant(self) -> None:
    assert mentions_skatteverket({"amount": 1, "description": "Utbetalning SKATTEVERKET"}) is True
    assert mentions_skatteverket({"amount": 1, "description": "Ins. SKV rot"}) is True
    assert mentions_skatteverket({"amount": 1, "merchant_name": "Skatteverket"}) is True
    assert mentions_skatteverket({"amount": 1, "description": "Kund AB faktura 12"}) is False
    # "skvadron" must not count as SKV: the abbreviation needs word boundaries.
    assert mentions_skatteverket({"amount": 1, "description": "Skvadron AB"}) is False


class TestFindRotRutPayoutMatch:
  def test_returns_none_with_no_open_requests(self) -> None:
    assert find_rot_rut_payout_match(make_transaction(amount=3000), []) is None

  def test_matches_an_exact_amount_income_row_at_0_85(self) -> None:
    tx = make_transaction(amount=3000, description="Insättning")
    assert find_rot_rut_payout_match(tx, [make_request()]) == {"request": make_request(), "confidence": 0.85, "matchMethod": "amount"}

  def test_boosts_to_0_95_when_skatteverket_is_named(self) -> None:
    match = find_rot_rut_payout_match(make_transaction(amount=3000, description="Skatteverket utbetalning"), [make_request()])
    assert match is not None
    assert (match["confidence"], match["matchMethod"]) == (0.95, "amount_skatteverket")

  def test_compares_against_the_beslut_amount_when_one_is_recorded(self) -> None:
    request = make_request(decided_total=2500)
    match = find_rot_rut_payout_match(make_transaction(amount=2500, description="Skatteverket"), [request])
    assert match is not None
    assert match["request"]["id"] == "rr-1"
    assert find_rot_rut_payout_match(make_transaction(amount=3000), [request]) is None

  def test_never_fuzzy_matches_an_ore_off_is_not_this_request(self) -> None:
    assert find_rot_rut_payout_match(make_transaction(amount=3000.01, description="Skatteverket"), [make_request()]) is None

  def test_ignores_expenses_non_sek_rows_and_unmatchable_requests(self) -> None:
    assert find_rot_rut_payout_match(make_transaction(amount=-3000), [make_request()]) is None
    assert find_rot_rut_payout_match(make_transaction(amount=3000, currency="EUR"), [make_request()]) is None
    assert find_rot_rut_payout_match(make_transaction(amount=3000), [make_request(settlement_journal_entry_id="je-1")]) is None
    assert find_rot_rut_payout_match(make_transaction(amount=3000), [make_request(status="cancelled")]) is None

  def test_treats_a_null_currency_as_sek(self) -> None:
    match = find_rot_rut_payout_match(make_transaction(amount=3000, currency=None), [make_request()])
    assert match is not None
    assert match["request"]["id"] == "rr-1"

  def test_refuses_to_guess_between_two_open_requests_with_the_same_amount(self) -> None:
    tx = make_transaction(amount=3000, description="Skatteverket")
    pool = [make_request(id="rr-1"), make_request(id="rr-2", name="RUT 2026-07", deduction_type="rut")]
    assert find_rot_rut_payout_match(tx, pool) is None
    # ...but picks the unique hit when the other differs in amount.
    distinct = [make_request(id="rr-1"), make_request(id="rr-2", requested_total=4500)]
    match = find_rot_rut_payout_match(tx, distinct)
    assert match is not None
    assert match["request"]["id"] == "rr-1"


def set_request(id_: str, requested_total: float, **overrides: Any) -> dict[str, Any]:
  return make_request(id=id_, name=f"ROT {id_}", requested_total=requested_total, **overrides)


A = set_request("rr-a", 3000)
B = set_request("rr-b", 2250)
C = set_request("rr-c", 1200.5)


def ids(match: dict[str, Any] | None) -> list[str]:
  assert match is not None
  return sorted(r["id"] for r in match["requests"])


class TestFindRotRutPayoutSetMatch:
  def test_returns_none_with_no_open_requests_or_no_closing_set(self) -> None:
    assert find_rot_rut_payout_set_match(make_transaction(amount=3000), []) is None
    # 3000 + 2250 = 5250; 5000 closes nothing.
    assert find_rot_rut_payout_set_match(make_transaction(amount=5000), [A, B]) is None

  def test_matches_a_single_begaran_exactly_like_the_1_1_matcher(self) -> None:
    match = find_rot_rut_payout_set_match(make_transaction(amount=3000, description="Insättning"), [A, B])
    assert match == {"requests": [A], "total": 3000, "confidence": 0.85, "matchMethod": "amount"}

  def test_matches_the_sum_of_several_begaran_paid_in_one_transfer(self) -> None:
    match = find_rot_rut_payout_set_match(make_transaction(amount=6450.5, description="Skatteverket utbetalning"), [A, B, C])
    assert ids(match) == ["rr-a", "rr-b", "rr-c"]
    assert match is not None
    assert (match["total"], match["confidence"], match["matchMethod"]) == (6450.5, 0.9, "amount_sum_skatteverket")

  def test_sums_against_the_beslut_amount_when_one_is_recorded(self) -> None:
    decided = set_request("rr-d", 3000, decided_total=2500)
    match = find_rot_rut_payout_set_match(make_transaction(amount=4750), [decided, B])
    assert match is not None
    assert match["total"] == 4750
    assert find_rot_rut_payout_set_match(make_transaction(amount=5250), [decided, B]) is None

  def test_still_matches_when_skatteverket_is_not_named_at_lower_confidence(self) -> None:
    match = find_rot_rut_payout_set_match(make_transaction(amount=5250, description="Insättning"), [A, B])
    assert ids(match) == ["rr-a", "rr-b"]
    assert match is not None
    assert (match["confidence"], match["matchMethod"]) == (0.8, "amount_sum")

  def test_never_fuzzy_matches_an_ore_off_closes_nothing(self) -> None:
    assert find_rot_rut_payout_set_match(make_transaction(amount=5250.01, description="Skatteverket"), [A, B]) is None

  def test_refuses_an_ambiguous_answer_two_different_sets_of_the_same_size_close_the_row(self) -> None:
    twin = set_request("rr-twin", 3000)
    # {A, B} and {twin, B} both sum to 5250.
    assert find_rot_rut_payout_set_match(make_transaction(amount=5250), [A, B, twin]) is None
    # With the twin gone the answer is unique again.
    assert find_rot_rut_payout_set_match(make_transaction(amount=5250), [A, B]) is not None

  def test_ignores_expenses_non_sek_rows_and_unmatchable_requests(self) -> None:
    assert find_rot_rut_payout_set_match(make_transaction(amount=-5250), [A, B]) is None
    assert find_rot_rut_payout_set_match(make_transaction(amount=5250, currency="EUR"), [A, B]) is None
    settled = set_request("rr-a", 3000, settlement_journal_entry_id="je-1")
    assert find_rot_rut_payout_set_match(make_transaction(amount=5250), [settled, B]) is None
    cancelled = set_request("rr-a", 3000, status="cancelled")
    assert find_rot_rut_payout_set_match(make_transaction(amount=5250), [cancelled, B]) is None

  def test_respects_the_set_size_cap(self) -> None:
    tx = make_transaction(amount=6450.5)
    assert find_rot_rut_payout_set_match(tx, [A, B, C], {"maxSize": 2}) is None
    assert find_rot_rut_payout_set_match(tx, [A, B, C], {"maxSize": 3}) is not None


class TestMatchTransactionsToRotRutPayoutSets:
  def test_pairs_rows_newest_first_and_drains_the_pool_so_a_begaran_is_offered_once(self) -> None:
    rows = [
      make_transaction(id="tx-1", amount=5250, date="2026-07-12"),
      make_transaction(id="tx-2", amount=5250, date="2026-07-10"),
      make_transaction(id="tx-3", amount=1200.5, date="2026-07-09"),
    ]
    out = match_transactions_to_rot_rut_payout_sets(rows, [A, B, C])
    assert list(out) == ["tx-1", "tx-3"]
    assert ids(out["tx-1"]) == ["rr-a", "rr-b"]
    assert [r["id"] for r in out["tx-3"]["requests"]] == ["rr-c"]

  def test_skips_booked_reviewed_and_hinted_rows_and_a_hinted_begaran_leaves_the_pool(self) -> None:
    rows = [
      make_transaction(id="tx-booked", amount=5250, journal_entry_id="je-9"),
      make_transaction(id="tx-reviewed", amount=5250, is_business=True),
      make_transaction(id="tx-hinted", amount=3000, potential_rot_rut_payout_request_id="rr-a"),
      make_transaction(id="tx-set", amount=5250),
      make_transaction(id="tx-rest", amount=3450.5),
    ]
    out = match_transactions_to_rot_rut_payout_sets(rows, [A, B, C])
    # A is claimed by the hint, so 5250 (A + B) cannot close; B + C = 3450.5 can.
    assert list(out) == ["tx-rest"]
    assert ids(out["tx-rest"]) == ["rr-b", "rr-c"]

  def test_returns_an_empty_map_without_rows_or_requests(self) -> None:
    assert match_transactions_to_rot_rut_payout_sets([], [A]) == {}
    assert match_transactions_to_rot_rut_payout_sets([make_transaction(amount=3000)], []) == {}


class TestReadyTileOf:
  def test_counts_gron_teknik_as_ready_next_to_rot_and_rut(self) -> None:
    tile = ready_tile_of({"rot": 2, "rut": 1, "gron_teknik": 80})
    assert tile["ready"] == 83
    assert tile["parts"] == [{"kind": "rot", "count": 2}, {"kind": "rut", "count": 1}, {"kind": "gron_teknik", "count": 80}]

  def test_reads_the_gron_teknik_count_for_an_installer_with_only_gron_teknik(self) -> None:
    assert ready_tile_of({"rot": 0, "rut": 0, "gron_teknik": 160}) == {"ready": 160, "parts": [{"kind": "gron_teknik", "count": 160}]}

  def test_lists_only_the_kinds_that_have_invoices_in_rot_rut_gron_teknik_order(self) -> None:
    assert ready_tile_of({"rot": 0, "rut": 4, "gron_teknik": 0})["parts"] == [{"kind": "rut", "count": 4}]
    assert ready_tile_of({"rot": 0, "rut": 0, "gron_teknik": 0}) == {"ready": 0, "parts": []}
