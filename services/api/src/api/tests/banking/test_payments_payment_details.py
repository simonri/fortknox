"""Port of src/lib/payments/__tests__/payment-details.test.ts: api.transactions.payments.payment_details."""

from api.transactions.payments.payment_details import clean_supplier_payment_details, is_valid_bic, is_valid_iban, stated_payee_columns

NOTHING_STATED = {"payee_bankgiro": None, "payee_plusgiro": None, "payee_iban": None, "payee_bic": None}


class TestIsValidIban:
  def test_accepts_a_real_iban_with_or_without_spaces_and_rejects_a_misread_digit(self) -> None:
    assert is_valid_iban("SE45 5000 0000 0583 9825 7466") is True
    assert is_valid_iban("DE89370400440532013000") is True
    assert is_valid_iban("SE4550000000058398257467") is False
    assert is_valid_iban("991-2346") is False
    assert is_valid_iban(None) is False


class TestIsValidBic:
  def test_takes_8_or_11_characters_only(self) -> None:
    assert is_valid_bic("ESSESESS") is True
    assert is_valid_bic("DEUTDEFF500") is True
    assert is_valid_bic("ESSE") is False
    assert is_valid_bic("ESSESESSX") is False


class TestCleanSupplierPaymentDetails:
  def test_keeps_each_valid_detail_on_its_own_and_drops_the_invalid_ones(self) -> None:
    details = {"bankgiro": "5050-1055", "plusgiro": "123-4", "iban": "SE45 5000 0000 0583 9825 7466", "bic": "essesess"}
    assert clean_supplier_payment_details(details) == {"bankgiro": "5050-1055", "iban": "SE4550000000058398257466", "bic": "ESSESESS"}
    assert clean_supplier_payment_details({"bankgiro": "12", "plusgiro": None}) == {}
    assert clean_supplier_payment_details(None) == {}


class TestStatedPayeeColumns:
  def test_keeps_what_the_document_states_even_when_the_supplier_card_differs_validated(self) -> None:
    # Unlike the backfill, the invoice's own giro is kept whatever the supplier card says: the payment compares the two.
    assert stated_payee_columns({"bankgiro": "5050-1055", "iban": "SE45 5000 0000 0583 9825 7466", "bic": "essesess"}) == {
      "payee_bankgiro": "5050-1055",
      "payee_plusgiro": None,
      "payee_iban": "SE4550000000058398257466",
      "payee_bic": "ESSESESS",
    }

  def test_stores_nothing_invalid_and_nothing_when_the_document_stated_no_payee(self) -> None:
    assert stated_payee_columns({"bankgiro": "12", "plusgiro": "123-4"}) == NOTHING_STATED
    assert stated_payee_columns(None) == NOTHING_STATED
