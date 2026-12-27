"""The voucher of the transition to K3, K3 35.11 (src/lib/bokslut/k3-transition/__tests__/transition.test.ts): every adjustment and
the opening deferred tax against equity, never through the income statement, and only on balance sheet accounts."""

from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.engine import validate_balance
from api.closing.deferred_tax_rules import DeferredTaxBalances, deferred_tax_posting
from api.closing.k3_transition_rules import K3_RELIEF_RULE_CODES, K3_RELIEF_RULES, adjustment_errors, transition_lines


def adjustment(account: str, amount: int, description: str) -> dict[str, Any]:
  return {"account_number": account, "amount": Decimal(amount), "description": description}


class TestAdjustmentErrors:
  def test_takes_balance_sheet_accounts_outside_equity_and_deferred_tax_with_an_amount_and_a_description(self) -> None:
    assert adjustment_errors([adjustment("1790", 12_500, "Förutbetald kostnad")]) == []
    errors = adjustment_errors(
      [adjustment("5010", 1, "Hyra"), adjustment("2091", 1, "Eget kapital"), adjustment("2240", 1, "Skatt"), adjustment("1510", 0, " ")]
    )
    assert len(errors) == 5
    assert all(words in error for words, error in zip(("klass 1 och 2", "motkontot", "beräknas här"), errors, strict=False))

  @pytest.mark.parametrize("account", ["1010", "1012", "1019"])
  def test_refuses_own_development_on_1010_1019_which_k3_35_16_never_capitalises_at_the_transition(self, account: str) -> None:
    [error] = adjustment_errors([adjustment(account, 300_000, "Utvecklingsutgifter")])
    assert "35.16" in error
    assert adjustment_errors([adjustment("1090", 30_000, "Förvärvad licens")]) == []


class TestReliefRules:
  def test_words_35_25_as_the_share_based_payment_relief_of_chapter_26(self) -> None:
    # The development rule is 35.16, a mandatory exception, not a relief a company picks.
    assert "Kapitel 26" in K3_RELIEF_RULES["35.25"]
    assert "35.16" not in K3_RELIEF_RULE_CODES

  def test_lists_the_relief_rules_the_database_accepts(self) -> None:
    assert K3_RELIEF_RULE_CODES == ("35.21", "35.22", "35.23", "35.24", "35.25", "35.26", "35.28", "35.29", "35.34")


def test_books_the_opening_deferred_tax_and_each_adjustment_against_equity_balanced() -> None:
  deferred = deferred_tax_posting(DeferredTaxBalances(Decimal(0), Decimal(0)), Decimal(20_600))
  lines = transition_lines(
    equity_account="2091",
    adjustments=[adjustment("1790", 12_500, "Förutbetald hyra"), adjustment("2990", -4_000, "Upplupen kostnad")],
    deferred_tax_lines=deferred.lines,
  )
  assert [(line["account_number"], line["debit_amount"], line["credit_amount"], line["line_description"]) for line in lines] == [
    ("2091", 20_600, 0, "Uppskjuten skatt vid övergången till K3"),
    ("2240", 0, 20_600, "Avsättning för uppskjuten skatt"),
    ("1790", 12_500, 0, "Förutbetald hyra"),
    ("2091", 0, 12_500, "Förutbetald hyra"),
    ("2990", 0, 4_000, "Upplupen kostnad"),
    ("2091", 4_000, 0, "Upplupen kostnad"),
  ]
  assert validate_balance(lines)[0]  # type: ignore[arg-type]
