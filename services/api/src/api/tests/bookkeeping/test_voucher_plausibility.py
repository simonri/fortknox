"""Port of src/lib/bookkeeping/__tests__/voucher-plausibility.test.ts (20 cases).

The flagged shapes are the hand-checked hits of Accounted's 2026-10-26 forensic sweep (amounts as booked); the clean
ones are the lawful look-alikes that judge found or the VAT reference names.
"""

from decimal import Decimal
from typing import Any

from api.bookkeeping.voucher_plausibility import books_purchase, check_voucher_plausibility, invoice_settled, moves_only_between_own_accounts, registers_invoice


def D(account_number: str, amount: float) -> dict[str, Any]:
  return {"account_number": account_number, "debit_amount": amount, "credit_amount": 0}


def C(account_number: str, amount: float) -> dict[str, Any]:
  return {"account_number": account_number, "debit_amount": 0, "credit_amount": amount}


def codes(*lines: dict[str, Any]) -> list[str]:
  return [w["code"] for w in check_voucher_plausibility(lines)]


class TestCheckVoucherPlausibility:
  def test_flags_input_vat_above_25_percent_of_the_cost_a_receipt_discount_total_typed_as_vat(self) -> None:
    [warning] = check_voucher_plausibility([D("5460", 195.7), D("2641", 135.3), C("1930", 331)])
    assert warning["code"] == "INPUT_VAT_ABOVE_RATE"
    assert warning["details"] == {"input_vat": Decimal("135.3"), "cost_base": Decimal("195.7"), "share_percent": Decimal("69.1")}
    assert "135,30 kr" in warning["message_sv"].replace("\u00a0", " ")

  def test_flags_vat_kept_on_items_left_out_of_the_cost(self) -> None:
    assert codes(D("5410", 11712.4), D("2641", 3112.6), C("2890", 14825)) == ["INPUT_VAT_ABOVE_RATE"]

  def test_warns_and_only_warns_on_an_insurer_paid_repair_invoice_whose_vat_exceeds_the_fee_paid(self) -> None:
    assert codes(D("5613", 23.33), D("5613", 16.67), D("3740", 0.25), D("2641", 180.75), C("2440", 221)) == ["INPUT_VAT_ABOVE_RATE"]

  def test_leaves_vat_below_the_rate_alone_a_vat_free_fee_line_representation_a_mixed_restaurant_receipt(self) -> None:
    assert codes(D("6231", 759.2), D("2641", 189.8), D("6062", 60), C("2893", 1009)) == []
    assert codes(D("6071", 600), D("2641", 36), C("1930", 636)) == []
    assert codes(D("5831", 500), D("2641", 90), C("1930", 590)) == []

  def test_stays_within_ore_rounding_of_an_exact_25_percent(self) -> None:
    assert codes(D("5410", 100.01), D("2641", 26), C("1930", 126.01)) == []

  def test_flags_output_vat_computed_on_the_gross_amount(self) -> None:
    assert codes(D("1930", 252.51), C("3000", 190.5), D("6570", 1.49), C("2610", 63.5)) == ["OUTPUT_VAT_ABOVE_RATE"]

  def test_flags_a_purchase_whose_vat_is_debited_to_an_output_vat_account_with_oresutjamning_on_the_voucher(self) -> None:
    [warning] = check_voucher_plausibility([D("4010", 10158.48), D("2631", 609.51), C("1930", 10768), D("3740", 0.01)])
    assert warning["code"] == "INPUT_VAT_ON_OUTPUT_ACCOUNT"
    assert warning["details"]["accounts"] == ["2631"]

  def test_leaves_a_bad_debt_write_off_and_a_sales_credit_note_alone(self) -> None:
    assert codes(D("6352", 800), D("2611", 200), C("1510", 1000)) == []
    assert codes(D("3001", 800), D("2611", 200), C("1510", 1000)) == []

  def test_flags_reverse_charge_booked_as_a_lone_debit_on_2614(self) -> None:
    [warning] = check_voucher_plausibility([C("1930", 195.3), D("6540", 156.24), D("2614", 39.06)])
    assert warning["code"] == "REVERSE_CHARGE_ONE_SIDED"
    assert warning["details"]["variant"] == "output_debited"

  def test_flags_reverse_charge_output_with_no_input_and_input_with_no_output(self) -> None:
    [output] = check_voucher_plausibility([D("4535", 1250), C("2614", 250), C("2440", 1000)])
    assert output["details"]["variant"] == "output_without_input"
    [input_] = check_voucher_plausibility([D("6990", 72.12), D("2645", 4.34), C("1930", 76.46)])
    assert input_["details"]["variant"] == "input_without_output"

  def test_leaves_a_paired_reverse_charge_an_import_and_a_reverse_charge_credit_note_alone(self) -> None:
    assert codes(D("4535", 1000), D("2645", 250), C("2614", 250), C("2440", 1000)) == []
    assert codes(D("4545", 1000), C("4598", 1000), C("2615", 250), D("2641", 250), C("2440", 250)) == []
    assert codes(D("2440", 1000), C("4535", 1000), D("2614", 250), C("2645", 250)) == []

  def test_flags_a_purchase_debited_to_a_revenue_account_with_input_vat_or_a_supplier_liability(self) -> None:
    [kiosk] = check_voucher_plausibility([D("2641", 9.27), D("3020", 154.4), C("1931", 163.67)])
    assert kiosk["code"] == "REVENUE_DEBITED_IN_PURCHASE"
    assert kiosk["details"]["accounts"] == ["3020"]
    assert codes(D("3308", 2200), C("1930", 2200), D("2645", 550), C("2614", 550)) == ["REVENUE_DEBITED_IN_PURCHASE"]
    assert codes(D("3001", 11), D("2641", 2.75), C("2440", 13.75)) == ["REVENUE_DEBITED_IN_PURCHASE"]

  def test_leaves_refunds_reclasses_and_revenue_deferrals_alone(self) -> None:
    assert codes(D("3001", 800), D("2611", 200), C("1930", 1000)) == []
    assert codes(D("3001", 5000), C("3041", 5000)) == []
    assert codes(D("3001", 5000), C("2970", 5000)) == []

  def test_passes_an_ordinary_purchase_and_an_ordinary_sale(self) -> None:
    assert codes(D("5410", 800), D("2641", 200), C("1930", 1000)) == []
    assert codes(D("1510", 1250), C("3001", 1000), C("2611", 250)) == []


