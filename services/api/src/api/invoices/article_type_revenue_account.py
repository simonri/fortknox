"""src/lib/invoices/article-type-revenue-account.ts (invoicing.api.20, ported early by invoicing.delta.07): "Härleds
automatiskt" for an article row (crm#1661). The article type (tjänst/vara) picks the company's own service/goods sales
account for the line's VAT rate when the company keeps one.

BAS 2026 itself has no service/goods split for domestic sales: 3001-3003 are "Försäljning inom Sverige" per VAT rate and
stay the default. Many charts carry the common sub-accounts 3041-3043 (tjänster) and 3051-3053 (varor) on top. Those are
company accounts, so a line only books one when all of these hold:

- the line is an ordinary domestic sale at 25, 12 or 6 % (reverse charge, export, 0 % and momsfri lines keep theirs);
- the article still derives its account (no explicit revenue_account);
- the account is active in the company's chart;
- the momsdeklaration would count the account at exactly the line's rate (resolve_effective_vat_rate);
- the company itself books that kind of sale there: its ledger credits the account in the räkenskapsår of the invoice
  date or the one before. Having the account in the chart is not enough: most imported charts carry 3041-3053 unused.

Otherwise the line keeps revenue_account None and books the VAT-derived account.
"""

import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from api.accounts.bas_data.article_type_sales_accounts import ARTICLE_TYPE_SALES_ACCOUNTS
from api.bookkeeping.suggest_fiscal_period import scheduled_fiscal_year
from api.common.dates import add_months_iso
from api.money import to_double
from api.reports import vat_revenue_accounts

ARTICLE_TYPE_REVENUE_ACCOUNTS = ARTICLE_TYPE_SALES_ACCOUNTS
"""Per domestic taxed treatment: the rate and the tjänst and vara accounts."""

ARTICLE_TYPE_REVENUE_ACCOUNT_NUMBERS: tuple[str, ...] = tuple(a for entry in ARTICLE_TYPE_REVENUE_ACCOUNTS.values() for a in (entry["tjanst"], entry["vara"]))

_ACCOUNT_RATE = {a: to_double(entry["rate"]) for entry in ARTICLE_TYPE_REVENUE_ACCOUNTS.values() for a in (entry["tjanst"], entry["vara"])}
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


@dataclass(frozen=True, slots=True)
class ArticleDerivation:
  """The article's type and whether it still derives its account."""

  type: str | None
  derives: bool


def usable_article_type_accounts(rows: Iterable[Mapping[str, Any]]) -> set[str]:
  """usableArticleTypeAccounts: the accounts among `rows` (the company's ACTIVE chart rows for the type accounts) that the
  momsdeklaration counts at the rate the table assigns them."""
  usable: set[str] = set()
  for row in rows:
    expected = _ACCOUNT_RATE.get(row["account_number"])
    if expected is None:
      continue
    rate = vat_revenue_accounts.resolve_effective_vat_rate(row)
    if rate is not None and abs(rate - expected) < 1e-9:
      usable.add(row["account_number"])
  return usable


def article_type_history_window(invoice_date: str, fiscal_year_start_month: Any) -> dict[str, str] | None:
  """articleTypeHistoryWindow: the span of the company's own ledger that says whether it books a kind of sale on a
  tjänst/vara account: the räkenskapsår holding the invoice date and the one before it, on the company's start month
  (January when unknown). None for a date that is not YYYY-MM-DD, so nothing derives."""
  if not _ISO_DATE.fullmatch(invoice_date):
    return None
  start_month = fiscal_year_start_month
  month = start_month if isinstance(start_month, int) and not isinstance(start_month, bool) and 1 <= start_month <= 12 else 1
  current = scheduled_fiscal_year(invoice_date, month)
  return {"from": add_months_iso(current["start"], -12), "to": current["end"]}


def accounts_with_booked_sales(rows: Iterable[Mapping[str, Any]]) -> set[str]:
  """accountsWithBookedSales: those among `rows` (ledger_account_days for the window) with a credit. A credit is a sale
  even when a storno or a resultatavslut later debits the account back to zero."""
  return {row["account_number"] for row in rows if row["credit"] is not None and to_double(row["credit"]) > 0}


def _frozen_for_another_rate(requested: str, treatment: str) -> bool:
  """A requested account that is itself a type account for ANOTHER rate was frozen before the line's VAT rate changed, so
  it is re-derived instead of kept."""
  requested_rate = _ACCOUNT_RATE.get(requested)
  entry = ARTICLE_TYPE_REVENUE_ACCOUNTS.get(treatment)
  return requested_rate is not None and (entry is None or requested_rate != to_double(entry["rate"]))


def article_type_candidate_account(*, requested: str | None, treatment: str, article: ArticleDerivation | None) -> str | None:
  """articleTypeCandidateAccount: the tjänst/vara account a line would take if the company may use it, or None when the
  line keeps what it was sent or has no such account."""
  if article is None or not article.derives or not article.type:
    return None
  if requested is not None and not _frozen_for_another_rate(requested, treatment):
    return None
  entry = ARTICLE_TYPE_REVENUE_ACCOUNTS.get(treatment)
  if entry is None:
    return None
  return entry["tjanst"] if article.type == "tjanst" else entry["vara"]


def derive_article_type_revenue_account(*, requested: str | None, treatment: str, article: ArticleDerivation | None, usable: Collection[str]) -> str | None:
  """deriveArticleTypeRevenueAccount: the revenue_account a line stores. `requested` is what the caller sent (None:
  derive); `usable` the company's type accounts that pass every condition above. A requested type account for another
  rate is re-derived for the current one (or None); any other requested account is kept."""
  if article is None or not article.derives or not article.type:
    return requested
  if requested is not None and not _frozen_for_another_rate(requested, treatment):
    return requested
  target = article_type_candidate_account(requested=requested, treatment=treatment, article=article)
  return target if target is not None and target in usable else None
