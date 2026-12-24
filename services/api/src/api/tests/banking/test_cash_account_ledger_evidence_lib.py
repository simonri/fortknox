"""Port of src/lib/cash-accounts/__tests__/ledger-evidence.test.ts (29): which ledger account the books say a synced bank
account belongs on (api.cash_accounts.ledger_evidence, ported early by banking.api.10)."""

from typing import Any

import pytest
from api.cash_accounts.ledger_evidence import HIT_DOMINANCE, MIN_TRANSACTION_HITS, LedgerMove, LedgerSuggestion, suggest_ledger_changes


def account(id_: str, ledger: str, **overrides: Any) -> dict[str, Any]:
  return {"id": id_, "ledger_account": ledger, "bank_connection_id": "conn-1", "enabled": True, "connection_status": "active", **overrides}


def hits(cash_account_id: str, ledger: str, n: Any, kind: str = "transactions") -> dict[str, Any]:
  return {"cash_account_id": cash_account_id, "kind": kind, "ledger_account": ledger, "hits": n, "balance_date": None}


def balance(cash_account_id: str, ledger: str, day: str = "2025-12-31") -> dict[str, Any]:
  return {"cash_account_id": cash_account_id, "kind": "balance", "ledger_account": ledger, "hits": None, "balance_date": day}


def move(cash_account_id: str, from_: str, to: str, basis: Any, n: int = 0, day: str | None = None) -> LedgerMove:
  return LedgerMove(cash_account_id=cash_account_id, connection_id="conn-1", from_=from_, to=to, basis=basis, hits=n, balance_date=day)


def first_moves(suggestions: list[LedgerSuggestion]) -> list[tuple[str, str, str]]:
  return [(s.kind, s.moves[0].cash_account_id, s.moves[0].to) for s in suggestions]


class TestTransactions:
  def test_suggests_the_ledger_account_the_unbooked_rows_are_booked_on(self) -> None:
    assert suggest_ledger_changes([account("a", "1940")], [hits("a", "1920", 46)]) == [
      LedgerSuggestion("move", [move("a", "1940", "1920", "transactions", 46)])
    ]

  def test_needs_the_minimum_number_of_rows(self) -> None:
    assert suggest_ledger_changes([account("a", "1940")], [hits("a", "1920", MIN_TRANSACTION_HITS - 1)]) == []
    assert len(suggest_ledger_changes([account("a", "1940")], [hits("a", "1920", MIN_TRANSACTION_HITS)])) == 1

  def test_needs_the_rows_on_the_other_account_to_outnumber_those_on_the_current_one(self) -> None:
    own = 4
    short = [hits("a", "1940", own), hits("a", "1920", HIT_DOMINANCE * own - 1)]
    enough = [hits("a", "1940", own), hits("a", "1920", HIT_DOMINANCE * own)]
    assert suggest_ledger_changes([account("a", "1940")], short) == []
    assert len(suggest_ledger_changes([account("a", "1940")], enough)) == 1

  def test_says_nothing_when_the_rows_sit_on_the_current_account(self) -> None:
    assert suggest_ledger_changes([account("a", "1930")], [hits("a", "1930", 80), hits("a", "1920", 2)]) == []

  def test_says_nothing_when_two_other_accounts_compete(self) -> None:
    assert suggest_ledger_changes([account("a", "1940")], [hits("a", "1920", 46), hits("a", "1921", 40)]) == []

  def test_reads_numeric_strings_and_ignores_rows_that_are_not_bank_ledger_accounts_or_of_an_unknown_kind(self) -> None:
    rows = [hits("a", "1920", "12"), hits("a", "2440", 500), hits("a", "1921", 500, kind="booked")]
    assert [s.moves[0].to for s in suggest_ledger_changes([account("a", "1940")], rows)] == ["1920"]


