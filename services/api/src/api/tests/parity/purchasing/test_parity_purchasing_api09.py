"""Parity of purchasing.api.09 with Accounted (recorded by docs/port/tools/parity/record_purchasing_api09.py): what the
duplicate warnings say (lib/supplier-invoices/duplicate-sentences.ts, which has no test of its own in Accounted), its texts
against the web's messages, and the rows a limited deduction books (lib/supplier-invoices/limited-deduction.ts)."""

import json
from pathlib import Path
from typing import Any, Literal

import pytest
from api.supplier_invoices.duplicate_sentences import _TEXTS, reused_reference_text
from api.supplier_invoices.limited_deduction import book_limited_deduction, deduct_staged_lines

MESSAGES = Path(__file__).resolve().parents[7] / "apps" / "web" / "src" / "messages"


def test_the_reused_reference_text_matches_ts(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(reused_reference_text, parity_fixture("purchasing/reused_reference_text.expected.json.gz"))


@pytest.mark.parametrize("locale", ["sv", "en"])
def test_the_texts_are_the_webs_messages(locale: Literal["sv", "en"]) -> None:
  messages = json.loads((MESSAGES / f"{locale}.json").read_text(encoding="utf-8"))["supplier_invoice_editor"]
  texts = _TEXTS[locale]
  invoice = f"{{kind, select, arrival {{{texts.invoice_by_arrival}}} other {{{texts.invoice}}}}}"
  voucher = f"{{voucher, select, none {{}} other {{{texts.voucher}}}}}"
  assert texts.reuse.replace("{invoice}", invoice).replace("{voucher}", voucher) == messages["reference_reuse_line"]
  assert texts.twin.replace("{invoice}", invoice).replace("{voucher}", voucher) == messages["reference_twin_line"]
  assert f"{{date, select, none {{{texts.paid}}} other {{{texts.paid_on}}}}}" == messages["duplicate_payment_paid"]
  assert texts.in_payment == messages["duplicate_payment_in_payment"]
  assert texts.partly_paid == messages["duplicate_payment_partly_paid"]
  assert texts.unpaid == messages["duplicate_payment_unpaid"]


def test_the_rows_a_limited_deduction_books_match_ts(parity_fixture: Any, assert_parity: Any) -> None:
  def book(items: Any, applies: bool) -> dict[str, Any]:
    booked = book_limited_deduction(items, applies)
    return {"items": booked.items, "nonDeductibleVat": booked.non_deductible_vat}

  assert_parity(book, parity_fixture("purchasing/book_limited_deduction.expected.json.gz"))


def test_the_staged_lines_a_limited_deduction_books_match_ts(parity_fixture: Any, assert_parity: Any) -> None:
  def deduct(lines: Any, shares: Any) -> dict[str, Any]:
    staged = deduct_staged_lines(lines, shares)
    return {"lines": staged.lines, "deducted": staged.deducted, "invalidLines": staged.invalid_lines}

  assert_parity(deduct, parity_fixture("purchasing/deduct_staged_lines.expected.json.gz"))
