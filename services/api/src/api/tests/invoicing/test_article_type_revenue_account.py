"""Port of src/lib/invoices/__tests__/article-type-revenue-account.test.ts (crm#1661)."""

from collections.abc import Collection
from typing import Any

import pytest
from api.accounts.bas_reference import is_standard_bas_account
from api.invoices.article_type_revenue_account import (
  ARTICLE_TYPE_REVENUE_ACCOUNT_NUMBERS,
  ArticleDerivation,
  accounts_with_booked_sales,
  article_type_candidate_account,
  article_type_history_window,
  derive_article_type_revenue_account,
  usable_article_type_accounts,
)

TJANST = ArticleDerivation(type="tjanst", derives=True)
VARA = ArticleDerivation(type="vara", derives=True)
OWN_ACCOUNT = ArticleDerivation(type="tjanst", derives=False)


def row(account_number: str, account_name: str, rate: float | None = None) -> dict[str, Any]:
  return {"account_number": account_number, "account_name": account_name, "account_class": 3, "default_vat_rate": rate, "default_vat_treatment": None}


class TestUsableArticleTypeAccounts:
  def test_accepts_an_account_the_momsdeklaration_counts_at_its_rate_configured_or_named(self) -> None:
    assert usable_article_type_accounts([row("3041", "Försäljning tjänster", 0.25), row("3052", "Försäljning varor inom Sverige, 12 % moms")]) == {
      "3041",
      "3052",
    }

  def test_refuses_an_account_the_declaration_cannot_classify_or_classifies_at_another_rate(self) -> None:
    rows = [
      row("3041", "Arbetsintäkt"),  # no rate configured, none in the name
      row("3043", "Försäljning tjänster", 0.25),  # configured 25 % on the 6 % slot
      row("3051", "Försäljning varor 12 % moms"),  # name states another rate
    ]
    assert usable_article_type_accounts(rows) == set()

  def test_ignores_accounts_outside_the_tjanst_vara_table(self) -> None:
    assert usable_article_type_accounts([row("3001", "Försäljning inom Sverige, 25 % moms", 0.25)]) == set()

  def test_derives_only_company_accounts_none_of_them_is_a_bas_2026_reference_account(self) -> None:
    assert [account for account in ARTICLE_TYPE_REVENUE_ACCOUNT_NUMBERS if is_standard_bas_account(account)] == []


class TestDeriveArticleTypeRevenueAccount:
  @staticmethod
  def derive(requested: str | None, treatment: str, article: ArticleDerivation | None, usable: Collection[str] = ("3041", "3042", "3051")) -> str | None:
    return derive_article_type_revenue_account(requested=requested, treatment=treatment, article=article, usable=set(usable))

  def test_picks_the_tjanst_or_vara_account_for_the_line_rate_when_the_company_has_it(self) -> None:
    assert self.derive(None, "standard_25", TJANST) == "3041"
    assert self.derive(None, "standard_25", VARA) == "3051"
    assert self.derive(None, "reduced_12", TJANST) == "3042"

  def test_keeps_none_the_3001_3003_default_when_the_company_lacks_the_account(self) -> None:
    assert self.derive(None, "reduced_12", VARA) is None
    assert self.derive(None, "standard_25", TJANST, usable=()) is None

  @pytest.mark.parametrize("treatment", ["exempt", "reverse_charge", "reverse_charge_domestic", "export"])
  def test_leaves_momsfri_reverse_charge_and_export_lines_on_their_statutory_account(self, treatment: str) -> None:
    assert self.derive(None, treatment, TJANST) is None

  def test_never_touches_a_line_without_an_article_a_type_or_with_an_article_of_its_own_account(self) -> None:
    assert self.derive(None, "standard_25", None) is None
    assert self.derive(None, "standard_25", ArticleDerivation(type=None, derives=True)) is None
    assert self.derive("3011", "standard_25", OWN_ACCOUNT) == "3011"

  def test_keeps_an_explicit_line_account_including_another_type_account_at_the_same_rate(self) -> None:
    assert self.derive("3011", "standard_25", TJANST) == "3011"
    assert self.derive("3051", "standard_25", TJANST) == "3051"

  def test_re_derives_a_frozen_type_account_when_the_line_moved_to_another_rate(self) -> None:
    assert self.derive("3041", "reduced_12", TJANST) == "3042"
    assert self.derive("3051", "reduced_12", VARA) is None
    assert self.derive("3041", "exempt", TJANST) is None


class TestArticleTypeCandidateAccount:
  @staticmethod
  def candidate(requested: str | None, treatment: str, article: ArticleDerivation | None) -> str | None:
    return article_type_candidate_account(requested=requested, treatment=treatment, article=article)

  def test_names_the_account_a_deriving_line_asks_for_re_derived_lines_included(self) -> None:
    assert self.candidate(None, "standard_25", TJANST) == "3041"
    assert self.candidate("3041", "reduced_6", TJANST) == "3043"

  def test_names_nothing_for_a_kept_account_a_non_domestic_line_or_an_article_with_its_own_account(self) -> None:
    assert self.candidate("3011", "standard_25", TJANST) is None
    assert self.candidate(None, "export", TJANST) is None
    assert self.candidate(None, "standard_25", OWN_ACCOUNT) is None
    assert self.candidate(None, "standard_25", None) is None


class TestArticleTypeHistoryWindow:
  def test_spans_the_rakenskapsar_of_the_invoice_date_and_the_one_before(self) -> None:
    assert article_type_history_window("2026-11-04", 1) == {"from": "2025-01-01", "to": "2026-12-31"}
    assert article_type_history_window("2026-03-10", 5) == {"from": "2024-05-01", "to": "2026-04-30"}
    assert article_type_history_window("2026-05-01", 5) == {"from": "2025-05-01", "to": "2027-04-30"}

  def test_falls_back_to_a_calendar_year_for_an_unknown_start_month_and_to_nothing_for_a_malformed_date(self) -> None:
    calendar = {"from": "2025-01-01", "to": "2026-12-31"}
    assert article_type_history_window("2026-11-04", None) == calendar
    assert article_type_history_window("2026-11-04", 13) == calendar
    assert article_type_history_window("not-a-date", 1) is None


class TestAccountsWithBookedSales:
  def test_counts_an_account_the_company_credited_also_when_it_was_later_debited_back(self) -> None:
    rows = [
      {"account_number": "3041", "credit": "1250.00"},
      {"account_number": "3051", "credit": "0"},
      {"account_number": "3042", "credit": None},
      {"account_number": "3052", "credit": 0.01},
    ]
    assert accounts_with_booked_sales(rows) == {"3041", "3052"}
