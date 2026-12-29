"""What an opening balance file is read into (port of src/lib/import/opening-balance/types.ts)."""

from decimal import Decimal
from typing import Literal, NotRequired, TypedDict

from api.sie.notices import ImportNotice

type BalanceColumnLayout = Literal["net", "debit_credit"]


class DetectedColumns(TypedDict):
  """Column indexes: `balance_col` for the net layout, `debit_col` and `credit_col` for the other."""

  account_number_col: int
  account_name_col: int | None
  layout: BalanceColumnLayout
  balance_col: int | None
  debit_col: int | None
  credit_col: int | None
  confidence: float


class ParsedOpeningBalanceRow(TypedDict):
  row_index: int
  account_number: str
  account_name: str
  debit_amount: Decimal
  credit_amount: Decimal
  is_valid: bool
  validation_errors: list[str]
  # The BAS account's name, when the number is one.
  bas_match: str | None


class OpeningBalanceParseResult(TypedDict):
  filename: str
  sheet_name: str
  total_rows: int
  detected_columns: DetectedColumns
  headers: list[str]
  preview_rows: list[list[str]]
  rows: list[ParsedOpeningBalanceRow]
  total_debit: Decimal
  total_credit: Decimal
  is_balanced: bool
  warnings: list[str]
  # The structured twins of `warnings`.
  notices: NotRequired[list[ImportNotice]]
  # The bank format a file without account rows matches: most likely a bank statement in the wrong importer.
  detected_bank_format: str | None
