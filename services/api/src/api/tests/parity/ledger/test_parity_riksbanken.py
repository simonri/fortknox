"""src/lib/currency/riksbanken.ts's pure exports against Node (fixtures from docs/port/tools/parity/record_ledger.py):
formatCurrencyAmount over a grid of amounts (both zeros, fractions and half-öre ties, negatives, thousands groups,
large values) x the 7 currencies, and convertToSEK over the same amounts x a set of rates."""

from api.currency.riksbanken import convert_to_sek, format_currency_amount


def test_format_currency_amount(parity_fixture, assert_parity) -> None:
  assert_parity(format_currency_amount, parity_fixture("ledger/format_currency_amount.expected.json.gz"))


def test_convert_to_sek(parity_fixture, assert_parity) -> None:
  assert_parity(convert_to_sek, parity_fixture("ledger/convert_to_sek.expected.json.gz"))
