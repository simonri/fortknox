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

# The fixture was recorded at the previous pin (b0b481b9d); ledger.delta.02 brought currency-utils.ts to the f55bc8614
# pin (sekOfForeign: one decimal öre rounding of amount x rate, roundOre on a stored SEK amount), which moves foreign
# amounts on a half öre. bookkeeping re-records it at its delta (FOLLOWUPS).
STALE_PIN = "bookkeeping fixture recorded at b0b481b9d; currency-utils is at the f55bc8614 pin until bookkeeping re-records it"


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_invoice_owner_stubs(monkeypatch)


@pytest.mark.xfail(strict=True, reason=STALE_PIN)
def test_propose_send_lines_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(propose_send_lines, parity_fixture("bookkeeping/propose_send_lines.expected.json.gz"))


@pytest.mark.xfail(strict=True, reason=STALE_PIN)
def test_propose_payment_lines_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(propose_payment_lines, parity_fixture("bookkeeping/propose_payment_lines.expected.json.gz"))


def test_resolve_invoice_payment_source_type_matches_ts(parity_fixture, assert_parity) -> None:
  def source_type(invoice_already_booked: bool, accounting_method: str) -> str:
    return resolve_invoice_payment_source_type(invoice_already_booked=invoice_already_booked, accounting_method=accounting_method)  # type: ignore[arg-type]

  assert_parity(source_type, parity_fixture("bookkeeping/propose_payment_source_type.expected.json.gz"))
