"""The Swedish service/goods split of domestic sales per VAT rate that many charts carry under BAS group 30 (port of
src/lib/bookkeeping/bas-data/article-type-sales-accounts.ts, ledger.api.09; crm#1661): 3041-3043 tjänster and
3051-3053 varor at 25, 12 and 6 %. These are common company sub-accounts, not BAS 2026 reference accounts (the
reference has 3001-3003 per rate only), so nothing here is ever activated or posted on its own: see
lib/invoices/article-type-revenue-account.ts for when a line may use one.
"""

from decimal import Decimal
from types import MappingProxyType
from typing import TypedDict


class ArticleTypeSalesAccounts(TypedDict):
  rate: Decimal
  tjanst: str
  vara: str


ARTICLE_TYPE_SALES_ACCOUNTS: MappingProxyType[str, ArticleTypeSalesAccounts] = MappingProxyType(
  {
    "standard_25": {"rate": Decimal("0.25"), "tjanst": "3041", "vara": "3051"},
    "reduced_12": {"rate": Decimal("0.12"), "tjanst": "3042", "vara": "3052"},
    "reduced_6": {"rate": Decimal("0.06"), "tjanst": "3043", "vara": "3053"},
  }
)