class TestBooksPurchase:
  def test_finds_the_purchase_in_a_cost_an_asset_a_supplier_payment_a_refund_or_a_lone_input_vat_debit(self) -> None:
    assert books_purchase([D("5890", 12000), C("1930", 12000)])
    assert books_purchase([D("1220", 30000), C("1930", 30000)])
    assert books_purchase([D("2440", 1249), C("1930", 1249)])
    assert books_purchase([D("1930", 1120), C("5890", 1000), C("2641", 120)])
    assert books_purchase([D("2641", 2400), C("1935", 2400)])

  def test_finds_none_in_a_share_issue_a_transfer_a_sale_or_a_vat_settlement(self) -> None:
    assert not books_purchase([D("1931", 100000), C("2082", 100000)])
    assert not books_purchase([D("1940", 80000), C("1930", 80000)])
    assert not books_purchase([D("1686", 5000), C("2611", 1000), C("3001", 4000)])
    assert not books_purchase([D("2611", 2500), C("2641", 900), C("2650", 1600)])

  def test_finds_none_in_a_currency_conversion_a_cashback_or_a_transfer_with_its_fee_and_exchange_difference(self) -> None:
    """crm#1783: shapes a payment-account company books, read as purchases by their fee or exchange line."""
    # Conversion between two currency accounts: fee and exchange gain.
    assert not books_purchase([D("1941", 1000), C("1942", 990), C("1942", 5), C("3960", 10), D("6570", 5)])
    # Transfer to the company's bank: fee and exchange loss.
    assert not books_purchase([D("1930", 9800), C("1943", 9950), D("6570", 50), D("7960", 100)])
    # Cashback credited by the payment account.
    assert not books_purchase([D("1942", 300), D("1943", 400), C("8311", 700)])
    # A bank charge or an exchange difference on its own, on liabilities too.
    assert not books_purchase([D("6570", 99), C("1930", 99)])
    assert not books_purchase([D("8436", 12), C("1930", 12)])

  def test_still_finds_the_purchase_when_a_fee_or_an_exchange_difference_rides_along_with_it(self) -> None:
    assert books_purchase([D("5420", 900), D("6570", 15), C("1930", 915)])
    assert books_purchase([D("2440", 5000), D("7960", 40), C("1930", 5040)])
    assert books_purchase([D("6540", 400), D("2645", 100), C("2614", 100), C("1943", 400)])


