"""src/lib/reconciliation/__tests__/voucher-candidate.test.ts against api.reconciliation.voucher_candidate (pure)."""

from typing import Any

from api.reconciliation.voucher_candidate import has_voucher_candidate


def line(debit: Any, credit: Any) -> dict[str, Any]:
  """A ledger line as the candidate RPCs project it: SEK columns, no FX."""
  return {"debit_amount": debit, "credit_amount": credit}


class TestHasVoucherCandidate:
  def test_matches_money_out_against_a_credit_of_the_same_amount(self) -> None:
    assert has_voucher_candidate(-1250, [line(0, 1250)], "SEK") is True

  def test_matches_money_in_against_a_debit_of_the_same_amount(self) -> None:
    assert has_voucher_candidate(1250, [line(1250, 0)], "SEK") is True

  def test_rejects_a_same_amount_line_on_the_wrong_side(self) -> None:
    # A credit cannot settle an incoming payment: the bank account is debited when money arrives.
    assert has_voucher_candidate(1250, [line(0, 1250)], "SEK") is False
    assert has_voucher_candidate(-1250, [line(1250, 0)], "SEK") is False

  def test_requires_equality_to_the_ore(self) -> None:
    assert has_voucher_candidate(-1250.5, [line(0, 1250.5)], "SEK") is True
    assert has_voucher_candidate(-1250.5, [line(0, 1250.49)], "SEK") is False
    assert has_voucher_candidate(-1250, [line(0, 1249.99)], "SEK") is False

  def test_compares_as_integer_ore_so_float_noise_cannot_decide_it(self) -> None:
    # 0.1 + 0.2 is 0.30000000000000004; a raw == would say these differ.
    assert 0.1 + 0.2 != 0.3
    assert has_voucher_candidate(-(0.1 + 0.2), [line(0, 0.3)], "SEK") is True

  def test_handles_postgrest_numeric_strings_on_the_ledger_side(self) -> None:
    assert has_voucher_candidate(-1250, [{"debit_amount": "0", "credit_amount": "1250.00"}], "SEK") is True

  def test_finds_a_candidate_anywhere_in_the_list(self) -> None:
    lines = [line(0, 99), line(500, 0), line(0, 1250)]
    assert has_voucher_candidate(-1250, lines, "SEK") is True

  def test_returns_false_for_an_empty_candidate_list(self) -> None:
    assert has_voucher_candidate(-1250, [], "SEK") is False

  def test_never_claims_a_candidate_on_a_foreign_account_whose_lines_carry_no_fx_amount(self) -> None:
    # get_account_gl_lines_for_matching projects neither currency nor amount_in_currency, so on a EUR account no row
    # can be expressed in EUR. Reading the raw SEK columns would offer a 1 250 SEK leg for a 1 250 EUR bank line.
    assert has_voucher_candidate(-1250, [line(0, 1250)], "EUR") is False

  def test_matches_a_foreign_line_that_does_carry_the_amount_in_that_currency(self) -> None:
    assert has_voucher_candidate(-1250, [{"debit_amount": 0, "credit_amount": 14375, "currency": "EUR", "amount_in_currency": 1250}], "EUR") is True

  def test_ignores_a_zero_amount_row_and_zero_amount_lines(self) -> None:
    # A zero bank row is not a settlement question, and a zero ledger line settles nothing.
    assert has_voucher_candidate(0, [line(0, 0)], "SEK") is False
    assert has_voucher_candidate(-1250, [line(0, 0)], "SEK") is False
