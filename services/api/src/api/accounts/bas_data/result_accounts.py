"""Result-account predicates (port of src/lib/bookkeeping/bas-data/result-accounts.ts, ledger.api.09)."""

from api.bookkeeping.result_account_ranges import RESULTATKONTO_FIRST, RESULTATKONTO_LAST
from api.common.invariants.account_number import is_account_number
from api.common.zod import compile_js_regex

__all__ = [
  "BUDGET_EXAMPLE_ACCOUNTS",
  "RESULTATKONTO_FIRST",
  "RESULTATKONTO_LAST",
  "is_arets_resultat_account",
  "is_resultatkonto",
  "is_revenue_account",
  "is_year_end_account",
]


def is_arets_resultat_account(account: str) -> bool:
  """BAS 8990-8999, årets resultat: 8990 Resultat and 8999 Årets resultat, both SRU 7450. A previous system or an
  owner moves the year's result to equity through them by hand (Dr 899x / Cr 2099 for a profit), so their balance
  mirrors the result instead of adding to it. Reports that compute the year's result leave them out; reports that
  list accounts (Resultatrapport) show them. One definition, so an omföring through 8990 reads like one through 8999
  everywhere."""
  return "8990" <= account <= "8999"


def is_year_end_account(account: str, result_account: str) -> bool:
  """Whether a BAS account is one a bokslut books to: 88xx bokslutsdispositioner (periodiseringsfond,
  överavskrivningar), 89xx skatt och årets resultat, or the legal form's result account (`result_account`, 2099 for
  an aktiebolag, from the form profile). An SIE append flags vouchers that carry one (issue #108): they change the
  year's closing balance, which a next year with a posted IB then no longer matches."""
  return account.startswith(("88", "89")) or account == result_account


def is_resultatkonto(account: str) -> bool:
  """The resultatkonton, BAS classes 3-8: every account of the resultaträkning. What a budget covers (accounted#134,
  P&L only) and what budget against actual compares."""
  return is_account_number(account) and RESULTATKONTO_FIRST <= account <= RESULTATKONTO_LAST


_REVENUE_ACCOUNT = compile_js_regex(r"^3\d{3}$")


def is_revenue_account(account: str) -> bool:
  """BAS class 3, rörelsens intäkter: a budget sheet's sign is read from these rows (revenue above zero means the
  sheet writes revenue positive)."""
  return _REVENUE_ACCOUNT.search(account) is not None


# The resultatkonton the budget API's examples show: sales of services and rent.
BUDGET_EXAMPLE_ACCOUNTS = {"sales": "3010", "rent": "5010"}
