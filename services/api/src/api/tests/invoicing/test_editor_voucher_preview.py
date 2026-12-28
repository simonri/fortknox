"""Port of src/lib/invoices/editor/__tests__/voucher-preview.test.ts (20): the send confirm's proposed verifikat from
the editor form and the credit page's reversal (api.invoices.editor_voucher_preview), over bookkeeping's
propose_send_lines."""

from typing import Any

from api.invoices.editor_voucher_preview import draft_accrual_entry_dates, propose_credit_note_send_lines, propose_draft_cash_lines, propose_draft_send_lines
from api.tests.fixtures.accounted_rows import make_invoice


def input_(**overrides: Any) -> dict[str, Any]:
  return {
    "invoiceNumber": "1043",
    "invoiceDate": "2026-10-26",
    "currency": "SEK",
    "vatTreatment": "standard_25",
    "vatRegistered": True,
    "defaultVatRate": 25,
    "items": [
      {"line_type": "product", "quantity": 2, "unit_price": 1000, "vat_rate": 25},
      {"line_type": "text"},
      {"line_type": "product", "quantity": 1, "unit_price": 500, "discount_percent": 10, "vat_rate": 25},
    ],
    "entityType": "aktiebolag",
    **overrides,
  }


def amounts(lines: list[dict[str, Any]]) -> list[list[str]]:
  return [[line["account_number"], line["debit_amount"], line["credit_amount"]] for line in lines]


class TestProposeDraftSendLines:
  def test_proposes_the_accrual_voucher_from_the_form_rows_discount_net_text_rows_ignored(self) -> None:
    # 2000 + 450 net, 25 % VAT 612.50, receivable 3062.50
    assert amounts(propose_draft_send_lines(input_())) == [["1510", "3062.5", ""], ["3001", "", "2450"], ["2611", "", "612.5"]]

  def test_splits_revenue_and_vat_per_rate(self) -> None:
    lines = propose_draft_send_lines(
      input_(
        items=[
          {"line_type": "product", "quantity": 1, "unit_price": 1000, "vat_rate": 25},
          {"line_type": "product", "quantity": 1, "unit_price": 100, "vat_rate": 12},
        ]
      )
    )
    assert amounts(lines) == [["1510", "1362", ""], ["3001", "", "1000"], ["2611", "", "250"], ["3002", "", "100"], ["2621", "", "12"]]

  def test_falls_back_to_the_customer_default_rate_for_a_row_without_one(self) -> None:
    lines = propose_draft_send_lines(input_(items=[{"line_type": "product", "quantity": 1, "unit_price": 100, "vat_rate": None}]))
    assert amounts(lines) == [["1510", "125", ""], ["3001", "", "100"], ["2611", "", "25"]]

  def test_books_no_vat_for_a_seller_that_is_not_momsregistrerad(self) -> None:
    lines = propose_draft_send_lines(input_(vatRegistered=False))
    assert not any(line["account_number"].startswith("26") for line in lines)

  def test_splits_a_rot_row_into_1510_and_1513(self) -> None:
    lines = propose_draft_send_lines(
      input_(items=[{"line_type": "product", "quantity": 10, "unit_price": 800, "vat_rate": 25, "deduction_type": "rot", "work_type": "bygg"}])
    )
    accounts = [line["account_number"] for line in lines]
    assert "1513" in accounts
    assert accounts[0] == "1510"

  def test_shows_nothing_for_a_foreign_currency_the_sek_amounts_need_the_send_time_rate(self) -> None:
    assert propose_draft_send_lines(input_(currency="EUR")) == []

  def test_shows_nothing_without_a_priced_row(self) -> None:
    assert propose_draft_send_lines(input_(items=[{"line_type": "text"}])) == []
    assert propose_draft_send_lines(input_(items=[])) == []


