"""The skattekonto statement import's shapes (port of src/lib/import/skattekonto-file/types.ts). Its rows are not bank
transactions: they mirror skattekonto_transactions."""

from decimal import Decimal
from typing import Literal, TypedDict


class ParsedSkattekontoFileRow(TypedDict):
  transaktionsdatum: str
  transaktionstext: str
  # Skatteverket's sign: positive is a credit on the tax account.
  belopp: Decimal
  raw_line: str


class SkattekontoFileParseIssue(TypedDict):
  # 1-based line in the file, 0 for the whole file.
  row: int
  message: str
  severity: Literal["info", "warning", "error"]


class SkattekontoFileStats(TypedDict):
  total_rows: int
  parsed_rows: int
  skipped_rows: int
  # Dated rows skipped for an unreadable amount: money missing from the sum check.
  unreadable_amount_rows: int


class SkattekontoFileParseResult(TypedDict):
  variant: Literal["csv", "skv"]
  # From the modern export's header row; None on legacy files.
  company_name: str | None
  org_number: str | None
  rows: list[ParsedSkattekontoFileRow]
  date_from: str | None
  date_to: str | None
  # The "Ingående saldo" and "Utgående saldo" marker rows; None when the file has none.
  opening_saldo: Decimal | None
  closing_saldo: Decimal | None
  # Whether opening_saldo and the rows add up to closing_saldo; None when the file has no saldo markers.
  sum_valid: bool | None
  events_sum: Decimal | None
  sum_difference: Decimal | None
  issues: list[SkattekontoFileParseIssue]
  stats: SkattekontoFileStats
