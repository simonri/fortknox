"""The BAS ranges of the resultaträkning, and the interim accounts a manual periodisering releases from (port of
src/lib/bookkeeping/result-account-ranges.ts, bookkeeping.api.15). isBasInterestIncomeAccount was ported early by
platform.delta.03 for lib/api/schemas.ts; the rest of the file by bookkeeping.delta.02 for the "Ny periodisering"
body's target_account refine.

The resultatkonton are classes 3-8; the dimension cross report's ready-made measures (accounted#133) are class 3,
rörelsens intäkter, and classes 4-7, rörelsens kostnader.
"""

from typing import Literal

from api.common.zod import compile_js_regex

RESULTATKONTO_FIRST = "3000"
RESULTATKONTO_LAST = "8999"

REVENUE_ACCOUNT_RANGE = {"from": "3000", "to": "3999"}
OPERATING_COST_ACCOUNT_RANGE = {"from": "4000", "to": "7999"}

# The interest-income groups among the finansiella poster that a customer invoice line may book to (PH 246): 825x/826x
# (ränteintäkter från långfristiga fordringar, e.g. a loan to another company) and 831x/836x (ränteintäkter från
# omsättningstillgångar and from koncernföretag). The rest of class 8 stays out of invoices: dividends, results on
# securities, write-downs, exchange differences, interest costs, appropriations and tax are never invoiced.
_INTEREST_INCOME_ACCOUNT = compile_js_regex(r"^8(25|26|31|36)\d$")
_RESULT_ACCOUNT = compile_js_regex(r"^[3-8]\d{3}$")
_PREPAID_COST = compile_js_regex(r"^17[1-4]\d$")
_OTHER_PREPAID_COST = compile_js_regex(r"^179\d$")
_DEFERRED_REVENUE = compile_js_regex(r"^297\d$")


def is_bas_interest_income_account(account: str) -> bool:
  """BAS ränteintäkter: 825x, 826x, 831x and 836x."""
  return _INTEREST_INCOME_ACCOUNT.search(account) is not None


def is_bas_result_account(account: str) -> bool:
  """A resultatkonto, classes 3-8: what a manual periodisering dissolves into."""
  return _RESULT_ACCOUNT.search(account) is not None


def bas_deferral_direction(account: str) -> Literal["expense", "revenue"] | None:
  """The direction a line on a förutbetald (deferral) interim account is periodiserad in, or None when the account
  holds no deferral by its BAS 2026 name: 1710-1740 förutbetalda hyres-, leasing-, försäkrings- och räntekostnader and
  1790 Övriga förutbetalda kostnader och upplupna intäkter carry a förutbetald kostnad (expense); 2970-2979
  förutbetalda intäkter carry a förutbetald intäkt (revenue). Upplupna intäkter (1750, 1760, 1780), 1770 Tillgångar av
  kostnadsnatur and the upplupna kostnader (2910-2960, 2980, 2990-2999) answer None: a line there is no amount waiting
  to be released over months."""
  if _PREPAID_COST.search(account) is not None or _OTHER_PREPAID_COST.search(account) is not None:
    return "expense"
  if _DEFERRED_REVENUE.search(account) is not None:
    return "revenue"
  return None
