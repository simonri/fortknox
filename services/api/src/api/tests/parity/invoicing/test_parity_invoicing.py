"""invoicing.api.01 against Node (fixtures from docs/port/tools/parity/record_invoicing.py): the quote status helpers and
the quote number preview format (src/lib/invoices/quote-status.ts), and the refresh-exchange-rate route's SEK twin."""

from decimal import Decimal
from typing import Any

import pytest
from api.invoices.endpoints import refresh_fx_to_sek
from api.invoices.peppol_bis_billing import generate_peppol_bis_billing_invoice
from api.invoices.quote_status import effective_quote_status, format_quote_number, is_quote_expired
from api.tests.invoicing.conftest import install as install_owner_fakes


def _int(n: Any) -> int:
  # A JSON integer comes back as int; the TS took a number.
  return int(n)


def test_format_quote_number(parity_fixture, assert_parity) -> None:
  assert_parity(format_quote_number, parity_fixture("invoicing/format_quote_number.expected.json.gz"), args=lambda a: [_int(a[0])])


def test_is_quote_expired(parity_fixture, assert_parity) -> None:
  assert_parity(is_quote_expired, parity_fixture("invoicing/is_quote_expired.expected.json.gz"))


def test_effective_quote_status(parity_fixture, assert_parity) -> None:
  assert_parity(effective_quote_status, parity_fixture("invoicing/effective_quote_status.expected.json.gz"))


def test_peppol_bis_billing(parity_fixture, assert_parity, monkeypatch: pytest.MonkeyPatch) -> None:
  """Byte-exact UBL (PLAN 4.6) over 660 seeded invoices (record_invoicing_peppol.py), or the same issue list. The luhn
  and IBAN/BIC validators are purchasing stubs, run as their TS behavior while they are."""
  install_owner_fakes(monkeypatch)
  assert_parity(
    lambda case: generate_peppol_bis_billing_invoice(case["invoice"], case["customer"], case["items"], case["company"]),
    parity_fixture("invoicing/peppol_bis_billing.expected.json.gz"),
  )


def test_refresh_fx_to_sek(parity_fixture, assert_parity) -> None:
  # The amount is the PostgREST double and the rate Riksbanken's double: both arrive as JSON numbers.
  assert_parity(refresh_fx_to_sek, parity_fixture("invoicing/refresh_fx_to_sek.expected.json.gz"), args=lambda a: [Decimal(str(a[0])), float(a[1])])