def original() -> dict[str, Any]:
  return {
    **make_invoice(
      id="original-1",
      invoice_number="1043",
      status="sent",
      currency="SEK",
      subtotal=1000,
      vat_amount=250,
      total=1250,
      vat_treatment="standard_25",
    ),
    "items": [
      {
        "id": "item-1",
        "invoice_id": "original-1",
        "sort_order": 0,
        "line_type": "product",
        "description": "Konsulttid",
        "quantity": 1,
        "unit": "st",
        "unit_price": 1000,
        "line_total": 1000,
        "vat_rate": 25,
        "vat_amount": 250,
      }
    ],
  }


def accrual_line(start: str, end: str, account: str | None, **overrides: Any) -> dict[str, Any]:
  """A periodiserad 100 000 kr row at 25 %."""
  return {
    "line_type": "product",
    "quantity": 1,
    "unit_price": 100000,
    "vat_rate": 25,
    "accrual_period_start": start,
    "accrual_period_end": end,
    "accrual_balance_account": account,
    **overrides,
  }


class TestProposeDraftSendLinesBooksWhatTheSendBooks:
  """#114: the preview copied a hand-picked subset of the form row and credited 3001 where the booking credits the
  line's interim or own account. The sandbox invoice: 100 000 kr for September dated 2026-10-26, Balanskonto 1790."""

  SEPTEMBER = accrual_line("2026-09-01", "2026-09-30", "1790")

  def test_credits_1790_for_an_upplupen_intakt_as_the_posted_b_verifikat_does(self) -> None:
    assert amounts(propose_draft_send_lines(input_(items=[self.SEPTEMBER]))) == [["1510", "125000", ""], ["1790", "", "100000"], ["2611", "", "25000"]]

  def test_credits_2970_for_a_forutbetald_intakt_and_2970_when_no_account_was_picked(self) -> None:
    for account in ("2970", None):
      lines = propose_draft_send_lines(input_(items=[accrual_line("2026-11-01", "2026-12-31", account)]))
      assert amounts(lines)[1] == ["2970", "", "100000"]

  def test_credits_revenue_for_a_row_with_half_a_period_and_never_defers_a_rot_row(self) -> None:
    half = propose_draft_send_lines(input_(items=[{**self.SEPTEMBER, "accrual_period_end": ""}]))
    assert amounts(half)[1] == ["3001", "", "100000"]
    rot = propose_draft_send_lines(input_(items=[{**self.SEPTEMBER, "unit_price": 800, "deduction_type": "rot", "work_type": "bygg"}]))
    assert [line["account_number"] for line in rot] == ["1510", "1513", "3001", "2611"]

  def test_credits_the_lines_own_account(self) -> None:
    lines = propose_draft_send_lines(input_(items=[{"line_type": "product", "quantity": 1, "unit_price": 1000, "vat_rate": 25, "revenue_account": "3041"}]))
    assert amounts(lines) == [["1510", "1250", ""], ["3041", "", "1000"], ["2611", "", "250"]]

  def test_puts_the_lines_dimensions_over_the_invoices_on_its_revenue_line(self) -> None:
    lines = propose_draft_send_lines(
      input_(
        defaultDimensions={"6": "P1"},
        items=[
          {"line_type": "product", "quantity": 1, "unit_price": 1000, "vat_rate": 25, "dimensions": {"1": "KS1"}},
          {"line_type": "product", "quantity": 1, "unit_price": 500, "vat_rate": 25, "dimensions": None},
        ],
      )
    )
    assert [(line["credit_amount"], line["dimensions"]) for line in lines if line["account_number"] == "3001"] == [
      ("1000", {"1": "KS1", "6": "P1"}),
      ("500", {"6": "P1"}),
    ]


