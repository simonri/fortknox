"""bookkeeping.api.06's early ports of the dialog proposals against Accounted, recorded by
docs/port/tools/parity/record_bookkeeping_propose_lines.py: api.bookkeeping.propose_send_lines (proposeSendLines) and
api.bookkeeping.propose_payment_lines (proposePaymentLines, resolveInvoicePaymentSourceType).

The builders call ledger's and invoicing's still-stubbed helpers (currency-utils, getDisplayTotal, computeDeduction...);
those run as their TS bodies (fake_while_stubbed via tests/bookkeeping/invoice_fakes.py) until the owners land.
"""

import pytest
from api.bookkeeping.propose_payment_lines import propose_payment_lines, resolve_invoice_payment_source_type
from api.bookkeeping.propose_send_lines import propose_send_lines
from api.tests.bookkeeping.invoice_fakes import fake_invoice_owner_stubs


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_invoice_owner_stubs(monkeypatch)


def test_propose_send_lines_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(propose_send_lines, parity_fixture("bookkeeping/propose_send_lines.expected.json.gz"))


def test_propose_payment_lines_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(propose_payment_lines, parity_fixture("bookkeeping/propose_payment_lines.expected.json.gz"))


def test_propose_send_lines_of_a_two_step_credit_note_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(propose_send_lines, parity_fixture("bookkeeping/propose_send_lines_two_step_credit.expected.json.gz"))


def test_propose_payment_lines_of_what_1510_carries_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(propose_payment_lines, parity_fixture("bookkeeping/propose_payment_lines_carried.expected.json.gz"))


def test_resolve_invoice_payment_source_type_matches_ts(parity_fixture, assert_parity) -> None:
  def source_type(invoice_already_booked: bool, accounting_method: str) -> str:
    return resolve_invoice_payment_source_type(invoice_already_booked=invoice_already_booked, accounting_method=accounting_method)  # type: ignore[arg-type]

  assert_parity(source_type, parity_fixture("bookkeeping/propose_payment_source_type.expected.json.gz"))
