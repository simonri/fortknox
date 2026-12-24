"""Port of src/lib/invoices/__tests__/pdf-payment-area.test.ts: what the invoice PDF's payment area says, per document
type and status (api.invoices.pdf_payment_area). The area has one fixed height; only its words change, so these are
the rules a re-render must follow."""

import re
from typing import Any

from api.invoices.bank_payment_qr import BankPaymentQrSymbol
from api.invoices.payment_qr import InvoicePdfPaymentQr
from api.invoices.pdf_payment_area import PdfPaidState, PdfPaymentAreaRow, PdfPaymentAreaSlot, build_pdf_payment_area, document_has_payment_area
from api.payment_files import service as luhn
from api.tests.fixtures.accounted_rows import make_company_settings, make_customer, make_invoice
from api.tests.invoicing.pdf_doc import pdf_props, tree_text

qr = InvoicePdfPaymentQr(kind="bank_app", caption="Skanna med din bankapp", vector=BankPaymentQrSymbol(size=29, path="M4 4h1v1h-1z"))


def area_input(invoice: dict[str, Any] | None = None, **overrides: Any) -> dict[str, Any]:
  base: dict[str, Any] = {
    "invoice": {
      "status": "sent",
      "invoice_number": "1042",
      "currency": "SEK",
      "due_date": "2026-11-01",
      "our_reference": "Anna Säljare",
      "payment_link_url": None,
      **(invoice or {}),
    },
    "company": {
      "bankgiro": "5050-1055",
      "invoice_show_bankgiro": True,
      "invoice_show_ocr": True,
      "email": "info@example.test",
      "phone": "08-000 00 00",
    },
    "lang": "sv",
    "doc_type": "invoice",
    "is_credit_note": False,
    "amount_to_pay": 12500,
    "paid_state": None,
    "payment_qr": qr,
  }
  return {**base, **overrides}


def build(invoice: dict[str, Any] | None = None, **overrides: Any) -> Any:
  return build_pdf_payment_area(**area_input(invoice, **overrides))


class TestBuildPdfPaymentArea:
  def test_unpaid_faktura_att_betala_the_due_date_the_payment_rows_ending_in_the_reference_the_code(self) -> None:
    area = build()
    assert (area.kicker, area.amount_label, area.amount, area.currency, area.amount_note) == ("Betalning", "Att betala", 12500, "SEK", None)
    assert area.detail == ("Förfallodatum", "2026-11-01")
    assert area.status is None
    assert area.slot == PdfPaymentAreaSlot(kind="qr", qr=qr)
    assert [(r.key, r.label) for r in area.rows] == [("bankgiro", "Bankgiro"), ("ocr", "OCR/Referens")]
    assert (area.rows[1].value, area.rows[1].emphasis) == (luhn.generate_ocr_reference("1042"), True)

  def test_partly_paid_the_remainder_what_was_paid_the_same_rows_and_the_code(self) -> None:
    area = build(paid_state=PdfPaidState(kind="partially_paid", paid_amount=5000, remaining_amount=7500, paid_date=None))
    assert (area.amount_label, area.amount, area.amount_note) == ("Kvar att betala", 7500, "Betalt: 5 000,00 SEK")
    assert area.slot is not None and area.slot.kind == "qr"
    assert len(area.rows) == 2

  def test_paid_nothing_left_the_same_rows_and_the_paid_marker_instead_of_a_code(self) -> None:
    area = build(paid_state=PdfPaidState(kind="paid", paid_amount=12500, remaining_amount=0, paid_date="2026-10-20"))
    assert (area.amount_label, area.amount) == ("Kvar att betala", 0)
    assert area.slot == PdfPaymentAreaSlot(kind="paid", title="Betald", date="2026-10-20", amount="12 500,00 SEK")
    assert len(area.rows) == 2

  def test_cancelled_says_it_must_not_be_paid_with_no_rows_and_no_code(self) -> None:
    area = build({"status": "cancelled"})
    assert (area.amount_label, area.amount, area.rows, area.slot, area.detail) == ("Att betala", 0, [], None, None)
    assert area.status is not None
    assert area.status[0] == "Makulerad, ska inte betalas."
    assert "Faktura 1042 har makulerats" in (area.status[1] or "")

  def test_credited_says_it_must_not_be_paid_with_no_rows_and_no_code(self) -> None:
    area = build({"status": "credited"})
    assert (area.amount, area.rows, area.slot) == (0, [], None)
    assert area.status is not None and area.status[0] == "Krediterad, ska inte betalas."

  def test_kreditfaktura_att_kreditera_and_the_invoice_it_credits_no_rows_no_code(self) -> None:
    area = build(is_credit_note=True, amount_to_pay=-12500, original_invoice_number="1041")
    assert (area.kicker, area.amount_label, area.amount, area.currency, area.amount_note) == ("Kredit", "Att kreditera", -12500, "SEK", None)
    assert (area.detail, area.rows, area.status, area.slot) == (("Avser faktura", "1041"), [], None, None)

  def test_offert_summa_giltig_till_and_who_to_ask_no_payment_rows_no_code(self) -> None:
    area = build({"valid_until": "2026-12-01"}, doc_type="quote")
    assert (area.kicker, area.amount_label, area.detail, area.slot) == ("Offert", "Summa", ("Giltig till", "2026-12-01"), None)
    assert [(r.label, r.value) for r in area.rows] == [("Kontakt", "Anna Säljare"), ("E-post", "info@example.test"), ("Telefon", "08-000 00 00")]

  def test_proforma_and_foljesedel_no_payment_area_at_all(self) -> None:
    assert build(doc_type="proforma") is None
    assert build(doc_type="delivery_note") is None
    assert document_has_payment_area("proforma", False) is False
    assert document_has_payment_area("delivery_note", False) is False
    assert document_has_payment_area("invoice", True) is True
    assert document_has_payment_area("quote", False) is True

  def test_keeps_the_bank_account_number_on_one_line_only_the_bank_name_may_wrap(self) -> None:
    base = area_input()
    company = {**base["company"], "bank_name": "Svenska Handelsbanken AB (publ)", "clearing_number": "6123", "account_number": "456 789 012"}
    area = build_pdf_payment_area(**{**base, "company": company})
    assert area is not None
    bank = next(r for r in area.rows if r.key == "bank_account")
    assert bank.value == "Svenska Handelsbanken AB (publ), 6123-456 789 012"
    # No plain (breakable) space between two digits of the number.
    assert not re.search(r"[\d-] \d", bank.value)

  def test_prints_the_payment_link_short_and_links_to_the_full_url(self) -> None:
    url = "https://pay.example.test/checkout/session/abcdefghijklmnopqrstuvwxyz0123"
    area = build({"payment_link_url": url})
    link = next(r for r in area.rows if r.key == "payment_link")
    assert link.href == url
    assert link.value.startswith("pay.example.test/")
    assert len(link.value) <= 40

  def test_speaks_english_on_an_english_invoice(self) -> None:
    area = build(lang="en", paid_state=PdfPaidState(kind="partially_paid", paid_amount=5000, remaining_amount=7500, paid_date=None))
    assert (area.kicker, area.amount_label, area.amount_note) == ("Payment", "Balance due", "Paid: 5,000.00 SEK")
    assert area.detail is not None and area.detail[0] == "Due date"


