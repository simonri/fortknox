"""Port of src/lib/documents/__tests__/core-receipt-matcher.test.ts (40 cases; each it.each table is one case)."""

import pytest
from api.documents.core_receipt_matcher import (
  FALLBACK_CONFIDENCE_FACTOR,
  ProminentAmount,
  ProminentAmountMatch,
  amount_variance_for_match,
  best_prominent_amount_variance,
  calculate_match_confidence,
  calculate_merchant_similarity,
  levenshtein_distance,
  normalize_for_match,
  normalize_merchant_name,
)
from api.money import round_ore
from api.tests.port_manifest import pending_repin

# amountAgreesForMatch is core-receipt-matcher.ts at the pin, which documents.delta.02 ports: these cases wait for it
# (not strict, so its executor's run stays green while it lands it) and must pass once it closes.
AT_THE_PIN = pytest.mark.xfail(
  condition="src/lib/documents/core-receipt-matcher.ts" in pending_repin("files"),
  reason="core-receipt-matcher.ts at the pin (amount_agrees_for_match) lands with documents.delta.02",
  strict=False,
)


def amount_agrees_for_match(*args: object) -> bool | None:
  from api.documents import core_receipt_matcher

  return core_receipt_matcher.amount_agrees_for_match(*args)  # type: ignore[attr-defined]


class TestLevenshteinDistance:
  def test_returns_0_for_identical_strings(self) -> None:
    assert levenshtein_distance("abc", "abc") == 0

  def test_returns_length_of_other_string_for_empty_string(self) -> None:
    assert levenshtein_distance("", "abc") == 3
    assert levenshtein_distance("abc", "") == 3

  def test_calculates_correct_edit_distance(self) -> None:
    assert levenshtein_distance("kitten", "sitting") == 3
    assert levenshtein_distance("saturday", "sunday") == 3


class TestNormalizeMerchantName:
  def test_lowercases_and_trims(self) -> None:
    assert normalize_merchant_name("  ICA MAXI  ") == "ica maxi"

  def test_removes_swedish_company_suffixes(self) -> None:
    assert normalize_merchant_name("Telia AB") == "telia"

  def test_removes_special_characters_but_keeps_swedish_letters(self) -> None:
    assert normalize_merchant_name("Café Överkås!") == "café överkås"

  def test_collapses_whitespace(self) -> None:
    assert normalize_merchant_name("ica   maxi   stockholm") == "ica maxi stockholm"


class TestCalculateMerchantSimilarity:
  def test_returns_1_for_exact_match(self) -> None:
    assert calculate_merchant_similarity("ICA Maxi", "ICA Maxi") == 1

  def test_returns_1_for_match_after_normalization(self) -> None:
    assert calculate_merchant_similarity("Telia AB", "telia") == 1

  def test_returns_0_9_when_one_contains_the_other(self) -> None:
    assert calculate_merchant_similarity("ICA", "ICA MAXI STOCKHOLM") == 0.9

  def test_returns_0_for_empty_strings(self) -> None:
    assert calculate_merchant_similarity("", "abc") == 0
    assert calculate_merchant_similarity("abc", "") == 0

  def test_returns_score_between_0_and_1_for_partial_matches(self) -> None:
    score = calculate_merchant_similarity("ICA Maxi", "Coop Forum")
    assert 0 <= score <= 1

  def test_gives_high_score_for_word_overlap(self) -> None:
    assert calculate_merchant_similarity("ICA Maxi Stockholm", "ICA Maxi Solna") > 0.7


