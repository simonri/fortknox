"""invoicing.api.01 against Node (fixtures from docs/port/tools/parity/record_invoicing.py): the quote status helpers and
the quote number preview format (src/lib/invoices/quote-status.ts), and the refresh-exchange-rate route's SEK twin."""

from decimal import Decimal
from typing import Any

from api.invoices.endpoints import refresh_fx_to_sek
from api.invoices.quote_status import effective_quote_status, format_quote_number, is_quote_expired


def _int(n: Any) -> int:
  # A JSON integer comes back as int; the TS took a number.
  return int(n)


def test_format_quote_number(parity_fixture, assert_parity) -> None:
  assert_parity(format_quote_number, parity_fixture("invoicing/format_quote_number.expected.json.gz"), args=lambda a: [_int(a[0])])


def test_is_quote_expired(parity_fixture, assert_parity) -> None:
  assert_parity(is_quote_expired, parity_fixture("invoicing/is_quote_expired.expected.json.gz"))


def test_effective_quote_status(parity_fixture, assert_parity) -> None:
  assert_parity(effective_quote_status, parity_fixture("invoicing/effective_quote_status.expected.json.gz"))


def test_refresh_fx_to_sek(parity_fixture, assert_parity) -> None:
  # The amount is the PostgREST double and the rate Riksbanken's double: both arrive as JSON numbers.
  assert_parity(refresh_fx_to_sek, parity_fixture("invoicing/refresh_fx_to_sek.expected.json.gz"), args=lambda a: [Decimal(str(a[0])), float(a[1])])
