"""src/lib/currency/riksbanken.ts's convertToSEK at the old pin against Node (fixtures from
docs/port/tools/parity/record_ledger.py), over a grid of amounts x a set of rates. formatCurrencyAmount is gone at
f55bc8614 and so is its port; convert_to_sek stays while its callers still use it."""

from api.currency.riksbanken import convert_to_sek


def test_convert_to_sek(parity_fixture, assert_parity) -> None:
  assert_parity(convert_to_sek, parity_fixture("ledger/convert_to_sek.expected.json.gz"))