class TestCalculateMatchConfidence:
  def test_gives_high_confidence_for_exact_date_amount_and_merchant(self) -> None:
    result = calculate_match_confidence(0, 0, 1.0)
    assert result.confidence > 0.9
    assert {"Exakt datum", "Exakt belopp", "Handlare matchar"} <= set(result.match_reasons)

  def test_gives_lower_confidence_when_date_is_off(self) -> None:
    assert calculate_match_confidence(2, 0, 1.0).confidence < calculate_match_confidence(0, 0, 1.0).confidence

  def test_gives_lower_confidence_when_amount_is_off(self) -> None:
    assert calculate_match_confidence(0, 0.03, 1.0).confidence < calculate_match_confidence(0, 0, 1.0).confidence

  def test_gives_lower_confidence_with_no_merchant_similarity_when_other_signals_are_imperfect(self) -> None:
    assert calculate_match_confidence(1, 0.02, 0).confidence < calculate_match_confidence(1, 0.02, 0.8).confidence

  def test_respects_custom_tolerances(self) -> None:
    narrow = calculate_match_confidence(2, 0.03, 0.5, 3, 0.05)
    wide = calculate_match_confidence(2, 0.03, 0.5, 7, 0.10)
    assert wide.confidence > narrow.confidence

  def test_drops_the_amount_signal_when_amount_variance_is_none_cross_currency(self) -> None:
    result = calculate_match_confidence(0, None, 1.0)
    assert result.confidence > 0.9
    assert "Exakt belopp" not in result.match_reasons
    assert "Exakt datum" in result.match_reasons
    assert "Handlare matchar" in result.match_reasons

  def test_does_not_let_a_coincidental_number_reward_a_cross_currency_mismatch(self) -> None:
    same_number = calculate_match_confidence(5, 0, 0, 120)
    uncomparable = calculate_match_confidence(5, None, 0, 120)
    assert uncomparable.confidence < same_number.confidence


class TestAmountVarianceForMatch:
  def test_compares_raw_magnitudes_for_same_currency_rows_expense_sign_agnostic(self) -> None:
    assert amount_variance_for_match(750, "EUR", None, -750, "EUR", -8625) == 0

  def test_does_not_match_750_eur_against_750_sek_the_reported_bug(self) -> None:
    assert amount_variance_for_match(750, "EUR", None, -750, "SEK", -750) is None

  def test_normalises_to_sek_when_a_rate_is_available_and_matches_the_equivalent_charge(self) -> None:
    v = amount_variance_for_match(750, "EUR", 8625, -8505, "SEK", -8505)
    assert v is not None
    assert v < 0.05

  def test_flags_a_real_sek_mismatch_as_a_large_variance(self) -> None:
    v = amount_variance_for_match(750, "EUR", 8625, -500, "SEK", -500)
    assert v is not None and v > 0.05

  def test_returns_none_when_there_is_no_underlag_total_or_it_is_zero(self) -> None:
    assert amount_variance_for_match(None, "SEK", None, -100, "SEK", -100) is None
    assert amount_variance_for_match(0, "SEK", 0, -100, "SEK", -100) is None

  def test_treats_currency_codes_case_insensitively(self) -> None:
    assert amount_variance_for_match(100, "eur", None, -100, "EUR", -1150) == 0


@AT_THE_PIN
class TestAmountAgreesForMatch:
  def test_agrees_on_the_same_sum_to_the_ore_in_one_currency_sign_agnostic(self) -> None:
    assert amount_agrees_for_match(182, "SEK", None, -182, "SEK", -182) is True
    assert amount_agrees_for_match(182.004, "SEK", None, -182, "SEK", -182) is True
    assert amount_agrees_for_match(100, "eur", None, -100, "EUR", -1150) is True

  def test_does_not_agree_on_a_near_sum_the_score_still_rewards(self) -> None:
    # crm#1962: 185 against 182 is inside AMOUNT_TOLERANCE_PERCENT and is another sum.
    variance = amount_variance_for_match(185, "SEK", None, -182, "SEK", -182)
    assert variance is not None and variance < 0.05
    assert amount_agrees_for_match(185, "SEK", None, -182, "SEK", -182) is False
    assert amount_agrees_for_match(182.01, "SEK", None, -182, "SEK", -182) is False

  def test_agrees_on_a_converted_total_within_the_rate_spread_not_beyond_it(self) -> None:
    # 750 EUR is about 8625 SEK: -8505 SEK is 1.4% off, -7500 SEK 13% off.
    assert amount_agrees_for_match(750, "EUR", 8625, -8505, "SEK", -8505) is True
    assert amount_agrees_for_match(750, "EUR", 8625, -7500, "SEK", -7500) is False

  def test_cannot_say_without_a_comparable_amount(self) -> None:
    assert amount_agrees_for_match(None, "SEK", None, -100, "SEK", -100) is None
    assert amount_agrees_for_match(0, "SEK", None, -100, "SEK", -100) is None
    assert amount_agrees_for_match(750, "EUR", None, -750, "SEK", -750) is None


