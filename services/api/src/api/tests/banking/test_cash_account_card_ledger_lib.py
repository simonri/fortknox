"""Port of src/lib/cash-accounts/__tests__/card-ledger.test.ts (12 cases): api.cash_accounts.card_ledger."""

import pytest
from api.cash_accounts.card_ledger import CARD_LEDGER_ORDER, card_ledgers_of, is_card_cash_account, is_card_ledger_account, suggest_card_ledger


class TestIsCardLedgerAccount:
  @pytest.mark.parametrize("account", ["2480", "2485", "2489", "2890", "2894", "2896", "2899"])
  def test_accepts(self, account: str) -> None:
    assert is_card_ledger_account(account) is True

  @pytest.mark.parametrize("account", ["2893", "2891", "2892", "2895", "2897", "2898", "2440", "1930", "2490", "28900", "", None])
  def test_refuses(self, account: str | None) -> None:
    assert is_card_ledger_account(account) is False


class TestIsCardCashAccountAndCardLedgersOf:
  def test_reads_a_row_without_kind_as_a_bank_row(self) -> None:
    assert is_card_cash_account({}) is False
    assert is_card_cash_account({"kind": "bank"}) is False
    assert is_card_cash_account({"kind": "card"}) is True
    assert is_card_cash_account(None) is False

  def test_lists_the_card_ledgers_only(self) -> None:
    rows = [
      {"kind": "bank", "ledger_account": "1930"},
      {"kind": "card", "ledger_account": "2890"},
      {"ledger_account": "1686"},
      {"kind": "card", "ledger_account": "2899"},
    ]
    assert card_ledgers_of(rows) == ["2890", "2899"]


class TestSuggestCardLedger:
  def test_suggests_2890_when_nothing_uses_it(self) -> None:
    assert suggest_card_ledger(["1930"], {}) == {"ledger": "2890", "skipped": None}

  def test_suggests_2899_and_reports_2890_when_other_verifikat_use_2890(self) -> None:
    assert suggest_card_ledger(["1930"], {"2890": {"lines": 12, "balance": -8450}}) == {
      "ledger": "2899",
      "skipped": {"ledger": "2890", "lines": 12, "balance": -8450},
    }

  def test_skips_a_ledger_another_card_holds_without_reporting_it(self) -> None:
    assert suggest_card_ledger(["2890"], {}) == {"ledger": "2899", "skipped": None}

  def test_reports_only_a_used_ledger_ahead_of_the_suggestion(self) -> None:
    # 2890 free and unused: suggested; 2899 used further down is not news.
    assert suggest_card_ledger([], {"2899": {"lines": 3}}) == {"ledger": "2890", "skipped": None}

  def test_walks_2894_2896_and_kontokredit_after_2899(self) -> None:
    usage = {"2890": {"lines": 1}, "2899": {"lines": 2}, "2894": {"lines": 1}}
    assert suggest_card_ledger(["2896"], usage)["ledger"] == "2480"

  def test_suggests_the_first_free_ledger_flagged_when_every_free_one_is_in_use(self) -> None:
    usage = {ledger: {"lines": 1} for ledger in CARD_LEDGER_ORDER}
    assert suggest_card_ledger(["2890"], usage) == {"ledger": "2899", "skipped": {"ledger": "2899", "lines": 1}}

  def test_answers_none_when_every_card_ledger_is_taken(self) -> None:
    assert suggest_card_ledger(CARD_LEDGER_ORDER, {}) == {"ledger": None, "skipped": None}

  def test_never_suggests_2893(self) -> None:
    assert "2893" not in CARD_LEDGER_ORDER
    assert all(is_card_ledger_account(ledger) for ledger in CARD_LEDGER_ORDER)
