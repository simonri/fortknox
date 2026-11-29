"""Port of src/lib/invoices/editor/__tests__/voucher-preview.test.ts (9): the send confirm's proposed verifikat from
the editor form and the credit page's reversal (api.invoices.editor_voucher_preview), over bookkeeping's
propose_send_lines."""

from typing import Any

from api.invoices.editor_voucher_preview import propose_credit_note_send_lines, propose_draft_send_lines
from api.tests.fixtures.accounted_rows import make_invoice


def input_(**overrides: Any) -> dict[str, Any]:
  return {
    "invoiceNumber": "1043",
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
