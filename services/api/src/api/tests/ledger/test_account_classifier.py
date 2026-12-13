"""Port of src/lib/bookkeeping/__tests__/account-classifier.test.ts: classify_account answers the BAS reference entry for
a BAS number and the heuristic otherwise."""

import pytest
from api.accounts.account_classifier import classify_account


class TestBasKnownAccountsDelegateToBasReference:
  @pytest.mark.parametrize(
    ("number", "account_type", "balance"),
    [
      ("1930", "asset", "debit"),
      ("2110", "untaxed_reserves", "credit"),
      ("2440", "liability", "credit"),
      ("3001", "revenue", "credit"),
      ("8016", "revenue", "credit"),
      ("8310", "revenue", "credit"),
      ("8420", "expense", "debit"),
      ("8811", "revenue", "debit"),
      ("8910", "expense", "debit"),
    ],
  )
  def test_classifies(self, number: str, account_type: str, balance: str) -> None:
    assert classify_account(number) == {"account_type": account_type, "normal_balance": balance}


class TestNonBasAccountsUseHeuristicFallback:
  @pytest.mark.parametrize(
    ("number", "account_type", "balance"),
    [
      ("1355", "asset", "debit"),
      ("2199", "untaxed_reserves", "credit"),
      ("2999", "liability", "credit"),
      ("3099", "revenue", "credit"),
      ("4995", "expense", "debit"),
      ("7095", "expense", "debit"),
      ("8015", "revenue", "credit"),
      ("8025", "revenue", "credit"),
      ("8195", "revenue", "credit"),
      ("8213", "revenue", "credit"),
      ("8499", "expense", "debit"),
      ("8895", "revenue", "credit"),
      ("8995", "expense", "debit"),
    ],
  )
  def test_classifies(self, number: str, account_type: str, balance: str) -> None:
    assert classify_account(number) == {"account_type": account_type, "normal_balance": balance}
