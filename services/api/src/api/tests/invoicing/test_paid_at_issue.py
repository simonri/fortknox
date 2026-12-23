"""Ports of src/lib/invoices/__tests__/paid-at-issue.test.ts (8) and payment-date.test.ts (3)."""

from api.common.dates import today_iso_stockholm
from api.invoices.paid_at_issue import is_paid_at_issue_account, paid_at_issue_block_reason
from api.invoices.payment_date import future_payment_date_refusal


class TestPaidAtIssueBlockReason:
  def test_refuses_an_invoice_dated_ahead_of_today(self) -> None:
    assert paid_at_issue_block_reason({"document_type": "invoice", "invoice_date": "2099-01-01"}) == "dated_ahead"

  def test_lets_an_invoice_dated_today_through(self) -> None:
    assert paid_at_issue_block_reason({"document_type": "invoice", "invoice_date": today_iso_stockholm()}) is None

  def test_has_nothing_to_say_on_a_document_with_no_date_yet(self) -> None:
    assert paid_at_issue_block_reason({"items": []}) is None

  def test_a_credit_note_reads_the_one_identity_a_link_or_a_total_below_zero(self) -> None:
    assert paid_at_issue_block_reason({"credited_invoice_id": "inv-0"}) == "credit_note"
    assert paid_at_issue_block_reason({"total": -500}) == "credit_note"


class TestIsPaidAtIssueAccount:
  def test_allows_the_cash_ledgers(self) -> None:
    assert all(is_paid_at_issue_account(a) for a in ("1910", "1930", "1940"))

  def test_allows_1686_the_claim_on_a_card_acquirer(self) -> None:
    assert is_paid_at_issue_account("1686")

  def test_allows_a_store_account_only_when_the_companys_stores_name_it(self) -> None:
    assert not is_paid_at_issue_account("1517")
    assert is_paid_at_issue_account("1517", ["1517", "1518"])
    assert not is_paid_at_issue_account("1518", ["1517"])

  def test_refuses_anything_else(self) -> None:
    assert not any(is_paid_at_issue_account(a) for a in ("1510", "3001", "", None))


class TestFuturePaymentDateRefusal:
  def test_takes_today_and_every_day_before_it(self) -> None:
    assert future_payment_date_refusal("2026-11-01", "2026-11-01") is None
    assert future_payment_date_refusal("2026-10-31", "2026-11-01") is None

  def test_refuses_a_day_ahead_of_today_naming_both(self) -> None:
    assert future_payment_date_refusal("2026-11-02", "2026-11-01") == {
      "code": "PAYMENT_DATE_IN_FUTURE",
      "details": {"field": "payment_date", "attempted": "2026-11-02", "today": "2026-11-01"},
    }

  def test_reads_today_in_sweden_when_it_is_not_told(self) -> None:
    refusal = future_payment_date_refusal("2099-01-01")
    assert refusal is not None and refusal["code"] == "PAYMENT_DATE_IN_FUTURE"
    assert future_payment_date_refusal("2020-01-01") is None
