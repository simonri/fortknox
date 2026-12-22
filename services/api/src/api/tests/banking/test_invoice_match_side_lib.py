"""Port of src/lib/transactions/__tests__/invoice-match-side.test.ts (3 cases): api.transactions.invoice_match_side."""

from api.transactions.invoice_match_side import invoice_match_side


def test_is_the_supplier_side_for_a_plain_244x_payment_out_of_a_bank_or_cash_account() -> None:
  assert invoice_match_side(-500, "2440", "1930", True) == "supplier"
  # 244x against something that is no bank or cash account is no supplier payment.
  assert invoice_match_side(-500, "2440", "2893", True) is None


def test_is_the_customer_side_for_a_plain_151x_receipt_on_a_19xx_account() -> None:
  assert invoice_match_side(500, "1930", "1510", True) == "customer"
  assert invoice_match_side(500, "1680", "1510", True) is None


def test_does_not_apply_to_other_accounts_the_wrong_direction_or_a_private_marking() -> None:
  assert invoice_match_side(-500, "5410", "1930", True) is None
  assert invoice_match_side(500, "2440", "1930", True) is None
  assert invoice_match_side(-500, "2440", "1930", False) is None
