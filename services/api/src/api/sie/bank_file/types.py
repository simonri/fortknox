"""Bank file import types (port of src/lib/import/bank-file/types.ts). The rows and results are the JSON the parse route
answers and the wizard sends back, so they are dicts with Accounted's keys; money is Decimal."""

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, NotRequired, TypedDict


class ParsedBankTransaction(TypedDict):
  date: str  # YYYY-MM-DD
  description: str
  amount: Decimal  # Positive = income, negative = expense
  currency: str
  balance: NotRequired[Decimal | None]
  reference: NotRequired[str | None]  # OCR number, Bankgiro reference
  counterparty: NotRequired[str | None]
  raw_line: NotRequired[str]  # Original CSV line for debugging
  # What the file says beyond the booking date; camt.053 carries these.
  value_date: NotRequired[str | None]
  end_to_end_id: NotRequired[str | None]
  provider_transaction_id: NotRequired[str | None]  # The bank's own id for the entry
  counterparty_iban: NotRequired[str | None]
  bank_transaction_code: NotRequired[str | None]  # ISO 20022 domain-family-subfamily, e.g. PMNT-RCDT-ESCT


class BankFileAccountIdentity(TypedDict):
  """The statement's own bank account, as the file states it (crm#1204)."""

  iban: str | None  # Normalized (no spaces, upper case)
  clearing: str | None  # As printed, when the file gives it in its own column
  account_number: str | None  # As printed; may lead with the clearing number


type BankFileFormatId = Literal[
  "nordea",
  "nordea_business",
  "seb",
  "swedbank",
  "handelsbanken",
  "lansforsakringar",
  "ica_banken",
  "skandia",
  "lunar",
  "northmill",
  "wise",
  "wise_statement",
  "mynt",
  "generic_csv",
  "camt053",
]


class BankFileParseIssue(TypedDict):
  row: int
  message: str
  severity: Literal["info", "warning", "error"]


class ExpectedColumns(TypedDict):
  """The columns a format reads: the date and amount it needs, the rest it uses when present."""

  date: list[str]
  amount: list[str]
  optional: list[str]


class UnrecognizedColumns(TypedDict):
  """What a file's columns were against what the format reads (BANK_FILE_COLUMNS_UNRECOGNIZED)."""

  found: list[str]
  expected: ExpectedColumns


class BankFileParseStats(TypedDict):
  total_rows: int
  parsed_rows: int
  skipped_rows: int
  total_income: Decimal | int
  total_expenses: Decimal | int


class BankFileParseResult(TypedDict):
  format: BankFileFormatId
  format_name: str
  transactions: list[ParsedBankTransaction]
  # Absent or None when the format does not say, or the file holds rows of more than one account.
  account: NotRequired[BankFileAccountIdentity | None]
  date_from: str | None
  date_to: str | None
  issues: list[BankFileParseIssue]
  # Set when the format found no column it could read; the parse routes answer it with BANK_FILE_COLUMNS_UNRECOGNIZED.
  unrecognized_columns: NotRequired[UnrecognizedColumns]
  stats: BankFileParseStats


class BankFileDuplicateInfo(TypedDict):
  duplicate_row_indexes: list[int]  # Indexes into the parsed transactions, ascending
  duplicate_count: int


@dataclass(frozen=True, slots=True)
class BankFileFormat:
  id: BankFileFormatId
  name: str
  description: str
  file_extensions: tuple[str, ...]
  detect: Callable[[str, str], bool]
  parse: Callable[[str], BankFileParseResult]


class GenericCSVColumnMapping(TypedDict):
  date: int
  description: int
  amount: int
  reference: NotRequired[int]
  counterparty: NotRequired[int]
  balance: NotRequired[int]
  delimiter: str
  # The mark a person chose. None: nobody did, and the file itself must settle it.
  decimal_separator: Literal[",", "."] | None
  skip_rows: int
  date_format: str
