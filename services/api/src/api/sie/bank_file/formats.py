"""Bank file format registry (src/lib/import/bank-file/formats.ts): which parsers exist and how a file is matched to one.
Stubs (PLAN 4.10): the fifteen formats and their detection order are ported by import_export.api.06, api.07 and api.18."""

from api.common.port_stub import PortStub
from api.sie.bank_file.types import BankFileFormat, BankFileFormatId


def get_format(format_id: BankFileFormatId) -> BankFileFormat | None:
  """getFormat: a format by its id."""
  raise PortStub("src/lib/import/bank-file/formats.ts:getFormat")


def get_all_formats() -> tuple[BankFileFormat, ...]:
  """getAllFormats: every format, in detection order (camt.053 first, generic CSV last)."""
  raise PortStub("src/lib/import/bank-file/formats.ts:getAllFormats")


def detect_file_format(content: str, filename: str) -> BankFileFormat | None:
  """detectFileFormat: the first format whose detect() matches, or None."""
  raise PortStub("src/lib/import/bank-file/formats.ts:detectFileFormat")
