"""The article register import's shapes (port of src/lib/import/articles/types.ts). Rows are the JSON objects the review
step gets and sends back, with money as Decimal until the route answers."""

from decimal import Decimal
from typing import Literal, TypedDict

from api.sie.article_import_types import ARTICLE_MATCH_MAX_BYTES, ARTICLE_MATCH_MAX_ROWS
from api.sie.notices import ImportNotice

__all__ = [
  "ARTICLE_MATCH_MAX_BYTES",
  "ARTICLE_MATCH_MAX_ROWS",
  "ArticleDuplicateMatch",
  "ArticleImportError",
  "DetectedArticleColumns",
  "ParsedArticleRow",
  "ParsedArticlesFile",
]


class DetectedArticleColumns(TypedDict):
  name_col: int
  article_number_col: int | None
  name_en_col: int | None
  type_col: int | None
  unit_col: int | None
  price_col: int | None
  currency_col: int | None
  vat_rate_col: int | None
  revenue_account_col: int | None
  cost_price_col: int | None
  ean_col: int | None
  housework_type_col: int | None
  notes_col: int | None
  confidence: float


class ParsedArticleRow(TypedDict):
  row_index: int
  name: str
  name_en: str | None
  article_number: str | None
  type: Literal["vara", "tjanst"]
  unit: str
  # Always excluding VAT.
  price_excl_vat: Decimal
  # None when the file has no currency for the row (imports as SEK).
  currency: str | None
  # One of 0, 6, 12 and 25.
  vat_rate: int
  # The rate was snapped or defaulted: the review step asks the person to check it.
  vat_rate_adjusted: bool
  revenue_account: str | None
  cost_price: Decimal | None
  ean: str | None
  housework_type: str | None
  notes: str | None
  is_valid: bool
  validation_errors: list[str]


class ParsedArticlesFile(TypedDict):
  filename: str
  sheet_name: str
  total_rows: int
  detected_columns: DetectedArticleColumns
  headers: list[str]
  preview_rows: list[list[str]]
  rows: list[ParsedArticleRow]
  warnings: list[str]
  notices: list[ImportNotice]


class ArticleDuplicateMatch(TypedDict):
  article_id: str
  matched_by: Literal["article_number", "name"]
  existing_name: str


class ArticleImportError(TypedDict):
  row_index: int
  name: str
  reason: str
