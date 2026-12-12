"""ledger.api.09 against Node (fixtures from docs/port/tools/parity/record_ledger_api09.py): the account role packs and
resolver, the bas-data maps and predicates over every 4-digit number, the month-end test of the monthly revaluation and
the ECB csv reader. The owner values pin bookkeeping's RESULTATKONTO_FIRST/LAST value stubs (RULINGS ruling 1)."""

from typing import Any

from api.accounts.account_roles import ACCOUNT_ROLES, PINNED_JURISDICTION, AccountRoleError, AccountRoleScope, resolve_account_role
from api.accounts.account_roles.se_bas import SE_BAS_ACCOUNT_ROLES
from api.accounts.bas_data.accumulated_contra_accounts import is_accumulated_contra_account
from api.accounts.bas_data.article_type_sales_accounts import ARTICLE_TYPE_SALES_ACCOUNTS
from api.accounts.bas_data.purchase_category_accounts import SE_PURCHASE_CATEGORY_ACCOUNTS, SE_PURCHASE_CATEGORY_PACK, se_purchase_categories_for_account
from api.accounts.bas_data.result_accounts import (
  BUDGET_EXAMPLE_ACCOUNTS,
  RESULTATKONTO_FIRST,
  RESULTATKONTO_LAST,
  is_arets_resultat_account,
  is_resultatkonto,
  is_revenue_account,
  is_year_end_account,
)
from api.currency.ecb import parse_ecb_csv
from api.currency.revaluation_monthly import is_month_end


def owner_values() -> dict[str, Any]:
  return {
    "ACCOUNT_ROLES": list(ACCOUNT_ROLES),
    "PINNED_JURISDICTION": {"jurisdiction": PINNED_JURISDICTION.jurisdiction},
    "SE_BAS_ACCOUNT_ROLES": [[k, v] for k, v in SE_BAS_ACCOUNT_ROLES.items()],
    "ARTICLE_TYPE_SALES_ACCOUNTS": [[k, dict(v)] for k, v in ARTICLE_TYPE_SALES_ACCOUNTS.items()],
    "SE_PURCHASE_CATEGORY_ACCOUNTS": [[k, list(v)] for k, v in SE_PURCHASE_CATEGORY_ACCOUNTS.items()],
    "SE_PURCHASE_CATEGORY_PACK_COUNTRY": SE_PURCHASE_CATEGORY_PACK.country,
    "BUDGET_EXAMPLE_ACCOUNTS": [[k, v] for k, v in BUDGET_EXAMPLE_ACCOUNTS.items()],
    "RESULTATKONTO_FIRST": RESULTATKONTO_FIRST,
    "RESULTATKONTO_LAST": RESULTATKONTO_LAST,
  }


def resolve_role(jurisdiction: str, role: str) -> dict[str, Any]:
  try:
    return {"account": resolve_account_role(AccountRoleScope(jurisdiction=jurisdiction), role)}  # type: ignore[arg-type]
  except AccountRoleError as error:
    return {"code": error.code, "jurisdiction": error.jurisdiction, "role": error.role, "message": error.message}


def parse_csv(csv: str, currency: str, on_or_after: str) -> Any:
  rate = parse_ecb_csv(csv, currency, on_or_after)
  return None if rate is None else {"currency": rate.currency, "rate": rate.rate, "date": rate.date}


def test_owner_values(parity_fixture, assert_parity) -> None:
  assert_parity(owner_values, parity_fixture("ledger/api09_owner_values.expected.json.gz"))


def test_resolve_account_role(parity_fixture, assert_parity) -> None:
  assert_parity(resolve_role, parity_fixture("ledger/api09_resolve_account_role.expected.json.gz"))


def test_is_accumulated_contra_account(parity_fixture, assert_parity) -> None:
  assert_parity(is_accumulated_contra_account, parity_fixture("ledger/api09_is_accumulated_contra_account.expected.json.gz"))


def test_is_arets_resultat_account(parity_fixture, assert_parity) -> None:
  assert_parity(is_arets_resultat_account, parity_fixture("ledger/api09_is_arets_resultat_account.expected.json.gz"))


def test_is_resultatkonto(parity_fixture, assert_parity) -> None:
  assert_parity(is_resultatkonto, parity_fixture("ledger/api09_is_resultatkonto.expected.json.gz"))


def test_is_revenue_account(parity_fixture, assert_parity) -> None:
  assert_parity(is_revenue_account, parity_fixture("ledger/api09_is_revenue_account.expected.json.gz"))


def test_is_year_end_account(parity_fixture, assert_parity) -> None:
  assert_parity(is_year_end_account, parity_fixture("ledger/api09_is_year_end_account.expected.json.gz"))


def test_se_purchase_categories_for_account(parity_fixture, assert_parity) -> None:
  assert_parity(lambda a: list(se_purchase_categories_for_account(a)), parity_fixture("ledger/api09_se_purchase_categories_for_account.expected.json.gz"))


def test_pack_accounts_for(parity_fixture, assert_parity) -> None:
  assert_parity(lambda code: list(SE_PURCHASE_CATEGORY_PACK.accounts_for(code)), parity_fixture("ledger/api09_pack_accounts_for.expected.json.gz"))


def test_is_month_end(parity_fixture, assert_parity) -> None:
  assert_parity(is_month_end, parity_fixture("ledger/api09_is_month_end.expected.json.gz"))


def test_parse_ecb_csv(parity_fixture, assert_parity) -> None:
  assert_parity(parse_csv, parity_fixture("ledger/api09_parse_ecb_csv.expected.json.gz"))