class TestBestProminentAmountVariance:
  def test_picks_the_closest_of_several_printed_amounts_and_names_it(self) -> None:
    best = best_prominent_amount_variance(
      [ProminentAmount(amount=49, label="Månadspris"), ProminentAmount(amount=2500, label="Engångspris")], "SEK", -2500, "SEK", -2500
    )
    assert best == ProminentAmountMatch(variance=0, amount=2500, label="Engångspris")

  def test_returns_none_when_nothing_is_comparable(self) -> None:
    assert best_prominent_amount_variance([], "SEK", -2500, "SEK", -2500) is None
    assert best_prominent_amount_variance([{"amount": 2500, "label": None}], "EUR", -2500, "SEK", -2500) is None
    assert best_prominent_amount_variance([{"amount": 0, "label": None}], "SEK", -2500, "SEK", -2500) is None

  def test_the_discount_factor_keeps_fallback_agreement_below_certainty(self) -> None:
    confidence = calculate_match_confidence(0, 0, 0).confidence
    discounted = round_ore(confidence * FALLBACK_CONFIDENCE_FACTOR)
    assert confidence == 1
    assert discounted < 1

  def test_a_disagreeing_fallback_amount_scores_no_better_than_a_disagreeing_total(self) -> None:
    as_total = calculate_match_confidence(0, 1.4, 0.9).confidence
    as_fallback = round_ore(as_total * FALLBACK_CONFIDENCE_FACTOR)
    assert as_fallback <= as_total
    assert as_fallback < 0.6


class TestNormalizeForMatch:
  def test_leaves_the_frozen_key_normalizer_alone(self) -> None:
    assert normalize_merchant_name("Telia AB") == "telia"
    assert normalize_merchant_name("Café Överkås!") == "café överkås"

  def test_strips_the_swedish_card_rails(self) -> None:
    assert normalize_for_match("Ryde Sweden AB  K8066 Kortköp/uttag") == "ryde sweden"
    assert normalize_for_match("Kortköp 260612 Prime Video") == "prime video"
    assert normalize_for_match("ELGIGANTEN S/25-07-14") == "elgiganten s"

  def test_folds_the_three_ways_banks_mangle_swedish_letters(self) -> None:
    a = normalize_for_match("Alviks kött och fisk")
    assert normalize_for_match("Alviks koett och fisk") == a
    assert normalize_for_match("Alviks k??tt och fisk") != ""

  def test_keeps_both_sides_of_a_processor_marker(self) -> None:
    assert "ikea" in normalize_for_match("K*IKEA GALLE")
    assert "google" in normalize_for_match("GOOGLE*PLAY")

  def test_drops_legal_forms_and_reference_numbers(self) -> None:
    assert normalize_for_match("Adobe Systems Software Ireland Ltd") == "adobe systems software ireland"
    assert normalize_for_match("GOOGLE  ADS8047863617") == "google ads"


