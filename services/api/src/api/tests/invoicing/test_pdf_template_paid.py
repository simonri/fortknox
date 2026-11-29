"""Port of src/lib/invoices/__tests__/pdf-template-paid.test.ts: the Betald stamp (#1693) on the deterministic layout.

A paid faktura re-renders with a BETALD stamp (with its date) outside the flow and its payment area saying so: nothing
left to pay, and "Betald {datum}" with the paid amount where the QR code would be. A partly paid one asks for the
remainder and states what was paid. The totals block is the document as issued, the same rows paid or unpaid, so a
paid re-render paginates exactly like the original. Credit notes and proformas never carry a payment state.
"""

from typing import Any

from api.invoices.pdf_payment_area import PdfPaidState, resolve_pdf_paid_state
from api.tests.fixtures.accounted_rows import make_company_settings, make_customer, make_invoice
from api.tests.invoicing.pdf_doc import lay_out, page_count, pdf_props, placed_texts, render, squeeze, tree_text

ITEMS: list[dict[str, Any]] = [
  {
    "id": "item-1",
    "invoice_id": "invoice-1",
    "sort_order": 0,
    "line_type": "product",
    "description": "Konsulttimmar",
    "quantity": 10,
    "unit": "tim",
    "unit_price": 1000,
    "line_total": 10000,
    "vat_rate": 25,
    "vat_amount": 2500,
    "created_at": "2026-01-15T00:00:00Z",
  }
]


def render_text(invoice: dict[str, Any], language: str | None = None) -> str:
  return tree_text(pdf_props(invoice, make_customer(language=language or "sv"), ITEMS, make_company_settings()))


def paid_invoice(**overrides: Any) -> dict[str, Any]:
  return make_invoice(
    **{
      "id": "invoice-1",
      "status": "paid",
      "invoice_number": "2026-0042",
      "total": 12500,
      "paid_amount": 12500,
      "remaining_amount": 0,
      "paid_at": "2026-08-17T12:00:00+00:00",
      **overrides,
    }
  )


class TestPaidStateSv:
  def test_stamps_a_paid_invoice_betald_with_its_date_and_says_so_in_the_payment_area(self) -> None:
    text = render_text(paid_invoice())
    assert "BETALD 2026-08-17" in text
    # Payment area: nothing left, and the paid marker where the code would be.
    assert "Kvar att betala" in text
    assert "0,00" in text
    assert "Betald" in text
    assert "12 500,00 SEK" in text
    # Totals: the document as issued.
    assert "Att betala" in text

  def test_asks_for_the_remainder_and_states_what_was_paid_without_a_stamp_when_partly_paid(self) -> None:
    text = render_text(paid_invoice(status="partially_paid", paid_amount=5000, remaining_amount=7500))
    assert "BETALD" not in text
    assert "Kvar att betala" in text
    assert "7 500,00" in text
    assert "Betalt: 5 000,00 SEK" in text

  def test_renders_an_unpaid_invoice_with_no_stamp_and_no_paid_wording(self) -> None:
    text = render_text(paid_invoice(status="sent", paid_amount=None, remaining_amount=12500, paid_at=None))
    assert "BETALD" not in text
    assert "Betalt" not in text
    assert "Kvar att betala" not in text
    assert "Att betala" in text
    assert "12 500,00 SEK" in text

  def test_falls_back_to_the_amount_to_pay_when_paid_amount_was_never_recorded(self) -> None:
    text = render_text(paid_invoice(paid_amount=None, paid_at=None))
    assert "BETALD" in text
    assert "BETALD 2" not in text
    assert "12 500,00 SEK" in text
    assert "null" not in text

  def test_leaves_credit_notes_and_proformas_alone_even_when_their_status_is_paid(self) -> None:
    credit = render_text(paid_invoice(credited_invoice_id="orig-1"))
    assert "BETALD" not in credit
    assert "Betalt" not in credit
    assert "Att kreditera" in credit

    proforma = render_text(paid_invoice(document_type="proforma"))
    assert "BETALD" not in proforma
    assert "Betalt" not in proforma