class TestDraftAccrualEntryDates:
  def test_an_upplupen_intakt_books_on_the_last_day_of_each_month(self) -> None:
    assert draft_accrual_entry_dates(input_(items=[accrual_line("2026-09-01", "2026-09-30", "1790")])) == ["2026-09-30"]
    assert draft_accrual_entry_dates(input_(items=[accrual_line("2026-07-01", "2026-09-30", "1790")])) == ["2026-07-31", "2026-08-31", "2026-09-30"]

  def test_a_forutbetald_intakt_dissolves_on_the_first_of_each_month_never_before_the_invoice_date(self) -> None:
    assert draft_accrual_entry_dates(input_(items=[accrual_line("2026-11-01", "2026-12-31", "2970")])) == ["2026-11-01", "2026-12-01"]
    # Months already begun book on the invoice date (catch-up), the rest on their first.
    assert draft_accrual_entry_dates(input_(items=[accrual_line("2026-09-01", "2026-11-30", "2970")])) == ["2026-10-26", "2026-10-26", "2026-11-01"]

  def test_merges_every_line_in_date_order_and_skips_the_rows_the_send_does_not_defer(self) -> None:
    items = [
      accrual_line("2026-11-01", "2026-11-30", "2970"),
      {"line_type": "product", "quantity": 1, "unit_price": 10, "vat_rate": 25},
      accrual_line("2026-09-01", "2026-09-30", "1790"),
      accrual_line("2026-11-01", "2026-12-31", "2970", deduction_type="rot", work_type="bygg"),
    ]
    assert draft_accrual_entry_dates(input_(items=items)) == ["2026-09-30", "2026-11-01"]
    # Reverse charge and export keep their statutory account: never deferred.
    reverse = input_(vatTreatment="reverse_charge_domestic", items=[accrual_line("2026-11-01", "2026-12-31", "2970", vat_rate=0)])
    assert draft_accrual_entry_dates(reverse) == []
    assert draft_accrual_entry_dates(input_()) == []


class TestProposeDraftCashLines:
  """The kontantfaktura's verifikat (crm#1281)."""

  def test_debits_the_chosen_payment_account_against_revenue_and_vat_no_1510(self) -> None:
    lines = propose_draft_cash_lines(input_(), "1940")
    assert [[line["account_number"], line["debit_amount"], line["credit_amount"]] for line in lines] == [
      ["1940", 3062.5, 0],
      ["3001", 0, 2450],
      ["2611", 0, 612.5],
    ]

  def test_keeps_the_skatteverket_share_of_a_rot_row_on_1513_the_customer_share_is_what_was_paid(self) -> None:
    item = {"line_type": "product", "quantity": 1, "unit_price": 1000, "vat_rate": 25, "deduction_type": "rot", "work_type": "bygg"}
    by_account = {line["account_number"]: line for line in propose_draft_cash_lines(input_(items=[item]), "1930")}
    assert "1510" not in by_account
    assert by_account["1513"]["debit_amount"] > 0
    assert by_account["1930"]["debit_amount"] + by_account["1513"]["debit_amount"] == 1250

  def test_shows_nothing_for_a_foreign_currency_or_without_a_priced_row(self) -> None:
    assert propose_draft_cash_lines(input_(currency="EUR"), "1930") == []
    assert propose_draft_cash_lines(input_(items=[{"line_type": "text"}]), "1930") == []


class TestProposeCreditNoteSendLines:
  def test_reverses_the_original_1510_credited_sales_and_vat_debited(self) -> None:
    lines = propose_credit_note_send_lines(original(), {"entityType": "aktiebolag", "today": "2026-10-05"})
    by_account = {line["account_number"]: line for line in lines}
    assert by_account["1510"]["credit_amount"] == "1250"
    assert by_account["1510"]["debit_amount"] == ""
    assert by_account["2611"]["debit_amount"] == "250"
    sales = next((line for line in lines if line["account_number"].startswith("30")), None)
    assert sales is not None and sales["debit_amount"] == "1000"

  def test_shows_nothing_for_an_original_without_a_number(self) -> None:
    unnumbered = {**original(), "invoice_number": None, "external_invoice_number": None}
    assert propose_credit_note_send_lines(unnumbered, {"entityType": "aktiebolag", "today": "2026-10-05"}) == []
