"""Port of src/extensions/general/enable-banking/lib/__tests__/account-currency.test.ts (4 cases, 13 rows): accounts
the bank reports as 'XXX' (ISO 4217 "no currency") resolve from evidence, else SEK (feedback seq 753539)."""

import pytest
from api.open_banking.account_currency import resolve_account_currency


class TestResolveAccountCurrency:
  @pytest.mark.parametrize(("reported", "expected"), [("SEK", "SEK"), ("eur", "EUR"), (" usd ", "USD")])
  def test_keeps_a_reported_currency_over_any_evidence(self, reported: str, expected: str) -> None:
    assert resolve_account_currency(reported, ["NOK"]) == expected

  # The TS rows null and undefined are both None here.
  @pytest.mark.parametrize("reported", ["XXX", "xxx", "", "   ", None, "SEKK", "S1K"])
  def test_reads_unknown_and_falls_back_to_sek_without_evidence(self, reported: object) -> None:
    assert resolve_account_currency(reported) == "SEK"

  def test_takes_the_first_known_currency_from_the_evidence_strongest_first(self) -> None:
    # Stored currency, then a balance's balance_amount.currency, then a transaction's.
    assert resolve_account_currency("XXX", ["EUR", "USD", "SEK"]) == "EUR"
    assert resolve_account_currency("XXX", [None, "usd", "SEK"]) == "USD"
    assert resolve_account_currency(None, [None, "", "GBP"]) == "GBP"

  def test_never_returns_xxx_even_when_every_piece_of_evidence_is_xxx(self) -> None:
    assert resolve_account_currency("XXX", ["XXX", "xxx", None]) == "SEK"
