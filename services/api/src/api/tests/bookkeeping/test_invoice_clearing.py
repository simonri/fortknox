"""Port of src/lib/bookkeeping/__tests__/invoice-clearing.test.ts (2 cases)."""

from api.bookkeeping.invoice_clearing import clears_an_invoice, is_clearing_account


class TestInvoiceClearing:
  def test_a_clearing_account_is_one_in_the_receivables_or_the_payables_group(self) -> None:
    accounts = ["1510", "1513", "2440", "2441", "1930", "1630", "2890", "2893", "2641", "5420", "3001", "244", "15100"]
    assert [account for account in accounts if is_clearing_account(account)] == ["1510", "1513", "2440", "2441"]

  def test_a_verifikat_clears_an_invoice_when_any_of_its_lines_is_on_one(self) -> None:
    assert clears_an_invoice(["2440", "1930"]) is True
    assert clears_an_invoice(["1930", "1510"]) is True
    assert clears_an_invoice(["2440", "6570", "1930"]) is True
    assert clears_an_invoice(["5420", "2641", "1930"]) is False
    assert clears_an_invoice([]) is False
