"""Bank file format registry (port of src/lib/import/bank-file/formats.ts): which parsers exist and how a file is matched
to one. The formats still to be ported are stubs (PLAN 4.10) that name themselves and raise when a file reaches them."""

from api.common.port_stub import PortStub
from api.sie.bank_file.formats.camt053 import CAMT053_FORMAT
from api.sie.bank_file.types import BankFileFormat, BankFileFormatId, BankFileParseResult


def _stub(format_id: BankFileFormatId, name: str, description: str, file_extensions: tuple[str, ...], source: str) -> BankFileFormat:
  def detect(_content: str, _filename: str) -> bool:
    raise PortStub(f"src/lib/import/bank-file/formats/{source}")

  def parse(_content: str) -> BankFileParseResult:
    raise PortStub(f"src/lib/import/bank-file/formats/{source}")

  return BankFileFormat(id=format_id, name=name, description=description, file_extensions=file_extensions, detect=detect, parse=parse)


_CSV = (".csv", ".txt")

# In detection order: camt.053 first (XML is unambiguous), then the banks' own, new ones last before generic CSV, which
# never detects itself. One exception: Mynt goes ahead of Länsförsäkringar. Its header names seven columns no bank file has,
# while Länsförsäkringar also claims a file with no header it knows when a leading row holds two dates and an amount in the
# fifth column, which a Mynt row with a purchase in another currency does.
FORMATS: tuple[BankFileFormat, ...] = (
  CAMT053_FORMAT,
  _stub("nordea", "Nordea", "Nordea CSV (Datum, Transaktion, Kategori, Belopp, Saldo)", _CSV, "nordea.ts:nordeaFormat"),
  _stub(
    "nordea_business", "Nordea Företag", "Nordea Företag CSV (semicolon-delimited business banking export)", _CSV, "nordea-business.ts:nordeaBusinessFormat"
  ),
  _stub("seb", "SEB", "SEB CSV (semicolon-delimited)", _CSV, "seb.ts:sebFormat"),
  _stub("swedbank", "Swedbank", "Swedbank CSV (comma-delimited, period decimal)", _CSV, "swedbank.ts:swedbankFormat"),
  _stub(
    "handelsbanken",
    "Handelsbanken",
    "Handelsbanken CSV or Excel export (Swedish or English headers)",
    (*_CSV, ".xlsx"),
    "handelsbanken.ts:handelsbankenFormat",
  ),
  _stub("mynt", "Mynt", "Mynt card export, CSV or Excel (Bokföring & Export report)", (".csv", ".xls", ".xlsx"), "mynt.ts:myntFormat"),
  _stub(
    "lansforsakringar",
    "Länsförsäkringar",
    "Länsförsäkringar CSV or Excel kontoutdrag (header by column name, or header-less rows)",
    (*_CSV, ".xls", ".xlsx"),
    "lansforsakringar.ts:lansforsakringarFormat",
  ),
  _stub("ica_banken", "ICA Banken", "ICA Banken CSV (semicolon-delimited, metadata rows before header)", _CSV, "ica-banken.ts:icaBankenFormat"),
  _stub("skandia", "Skandia", "Skandia CSV (semicolon-delimited)", _CSV, "skandia.ts:skandiaFormat"),
  _stub("lunar", "Lunar", "Lunar CSV (comma-delimited, English or Swedish headers)", _CSV, "lunar.ts:lunarFormat"),
  _stub("northmill", "Northmill", "Northmill kontoutdrag (CSV med metadata-rader och Unicode-minus)", _CSV, "northmill.ts:northmillFormat"),
  _stub("wise", "Wise", "Wise (TransferWise) transaction history CSV, multi-currency", (".csv",), "wise.ts:wiseFormat"),
  _stub("wise_statement", "Wise balance statement", "Wise per-currency balance statement CSV", (".csv",), "wise-statement.ts:wiseStatementFormat"),
  _stub("generic_csv", "CSV (manuell mappning)", "Generisk CSV-fil med manuell kolumnmappning", _CSV, "generic-csv.ts:genericCSVFormat"),
)


def get_format(format_id: BankFileFormatId) -> BankFileFormat | None:
  return next((f for f in FORMATS if f.id == format_id), None)


def get_all_formats() -> tuple[BankFileFormat, ...]:
  return FORMATS


def detect_file_format(content: str, filename: str) -> BankFileFormat | None:
  """detectFileFormat: the first format that claims the file by its content and name, or None."""
  return next((f for f in FORMATS if f.detect(content, filename)), None)
