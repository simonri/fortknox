"""Port of src/lib/documents/bank-match/__tests__/card-token.test.ts."""

from api.documents.bank_match.card_token import card_evidence, card_tokens_in, normalise_card_last4


class TestCardTokensIn:
  def test_reads_the_banks_k_token_and_masked_card_numbers(self) -> None:
    assert card_tokens_in(["X CORP. PAID FEATURES K3667"]) == ["3667"]
    assert card_tokens_in(["SPOTIFY ****1234"]) == ["1234"]
    assert card_tokens_in(["SPOTIFY XXXX 1234"]) == ["1234"]
    assert card_tokens_in(["Kortköp", "Kort 4321"]) == ["4321"]
    assert card_tokens_in(["kortnr: *5678"]) == ["5678"]

  def test_reads_no_card_from_other_digits_amounts_years_order_numbers_words_ending_in_k(self) -> None:
    assert card_tokens_in(["BETALNING 2026-10-05 3667"]) == []
    assert card_tokens_in(["ORDER 12345678"]) == []
    assert card_tokens_in(["BOK2026", "K36670", "PACK3667"]) == []
    assert card_tokens_in([None, None, ""]) == []

  def test_names_each_card_once(self) -> None:
    assert card_tokens_in(["K3667", "X K3667 ****3667"]) == ["3667"]


class TestNormaliseCardLast4:
  def test_takes_four_digits_as_printed_nothing_else(self) -> None:
    assert normalise_card_last4("3667") == "3667"
    assert normalise_card_last4("•• 3667") == "3667"
    assert normalise_card_last4("**** 3667") == "3667"
    assert normalise_card_last4("36671") is None
    assert normalise_card_last4("") is None
    assert normalise_card_last4(3667) is None


class TestCardEvidence:
  def test_agrees_contradicts_or_says_nothing(self) -> None:
    assert card_evidence("3667", ["X CORP. K3667"]) == "agrees"
    assert card_evidence("1234", ["X CORP. K3667"]) == "contradicts"
    assert card_evidence("3667", ["X CORP."]) == "none"
    assert card_evidence(None, ["X CORP. K3667"]) == "none"
    assert card_evidence("3667", ["K1234", "K3667"]) == "agrees"