class TestBuildPdfPaymentAreaAutogiro:
  AUTOGIRO: dict[str, Any] = {"autogiro_payer_number": "556677"}

  def test_unpaid_att_betala_and_the_due_date_the_autogiro_heading_and_sentence_over_the_payer_number_no_code(self) -> None:
    area = build(self.AUTOGIRO)
    assert (area.kicker, area.amount_label, area.amount, area.detail) == ("Betalning", "Att betala", 12500, ("Förfallodatum", "2026-11-01"))
    assert area.status == ("Autogiro", "Beloppet dras från ditt konto via Autogiro på förfallodagen.")
    # A QR code was passed in; it must still not print.
    assert area.slot is None
    assert area.rows == [PdfPaymentAreaRow(key="autogiro", label="Betalarnummer", value="556677", emphasis=True)]

  def test_partly_paid_the_remainder_and_what_was_paid_the_same_block_no_code(self) -> None:
    area = build(self.AUTOGIRO, paid_state=PdfPaidState(kind="partially_paid", paid_amount=5000, remaining_amount=7500, paid_date=None))
    assert (area.amount_label, area.amount, area.amount_note) == ("Kvar att betala", 7500, "Betalt: 5\u00a0000,00 SEK")
    assert area.status[0] == "Autogiro"
    assert area.slot is None
    assert [r.key for r in area.rows] == ["autogiro"]

  def test_paid_the_heading_without_the_will_be_debited_sentence_the_payer_number_and_the_paid_marker(self) -> None:
    area = build(self.AUTOGIRO, paid_state=PdfPaidState(kind="paid", paid_amount=12500, remaining_amount=0, paid_date="2026-11-03"))
    assert (area.amount, area.status) == (0, ("Autogiro", None))
    assert (area.slot.kind, area.slot.title, area.slot.date) == ("paid", "Betald", "2026-11-03")
    assert [r.key for r in area.rows] == ["autogiro"]

  def test_cancelled_and_credited_say_they_must_not_be_paid_as_for_any_invoice(self) -> None:
    cancelled = build({**self.AUTOGIRO, "status": "cancelled"})
    assert (cancelled.rows, cancelled.slot, cancelled.status[0]) == ([], None, "Makulerad, ska inte betalas.")
    credited = build({**self.AUTOGIRO, "status": "credited"})
    assert (credited.rows, credited.status[0]) == ([], "Krediterad, ska inte betalas.")

  def test_speaks_english_on_an_english_invoice(self) -> None:
    area = build(self.AUTOGIRO, lang="en")
    assert area.status == ("Autogiro", "The amount is debited from your account by Autogiro on the due date.")
    assert area.rows == [PdfPaymentAreaRow(key="autogiro", label="Payer number", value="556677", emphasis=True)]

  def test_an_invoice_without_a_payer_number_keeps_its_rows_its_code_and_no_status(self) -> None:
    area = build({"autogiro_payer_number": None})
    assert (area.status, area.slot) == (None, PdfPaymentAreaSlot(kind="qr", qr=qr))
    assert [r.key for r in area.rows] == ["bankgiro", "ocr"]

  def test_the_template_prints_the_payer_number_under_the_autogiro_heading_and_sentence(self) -> None:
    # Port-only: renderPaymentArea's status-with-rows branch, which the TS covers in its layout tests.
    invoice = make_invoice(status="sent", invoice_number="1042", autogiro_payer_number="556677")
    text = tree_text(pdf_props(invoice, make_customer(), [], make_company_settings(bankgiro="5050-1055")))
    assert "Autogiro\nBeloppet dras från ditt konto via Autogiro på förfallodagen.\nBetalarnummer\n556677" in text
    assert "Bankgiro" not in text
