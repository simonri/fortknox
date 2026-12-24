"""invoicing.api.01's invoice PDF against Node (fixtures from docs/port/tools/parity/record_invoicing_pdf.py).

The PDF text parity of PLAN 4.6: each seeded document is rendered by Accounted's renderInvoicePdfBuffer (react-pdf)
and by the port (WeasyPrint), the text of both PDFs is extracted with pypdfium2, and the words must be the same, with
the same resolved QR code and, where react-pdf and WeasyPrint break the pages alike, the same page count. Line breaks
and the order the extractor reads blocks in are layout, not text, so a document is compared as its multiset of words;
where the two engines put a page break in different places (DECISIONS.md, invoicing.api.01) the words of the page
furniture (running header, footer, page numbers, repeated table header) differ in count, and the document's own words
are compared as a set instead.

The pure parts get exact fixtures: the bank-app QR symbol (node-qrcode's matrix, module for module), the QR resolver,
the filenames, text-fit's estimates and wrap parts, and the amount format.
"""

import base64
import re
from collections import Counter
from typing import Any

import pypdfium2
import pytest
from api.common.js_json import js_number
from api.invoices.bank_payment_qr import bank_payment_qr_symbol
from api.invoices.payment_accounts import InvoicePaymentAccountMissingError
from api.invoices.payment_qr import resolve_invoice_payment_qr
from api.invoices.pdf_filename import invoice_pdf_filename, payment_confirmation_pdf_filename
from api.invoices.pdf_parts import (
  DESCRIPTION_COLUMN_PT,
  FULL_WIDTH_BOX_PT,
  PDF_LABELS,
  estimate_lines,
  format_pdf_amount,
  split_paragraphs,
  wrap_description_words,
  wrap_full_width_words,
)
from api.invoices.render_invoice_pdf import render_invoice_pdf_buffer
from api.tests.invoicing.conftest import install as install_owner_fakes

_WS = re.compile(r"[\s \x02￾]+")
# The draft watermark is drawn across the page; the extractor may glue it to the text it crosses.
_WATERMARK = re.compile(r"(UTKAST|DRAFT)")


def _page_texts(pdf: bytes) -> list[str]:
  doc = pypdfium2.PdfDocument(pdf)
  try:
    return [doc[i].get_textpage().get_text_range() for i in range(len(doc))]
  finally:
    doc.close()


def _words(pages: list[str]) -> Counter[str]:
  return Counter(w for page in pages for w in _WS.split(_WATERMARK.sub(r" \1 ", page)) if w)


# The running header (pages 2+) names the document in running text: "Faktura 1042", "Credit note 1042".
_DOCUMENT_NAMES = {
  w
  for label in ("nameInvoice", "nameCreditNote", "nameProforma", "nameQuote", "nameDeliveryNote")
  for lang in ("sv", "en")
  for w in PDF_LABELS[lang][label].split()
}


def _furniture(pages: int) -> set[str]:
  """Words only the page furniture adds: page numbers, the page-of words and the running header's document name."""
  return {str(n) for n in range(1, pages + 1)} | {"Sida", "av", "Page", "of"} | _DOCUMENT_NAMES


def _same_but_for_line_breaks(ts_only: list[str], py_only: list[str]) -> bool:
  """Whether the words only one side has are the same words broken at other places: react-pdf hyphenates the texts the
  TSX gives no `hyphenationCallback` (a quantity's unit, the payment link), WeasyPrint does not."""
  return Counter("".join(ts_only)) == Counter("".join(py_only))


def _qr(resolved: Any) -> dict[str, Any]:
  if resolved.kind is None:
    return {"kind": None, "mode": resolved.mode, "reason": resolved.reason}
  return {"kind": resolved.kind, "mode": resolved.mode, "caption": resolved.caption, "payload": resolved.payload, "amount": resolved.amount}