class TestBalance:
  def test_is_enough_on_its_own_with_no_matching_row_at_all(self) -> None:
    assert suggest_ledger_changes([account("a", "1940")], [balance("a", "1920")]) == [
      LedgerSuggestion("move", [move("a", "1940", "1920", "balance", 0, "2025-12-31")])
    ]

  def test_carries_the_few_rows_that_do_match_without_needing_them(self) -> None:
    [suggestion] = suggest_ledger_changes([account("a", "1940")], [balance("a", "1920"), hits("a", "1920", 2)])
    assert (suggestion.moves[0].basis, suggestion.moves[0].hits) == ("balance", 2)

  def test_says_nothing_when_the_current_account_matches(self) -> None:
    assert suggest_ledger_changes([account("a", "1940")], [balance("a", "1940")]) == []
    assert suggest_ledger_changes([account("a", "1940")], [balance("a", "1940"), balance("a", "1920")]) == []

  def test_says_nothing_when_it_equals_several_other_accounts(self) -> None:
    assert suggest_ledger_changes([account("a", "1940")], [balance("a", "1920"), balance("a", "1950")]) == []


class TestBothKindsTogether:
  def test_names_the_rows_as_the_basis_when_both_agree_and_keeps_the_balance_day(self) -> None:
    [suggestion] = suggest_ledger_changes([account("a", "1940")], [hits("a", "1920", 46), balance("a", "1920", "2026-01-01")])
    assert suggestion.moves == [move("a", "1940", "1920", "transactions", 46, "2026-01-01")]

  def test_suggests_nothing_when_they_point_at_different_accounts(self) -> None:
    assert suggest_ledger_changes([account("a", "1940")], [hits("a", "1920", 46), balance("a", "1950")]) == []

  def test_suggests_nothing_when_the_rows_point_away_and_the_balance_says_the_mapping_is_right(self) -> None:
    assert suggest_ledger_changes([account("a", "1940")], [hits("a", "1920", 46), balance("a", "1940")]) == []

  def test_suggests_nothing_when_the_balance_points_away_and_the_rows_say_the_mapping_is_right(self) -> None:
    assert suggest_ledger_changes([account("a", "1940")], [hits("a", "1940", 46), balance("a", "1920")]) == []

  def test_lets_the_rows_stand_when_the_balance_equals_the_same_account_among_others(self) -> None:
    rows = [hits("a", "1920", 46), balance("a", "1920"), balance("a", "1950")]
    assert [s.moves[0].to for s in suggest_ledger_changes([account("a", "1940")], rows)] == ["1920"]


