"""Port of src/lib/bookkeeping/__tests__/skatteverket-payment.test.ts (7 cases)."""

from typing import Any

from api.bookkeeping.skatteverket_payment import is_skatteverket_payment
from api.tests.fixtures.accounted_rows import make_transaction


def out(description: str, **extra: Any) -> dict[str, Any]:
  return make_transaction(**{"amount": -12225, "merchant_name": None, "description": description, "original_description": description, **extra})


class TestIsSkatteverketPayment:
  def test_recognises_the_name_with_the_padded_skattekonto_bankgiro_crm_1275(self) -> None:
    assert is_skatteverket_payment(out("SKATTEVERKET     BG 0000050501055 Bg-bet. via internet")) is True

  def test_recognises_the_bank_short_name_skv(self) -> None:
    assert is_skatteverket_payment(out("SKV: Bg-bet. via internet")) is True

  def test_recognises_the_bankgiro_alone_written_either_way(self) -> None:
    assert is_skatteverket_payment(out("BG 5050-1055 OCR 1655771133592")) is True
    assert is_skatteverket_payment(out("Bankgiro 50501055")) is True

  def test_recognises_the_counterparty_account_when_the_text_says_nothing(self) -> None:
    assert is_skatteverket_payment(out("Bg-bet. via internet", counterparty_account="5050-1055")) is True

  def test_reads_the_merchant_name_too(self) -> None:
    assert is_skatteverket_payment(out("INTERNET BET 4", merchant_name="Skatteverket")) is True

  def test_leaves_money_in_from_skatteverket_alone_a_rot_rut_payout_is_not_a_payment_to_it(self) -> None:
    assert is_skatteverket_payment(out("SKATTEVERKET ROT UTBETALNING", amount=4500)) is False

  def test_does_not_match_other_payees_words_that_only_start_like_it_or_another_bankgiro(self) -> None:
    assert is_skatteverket_payment(out("TELIA SVERIGE AB BG 5051-6905")) is False
    assert is_skatteverket_payment(out("SKVALLERBUTIKEN AB")) is False
    assert is_skatteverket_payment(out("Faktura 50501055")) is False