# Every pair a human actually made in production (invoice_inbox_items.matched_transaction_id): recall targets.
CONFIRMED = [
  ("APPLE COM/SE", "APPLE COM/SE/25-02-20"),
  ("Word and Sound Medien GmbH", "Word and Sound GmbH"),
  ("Anomaly", "ANOMALY,SAN FRANCISCO,US Kortköp"),
  ("Tradera Marketplace AB", "TRADERA 1022"),
  ("DigitalOcean LLC", "DIGITALOCEAN.COM      AMSTERDAM Kortköp/uttag"),
  ("Cinode AB", "WWW.CINODE.COM"),
  ("Kjell & Company", "KjellCo Oktober"),
  ("Hostinger International Ltd.", "Hostinger Apr JW"),
  ("OpenAI OpCo, LLC", "OPENAI *CHATGP"),
  ("Google Ads", "GOOGLE  ADS8047863617"),
  ("Elgiganten", "ELGIGANTEN S/25-07-14"),
  ("Hanko GmbH", "HANKO IO"),
  ("Panduro", "PANDURO LUND"),
  ("Rusta Lindingö 135", "RUSTA LINDING?? 135"),
  ("Loopia AB", "Loopia"),
  ("Kilo Code", "KILO CODE INC,SAN FRANCISCO,US Kortköp"),
  ("DNH GODADDY", "DNH GODADDY /25-07-06"),
  ("Adobe Systems Software Ireland Ltd", "Adobe"),
  ("Lennart & Bror Kött (Alviks kött och fisk AB)", "Alviks koett och fisk K3667 Kortköp/uttag"),
  ("Ryde Sweden AB", "Ryde Sweden AB  K8066 Kortköp/uttag"),
  ("IKEA", "K*IKEA GALLE"),
  ("Espresso House", "ESPRESSO HOUSE 1234 STOCKHOLM"),
]

# Aggressive folding buys recall; these guard the price of it.
DIFFERENT = [
  ("Cloudflare", "Clas Ohlson"),
  ("SJ AB", "Skatteverket"),
  ("Adobe", "Apple"),
  ("ICA Maxi Stockholm", "Coop Solna"),
  ("Anthropic, PBC", "Anomaly"),
  ("Hostinger International Ltd.", "Hanko GmbH"),
  ("Google Ads", "Google Cloud EMEA Limited"),
]


class TestCalculateMerchantSimilarityOnRealConfirmedPairs:
  @pytest.mark.parametrize(("receipt", "bank"), CONFIRMED)
  def test_recognises(self, receipt: str, bank: str) -> None:
    assert calculate_merchant_similarity(receipt, bank) >= 0.6

  @pytest.mark.parametrize(("a", "b"), DIFFERENT)
  def test_keeps_apart(self, a: str, b: str) -> None:
    assert calculate_merchant_similarity(a, b) < 0.6


class TestPaymentWordsAreNotMerchantNames:
  def test_sees_through_an_expense_reimbursement(self) -> None:
    assert calculate_merchant_similarity("Utlägg Norwegian", "Norwegian Air Shuttle AOC AS") > 0.8

  def test_sees_through_a_transfer(self) -> None:
    assert calculate_merchant_similarity("Kontorsplatser j Bg-bet. via internet", "Kontorsplatser AB") > 0.8

  def test_still_tells_two_different_merchants_apart(self) -> None:
    assert calculate_merchant_similarity("Utlägg Norwegian", "Scandinavian Airlines System") < 0.5


class TestJsSemantics:
  """Python-only: the places where Python's regex or string semantics would differ from the TS."""

  def test_matches_node_on_unicode_word_edges_and_utf16_lengths(self) -> None:
    # JS \b is ASCII: "å" is no word character, so "ab" right after it is a whole word (Node: "å ltd").
    assert normalize_merchant_name("Bolaget för X") == "bolaget x"
    assert normalize_merchant_name("Åab Ltd") == "å ltd"
    # The non-breaking space is JS whitespace.
    assert normalize_merchant_name("ICA MAXI") == "ica maxi"
    # An emoji is two UTF-16 code units.
    assert levenshtein_distance("a\U0001f600", "a") == 2
