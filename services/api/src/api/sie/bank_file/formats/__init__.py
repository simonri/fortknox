"""Bank file format registry (port of src/lib/import/bank-file/formats.ts): which parsers exist and how a file is matched
to one. The formats still to be ported are stubs (PLAN 4.10) that name themselves and raise when a file reaches them."""

from api.common.port_stub import PortStub
from api.sie.bank_file.formats.camt053 import CAMT053_FORMAT
from api.sie.bank_file.formats.generic_csv import GENERIC_CSV_FORMAT
from api.sie.bank_file.formats.handelsbanken import HANDELSBANKEN_FORMAT
from api.sie.bank_file.formats.ica_banken import ICA_BANKEN_FORMAT
from api.sie.bank_file.formats.lansforsakringar import LANSFORSAKRINGAR_FORMAT
from api.sie.bank_file.formats.lunar import LUNAR_FORMAT
from api.sie.bank_file.formats.nordea import NORDEA_FORMAT
from api.sie.bank_file.formats.nordea_business import NORDEA_BUSINESS_FORMAT
from api.sie.bank_file.formats.northmill import NORTHMILL_FORMAT
from api.sie.bank_file.formats.seb import SEB_FORMAT
from api.sie.bank_file.formats.skandia import SKANDIA_FORMAT
from api.sie.bank_file.formats.swedbank import SWEDBANK_FORMAT
from api.sie.bank_file.types import BankFileFormat, BankFileFormatId, BankFileParseResult


def _stub(format_id: BankFileFormatId, name: str, description: str, file_extensions: tuple[str, ...], source: str) -> BankFileFormat:
  def detect(_content: str, _filename: str) -> bool:
    raise PortStub(f"src/lib/import/bank-file/formats/{source}")

  def parse(_content: str) -> BankFileParseResult:
    raise PortStub(f"src/lib/import/bank-file/formats/{source}")

  return BankFileFormat(id=format_id, name=name, description=description, file_extensions=file_extensions, detect=detect, parse=parse)


# In detection order: camt.053 first (XML is unambiguous), then the banks' own, new ones last before generic CSV, which
# never detects itself. One exception: Mynt goes ahead of Länsförsäkringar. Its header names seven columns no bank file has,
# while Länsförsäkringar also claims a file with no header it knows when a leading row holds two dates and an amount in the
# fifth column, which a Mynt row with a purchase in another currency does.
FORMATS: tuple[BankFileFormat, ...] = (
  CAMT053_FORMAT,
  NORDEA_FORMAT,
  NORDEA_BUSINESS_FORMAT,
  SEB_FORMAT,
  SWEDBANK_FORMAT,
  HANDELSBANKEN_FORMAT,
  _stub("mynt", "Mynt", "Mynt card export, CSV or Excel (Bokföring & Export report)", (".csv", ".xls", ".xlsx"), "mynt.ts:myntFormat"),
  LANSFORSAKRINGAR_FORMAT,
  ICA_BANKEN_FORMAT,
  SKANDIA_FORMAT,
  LUNAR_FORMAT,
  NORTHMILL_FORMAT,
  _stub("wise", "Wise", "Wise (TransferWise) transaction history CSV, multi-currency", (".csv",), "wise.ts:wiseFormat"),
  _stub("wise_statement", "Wise balance statement", "Wise per-currency balance statement CSV", (".csv",), "wise-statement.ts:wiseStatementFormat"),
  GENERIC_CSV_FORMAT,
)


def get_format(format_id: BankFileFormatId) -> BankFileFormat | None:
  return next((f for f in FORMATS if f.id == format_id), None)


def get_all_formats() -> tuple[BankFileFormat, ...]:
  return FORMATS


def detect_file_format(content: str, filename: str) -> BankFileFormat | None:
  """detectFileFormat: the first format that claims the file by its content and name, or None."""
  return next((f for f in FORMATS if f.detect(content, filename)), None)