class TestMovesOnlyBetweenOwnAccounts:
  """A transfer between the company's own accounts: the bank statement is its underlag on both ends, so Kvittojakten and
  the VAT close check do not ask for one."""

  def test_finds_a_move_from_one_19xx_account_to_another_with_the_fee_or_exchange_difference_the_move_leaves(self) -> None:
    assert moves_only_between_own_accounts([D("1940", 80000), C("1930", 80000)])
    assert moves_only_between_own_accounts([D("1910", 3000), C("1930", 3000)])
    assert moves_only_between_own_accounts([D("1941", 1000), C("1942", 990), C("1942", 5), C("3960", 10), D("6570", 5)])
    assert moves_only_between_own_accounts([D("1930", 9800), C("1943", 9950), D("6570", 50), D("7960", 100)])

  def test_finds_none_where_money_leaves_or_enters_the_company_or_only_one_account_moves(self) -> None:
    # A share issue, a Stripe payout from the Stripe balance (1686), a card bill, the skattekonto.
    assert not moves_only_between_own_accounts([D("1931", 100000), C("2082", 100000)])
    assert not moves_only_between_own_accounts([D("1930", 5000), C("1686", 5000)])
    assert not moves_only_between_own_accounts([D("2890", 7000), C("1930", 7000)])
    assert not moves_only_between_own_accounts([D("1630", 30000), C("1930", 30000)])
    # A sale, a purchase, a cashback on two accounts, interest, a bank charge on its own.
    assert not moves_only_between_own_accounts([D("1930", 5000), C("2611", 1000), C("3001", 4000)])
    assert not moves_only_between_own_accounts([D("5420", 900), D("6570", 15), C("1930", 915)])
    assert not moves_only_between_own_accounts([D("1942", 300), D("1943", 400), C("8311", 700)])
    assert not moves_only_between_own_accounts([D("1930", 50), C("8310", 50)])
    assert not moves_only_between_own_accounts([D("6570", 99), C("1930", 99)])


class TestWhoseInvoice:
  """Fortknox: the TS tests invoiceSettled and registersInvoice through receipt-hunt (expenses' port)."""

  def test_a_payment_settles_and_a_booking_registers_the_invoice_of_its_side(self) -> None:
    supplier_payment, customer_payment = [D("2440", 1249), C("1930", 1249)], [D("1930", 1250), C("1510", 1250)]
    assert [invoice_settled(lines) for lines in (supplier_payment, customer_payment, [D("5410", 1), C("1930", 1)])] == ["supplier", "customer", None]
    supplier_invoice, customer_invoice = [D("5410", 1249), C("2440", 1249)], [D("1510", 1250), C("3001", 1250)]
    assert registers_invoice(supplier_invoice, "supplier") and not registers_invoice(supplier_invoice, "customer")
    assert registers_invoice(customer_invoice, "customer") and not registers_invoice(customer_invoice, "supplier")
    assert not registers_invoice(supplier_payment, "supplier") and not registers_invoice(customer_payment, "customer")