class TestWhoHoldsTheLedgerAccount:
  def test_returns_one_swap_when_two_accounts_point_at_each_other(self) -> None:
    rows = [hits("a", "1920", 46), balance("b", "1940", "2025-12-31")]
    assert suggest_ledger_changes([account("a", "1940"), account("b", "1920")], rows) == [
      LedgerSuggestion("swap", [move("b", "1920", "1940", "balance", 0, "2025-12-31"), move("a", "1940", "1920", "transactions", 46)])
    ]

  def test_returns_the_swap_also_when_the_two_accounts_come_from_different_bank_connections(self) -> None:
    accounts = [account("a", "1940"), account("b", "1920", bank_connection_id="conn-2")]
    [swap] = suggest_ledger_changes(accounts, [hits("a", "1920", 46), hits("b", "1940", 30)])
    assert swap.kind == "swap"
    assert sorted(m.connection_id for m in swap.moves) == ["conn-1", "conn-2"]

  def test_trades_places_with_a_holder_of_the_same_connection_that_nothing_in_the_books_ties_to_its_ledger_account(self) -> None:
    # The busy account got 1931 because a savings account took 1930.
    accounts = [account("a", "1931"), account("b", "1930")]
    assert suggest_ledger_changes(accounts, [hits("a", "1930", 46)]) == [
      # The holder only makes room: no evidence of its own.
      LedgerSuggestion("one_sided_swap", [move("a", "1931", "1930", "transactions", 46), move("b", "1930", "1931", None)])
    ]

  def test_trades_places_on_a_balance_match_alone_and_when_the_holder_has_rows_booked_on_unrelated_accounts(self) -> None:
    accounts = [account("a", "1931"), account("b", "1930")]
    [suggestion] = suggest_ledger_changes(accounts, [balance("a", "1930", "2025-12-31"), hits("b", "1950", 2)])
    assert suggestion.kind == "one_sided_swap"
    assert [(m.cash_account_id, m.to, m.basis) for m in suggestion.moves] == [("a", "1930", "balance"), ("b", "1931", None)]

  def test_does_not_trade_places_when_a_bank_row_of_the_holder_is_booked_on_its_ledger_account(self) -> None:
    # One row is enough: the holder's placement then says something.
    assert suggest_ledger_changes([account("a", "1931"), account("b", "1930")], [hits("a", "1930", 46), hits("b", "1930", 1)]) == []

  def test_does_not_trade_places_when_the_holder_has_a_balance_match_on_its_ledger_account(self) -> None:
    assert suggest_ledger_changes([account("a", "1931"), account("b", "1930")], [hits("a", "1930", 46), balance("b", "1930")]) == []

  def test_does_not_trade_places_with_a_holder_of_another_bank_connection(self) -> None:
    assert suggest_ledger_changes([account("a", "1931"), account("b", "1930", bank_connection_id="conn-2")], [hits("a", "1930", 46)]) == []

  def test_does_not_trade_places_with_a_holder_that_points_at_a_third_ledger_account_its_own_move_comes_first(self) -> None:
    rows = [hits("a", "1930", 46), hits("b", "1950", 20)]
    assert first_moves(suggest_ledger_changes([account("a", "1931"), account("b", "1930")], rows)) == [("move", "b", "1950")]

  def test_does_not_trade_places_when_another_account_points_at_the_ledger_account_the_holder_would_get(self) -> None:
    # c wants 1931, which a would hand to b.
    accounts = [account("a", "1931"), account("b", "1930"), account("c", "1941")]
    assert suggest_ledger_changes(accounts, [hits("a", "1930", 46), hits("c", "1931", 30)]) == []

  def test_lets_the_holder_move_first_when_its_evidence_points_to_a_third_account(self) -> None:
    accounts = [account("a", "1940"), account("b", "1920", bank_connection_id="conn-2")]
    # Only the holder's own move now; the other follows once 1920 is free.
    assert first_moves(suggest_ledger_changes(accounts, [hits("a", "1920", 46), hits("b", "1950", 20)])) == [("move", "b", "1950")]
    afterwards = [account("a", "1940"), account("b", "1950", bank_connection_id="conn-2")]
    assert [s.moves[0].to for s in suggest_ledger_changes(afterwards, [hits("a", "1920", 46)])] == ["1920"]

  @pytest.mark.parametrize(
    "holder",
    [
      account("m", "1920", bank_connection_id=None),
      account("m", "1920", enabled=False),
      account("m", "1920", bank_connection_id="conn-old", connection_status="revoked"),
    ],
    ids=["manual", "disabled", "revoked"],
  )
  def test_suggests_a_ledger_account_held_by_a_row_nothing_syncs_onto(self, holder: dict[str, Any]) -> None:
    assert [s.kind for s in suggest_ledger_changes([account("a", "1940"), holder], [hits("a", "1920", 46)])] == ["move"]

  def test_leaves_both_alone_when_two_accounts_point_at_the_same_ledger_account(self) -> None:
    assert suggest_ledger_changes([account("a", "1940"), account("b", "1941")], [hits("a", "1920", 46), hits("b", "1920", 46)]) == []

  def test_does_not_swap_when_a_third_account_wants_one_of_the_two_ledger_accounts(self) -> None:
    accounts = [account("a", "1940"), account("b", "1920"), account("c", "1941")]
    assert suggest_ledger_changes(accounts, [hits("a", "1920", 46), hits("b", "1940", 30), hits("c", "1940", 30)]) == []

  def test_reads_evidence_only_for_accounts_a_live_connection_syncs_onto(self) -> None:
    rows = [hits("a", "1920", 46)]
    assert suggest_ledger_changes([account("a", "1940", bank_connection_id=None)], rows) == []
    assert suggest_ledger_changes([account("a", "1940", enabled=False)], rows) == []
    assert suggest_ledger_changes([account("a", "1940", connection_status="revoked")], rows) == []
    # Evidence for an account that is not in the list is dropped.
    assert suggest_ledger_changes([account("z", "1930")], rows) == []
