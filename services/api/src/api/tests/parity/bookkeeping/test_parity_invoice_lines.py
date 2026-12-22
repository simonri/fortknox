"""bookkeeping.api.06 and bookkeeping.delta.21 against Accounted, recorded by docs/port/tools/parity/record_bookkeeping_invoice_lines.py:

- api.bookkeeping.invoice_lines (buildInvoiceRegistrationLines, buildCreditNoteLines, buildInvoiceCashLines,
  buildInvoiceCashPartialLines with installmentOutputVat, buildDeductionRecognitionLines, buildDeductionCarryLines) over
  seeded invoices, a refusal recorded as the throw;
- api.bookkeeping.invoice_entries (buildInvoicePaymentLines);
- api.bookkeeping.invoice_payment_lines (buildInvoicePaymentClearingLines, buildInvoiceMatchClearingLines);
- api.bookkeeping.ledger_line_amount (ledgerLineAmountIn, ledgerLineSideAmountIn, documentCurrency);
- the owner values the chunk copied as stubs (RULINGS 1): api.invoices.service.DEDUCTION_TYPE_LABELS and
  api.reports.service.ACCOUNT_RUTA, entries in key order.

The builders call ledger's and invoicing's still-stubbed helpers; those run as their TS bodies (fake_while_stubbed via
tests/bookkeeping/invoice_fakes.py) until the owners land.
"""

from typing import Any

import pytest
from api.bookkeeping.invoice_entries import build_invoice_payment_lines
from api.bookkeeping.invoice_lines import (
  build_credit_note_lines,
  build_deduction_carry_lines,
  build_deduction_recognition_lines,
  build_invoice_cash_lines,
  build_invoice_cash_partial_lines,
  build_invoice_registration_lines,
  installment_output_vat,
)
from api.bookkeeping.invoice_payment_lines import build_invoice_match_clearing_lines, build_invoice_payment_clearing_lines
from api.bookkeeping.ledger_line_amount import document_currency, ledger_line_amount_in, ledger_line_side_amount_in
from api.invoices.service import DEDUCTION_TYPE_LABELS
from api.reports.service import ACCOUNT_RUTA
from api.tests.bookkeeping.invoice_fakes import fake_invoice_owner_stubs


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_invoice_owner_stubs(monkeypatch)


def owner_values() -> dict[str, object]:
  return {"DEDUCTION_TYPE_LABELS": [list(item) for item in DEDUCTION_TYPE_LABELS.items()], "ACCOUNT_RUTA": [list(item) for item in ACCOUNT_RUTA.items()]}


def test_owner_values_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(owner_values, parity_fixture("bookkeeping/api06_owner_values.expected.json.gz"))


def test_registration_lines_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(build_invoice_registration_lines, parity_fixture("bookkeeping/invoice_registration_lines.expected.json.gz"))


def test_credit_note_lines_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(build_credit_note_lines, parity_fixture("bookkeeping/invoice_credit_note_lines.expected.json.gz"))


def test_cash_lines_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(build_invoice_cash_lines, parity_fixture("bookkeeping/invoice_cash_lines.expected.json.gz"))


def cash_partial(*args: Any) -> dict[str, Any]:
  built = build_invoice_cash_partial_lines(*args)
  return {**built, "outputVat": installment_output_vat(built["lines"])} if built["ok"] else built


def deduction_share(invoice: dict[str, Any], entity_type: str, paid_sek: Any) -> dict[str, Any]:
  return {
    "recognition": build_deduction_recognition_lines(invoice, entity_type, paid_sek),
    "carry": build_deduction_carry_lines(invoice, entity_type),
  }


def test_cash_partial_lines_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(cash_partial, parity_fixture("bookkeeping/invoice_cash_partial_lines.expected.json.gz"))


def test_deduction_share_lines_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(deduction_share, parity_fixture("bookkeeping/invoice_deduction_share_lines.expected.json.gz"))


def test_payment_lines_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(build_invoice_payment_lines, parity_fixture("bookkeeping/invoice_payment_lines.expected.json.gz"))


def test_payment_clearing_lines_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(build_invoice_payment_clearing_lines, parity_fixture("bookkeeping/invoice_payment_clearing_lines.expected.json.gz"))


def test_match_clearing_lines_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(build_invoice_match_clearing_lines, parity_fixture("bookkeeping/invoice_match_clearing_lines.expected.json.gz"))


def test_ledger_line_amount_in_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(ledger_line_amount_in, parity_fixture("bookkeeping/ledger_line_amount_in.expected.json.gz"))


def test_ledger_line_side_amount_in_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(ledger_line_side_amount_in, parity_fixture("bookkeeping/ledger_line_side_amount_in.expected.json.gz"))


def test_document_currency_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(document_currency, parity_fixture("bookkeeping/ledger_document_currency.expected.json.gz"))