@pytest.mark.asyncio
async def test_invoice_pdf_text(parity_fixture, monkeypatch: pytest.MonkeyPatch) -> None:
  install_owner_fakes(monkeypatch)
  fixture = parity_fixture("invoicing/invoice_pdf.expected.json.gz")
  failures: list[str] = []
  same_pages = 0
  for idx, case in enumerate(fixture.cases):
    args = case.args[0]
    expected = case.result
    try:
      rendered = await render_invoice_pdf_buffer(
        invoice=args["invoice"],
        customer=args["customer"],
        items=args["items"],
        company=args["company"],
        original_invoice_number=args.get("originalInvoiceNumber"),
        is_preview=args.get("isPreview"),
        language=args.get("language"),
      )
    except InvoicePaymentAccountMissingError as err:
      if expected.get("error") != f"InvoicePaymentAccountMissingError: {err}":
        failures.append(f"case {idx}: raised {err!r}, expected {expected}")
      continue
    if "error" in expected:
      failures.append(f"case {idx}: rendered, expected {expected['error']}")
      continue
    qr = rendered.payment_qr.kind or f"none:{rendered.payment_qr.reason}"
    if qr != expected["qr"]:
      failures.append(f"case {idx}: QR {qr}, expected {expected['qr']}")
    ts_words = _words(_page_texts(base64.b64decode(expected["pdf"])))
    py_words = _words(_page_texts(rendered.buffer))
    if rendered.page_count == expected["pageCount"]:
      same_pages += 1
      if not _same_but_for_line_breaks(list((ts_words - py_words).elements()), list((py_words - ts_words).elements())):
        failures.append(
          f"case {idx}: words differ: TS only {sorted((ts_words - py_words).elements())[:20]}, port only {sorted((py_words - ts_words).elements())[:20]}"
        )
    else:
      furniture = _furniture(max(rendered.page_count, expected["pageCount"]))
      ts_own, py_own = set(ts_words) - furniture, set(py_words) - furniture
      if not _same_but_for_line_breaks(list(ts_own - py_own), list(py_own - ts_own)):
        failures.append(f"case {idx}: word sets differ: TS only {sorted(set(ts_words) - set(py_words))}, port only {sorted(set(py_words) - set(ts_words))}")
  assert not failures, "\n".join(failures)
  # The page breaks fall where react-pdf put them on all but a few borderline documents.
  assert same_pages >= len(fixture.cases) - 4


def test_bank_payment_qr_symbol(parity_fixture, assert_parity) -> None:
  def symbol(payload: str) -> Any:
    result = bank_payment_qr_symbol(payload)
    return None if result is None else {"size": result.size, "path": result.path}

  assert_parity(symbol, parity_fixture("invoicing/bank_payment_qr_symbol.expected.json.gz"))


def test_resolve_invoice_payment_qr(parity_fixture, assert_parity, monkeypatch: pytest.MonkeyPatch) -> None:
  install_owner_fakes(monkeypatch)

  def resolve(case: dict[str, Any]) -> dict[str, Any]:
    return _qr(resolve_invoice_payment_qr(invoice=case["invoice"], company=case["company"], customer=case["customer"], lang=case["lang"]))

  assert_parity(resolve, parity_fixture("invoicing/resolve_invoice_payment_qr.expected.json.gz"))


def test_invoice_pdf_filename(parity_fixture, assert_parity) -> None:
  def filename(case: dict[str, Any]) -> str:
    kwargs = {
      "company_name": case.get("companyName"),
      "customer_name": case.get("customerName"),
      "invoice_number": case.get("invoiceNumber"),
      "invoice_id": case.get("invoiceId"),
      "invoice_date": case.get("invoiceDate"),
      "is_credit_note": case.get("isCreditNote", False),
    }
    if case.get("documentType") is not None:
      kwargs["document_type"] = case["documentType"]
    return invoice_pdf_filename(**kwargs)

  assert_parity(filename, parity_fixture("invoicing/invoice_pdf_filename.expected.json.gz"))
  assert_parity(payment_confirmation_pdf_filename, parity_fixture("invoicing/payment_confirmation_pdf_filename.expected.json.gz"))


def test_text_fit(parity_fixture, assert_parity) -> None:
  def text_fit(text: str) -> dict[str, Any]:
    words = [w for w in re.split(r"[\s ﻿  -     　]+", text) if w]
    return {
      "linesDescription": estimate_lines(text, DESCRIPTION_COLUMN_PT),
      "linesFull": estimate_lines(text, FULL_WIDTH_BOX_PT),
      "paragraphs": split_paragraphs(text),
      "wrapDescription": [wrap_description_words(w) for w in words],
      "wrapFull": [wrap_full_width_words(w) for w in words],
    }

  assert_parity(text_fit, parity_fixture("invoicing/pdf_text_fit.expected.json.gz"))


def test_format_pdf_amount(parity_fixture, assert_parity) -> None:
  assert_parity(format_pdf_amount, parity_fixture("invoicing/format_pdf_amount.expected.json.gz"))


def test_furniture_words_are_numbers_and_page_words() -> None:
  assert {"1", "2", "Sida", "av", "Page", "of", "Faktura", "Invoice"} <= _furniture(2)
  assert js_number(2.0) == "2"