class TestPaidStateEn:
  def test_stamps_paid_with_its_date_and_says_so_in_the_payment_area(self) -> None:
    text = render_text(paid_invoice(), "en")
    assert "PAID 2026-08-17" in text
    assert "Balance due" in text
    assert "0.00" in text
    assert "12,500.00 SEK" in text

  def test_asks_for_the_remainder_and_states_what_was_paid_when_partly_paid(self) -> None:
    text = render_text(paid_invoice(status="partially_paid", paid_amount=5000, remaining_amount=7500), "en")
    assert "PAID" not in text
    assert "Balance due" in text
    assert "7,500.00" in text
    assert "Paid: 5,000.00 SEK" in text

  def test_renders_an_unpaid_invoice_without_any_paid_wording(self) -> None:
    text = render_text(paid_invoice(status="overdue", paid_amount=None, paid_at=None), "en")
    assert "PAID" not in text
    assert "Paid" not in text
    assert "Total due" in text


ROWS = [{**ITEMS[0], "id": f"item-{i}", "sort_order": i, "description": f"Konsulttimmar vecka {i + 1}"} for i in range(30)]
UNPAID = paid_invoice(status="sent", paid_amount=None, remaining_amount=12500, paid_at=None, notes="Tack för förtroendet.")
PAID = paid_invoice(notes="Tack för förtroendet.")
PAGINATION_COMPANY = make_company_settings(invoice_late_fee_text="Dröjsmålsränta enligt räntelagen.", bankgiro="5050-1055", invoice_show_bankgiro=True)


def pagination_props(invoice: dict[str, Any]) -> Any:
  return pdf_props(invoice, make_customer(language="sv"), ROWS, PAGINATION_COMPANY)


class TestAPaidReRenderPaginatesLikeTheOriginal:
  def test_has_the_same_page_count(self) -> None:
    a = page_count(render(pagination_props(UNPAID)))
    b = page_count(render(pagination_props(PAID)))
    assert a > 1
    assert b == a

  def test_puts_every_row_the_note_and_the_totals_at_the_same_place_on_the_same_page(self) -> None:
    def flow(invoice: dict[str, Any]) -> list[tuple[int, float, str]]:
      wanted = ("Konsulttimmarvecka", "Tackför", "Delsumma", "Dröjsmålsränta")
      return [(p.page, round(p.top, 3), p.text) for p in placed_texts(lay_out(pagination_props(invoice))) if squeeze(p.text).startswith(wanted)]

    before = flow(UNPAID)
    assert len(before) == 30 + 3
    assert flow(PAID) == before


class TestResolvePdfPaidState:
  def test_keeps_the_customer_paid_amount_rather_than_recomputing_deductions(self) -> None:
    state = resolve_pdf_paid_state(make_invoice(status="paid", paid_amount=7000, remaining_amount=0, deduction_total=3000), "invoice", False, 7000)
    assert state == PdfPaidState(kind="paid", paid_amount=7000, remaining_amount=0, paid_date=None)

  def test_derives_the_remainder_for_a_partly_paid_row_that_lacks_remaining_amount(self) -> None:
    invoice = {**make_invoice(status="partially_paid", paid_amount=4000.5), "remaining_amount": None}
    state = resolve_pdf_paid_state(invoice, "invoice", False, 12500)
    assert state is not None
    assert (state.kind, state.paid_amount, state.remaining_amount) == ("partially_paid", 4000.5, 8499.5)

  def test_returns_none_for_other_statuses_credit_notes_and_non_invoice_documents(self) -> None:
    assert resolve_pdf_paid_state(make_invoice(status="sent"), "invoice", False, 1) is None
    assert resolve_pdf_paid_state(make_invoice(status="paid"), "invoice", True, 1) is None
    assert resolve_pdf_paid_state(make_invoice(status="paid"), "delivery_note", False, 1) is None
