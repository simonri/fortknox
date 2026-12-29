"""Bank file parser: the entry point (port of src/lib/import/bank-file/parser.ts). Auto-detects the bank's format, or
parses as the one chosen, to normalized transactions; derives the rows' stable external ids and the file's hash."""

import hashlib
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from api.common.js_error import js_slice
from api.common.js_json import js_number
from api.common.shared_types import RawTransaction
from api.sie.bank_file import formats
from api.sie.bank_file.columns import header_like_cells
from api.sie.bank_file.types import BankFileFormatId, BankFileParseIssue, BankFileParseResult, ParsedBankTransaction


def _unparsed(format_id: BankFileFormatId, message: str) -> BankFileParseResult:
  return {
    "format": format_id,
    "format_name": "Unknown",
    "transactions": [],
    "date_from": None,
    "date_to": None,
    "issues": [{"row": 0, "message": message, "severity": "error"}],
    "stats": {"total_rows": 0, "parsed_rows": 0, "skipped_rows": 0, "total_income": 0, "total_expenses": 0},
  }


def _parse_as(content: str, filename: str, format_id: BankFileFormatId) -> BankFileParseResult:
  chosen = formats.get_format(format_id)
  if chosen is None:
    return _unparsed(format_id, f"Okänt format: {format_id}")

  explicit = chosen.parse(content)
  # A working explicit parse is never overridden. generic_csv is the manual column-mapping escape hatch: its default
  # mapping legitimately parses 0 rows before the user maps columns.
  if explicit["transactions"] or format_id == "generic_csv":
    return explicit

  # The explicit choice parsed nothing: a chosen bank is never worse than "Automatisk identifiering".
  detected = formats.detect_file_format(content, filename)
  if detected is not None and detected.id != format_id:
    result = detected.parse(content)
    if result["transactions"]:
      note: BankFileParseIssue = {
        "row": 0,
        "message": f"Filen matchade inte det valda formatet ({chosen.name}) och tolkades istället som {detected.name}.",
        "severity": "info",
      }
      return {**result, "issues": [note, *result["issues"]]}
  return explicit


def parse_bank_file(content: str, filename: str, format_id: BankFileFormatId | None = None) -> BankFileParseResult:
  """parseBankFile: the decoded file parsed with an explicit format, or the detected one."""
  if format_id:
    return _parse_as(content, filename, format_id)

  detected = formats.detect_file_format(content, filename)
  if detected is not None:
    return detected.parse(content)

  # Say what is supported and name the columns the file has (its most header-like row); the raw first line only when it
  # has none (crm#1160).
  csv_formats = [f.name for f in formats.get_all_formats() if f.id not in ("generic_csv", "camt053")]
  found = header_like_cells(content)
  first_line = js_slice(content.split("\n")[0], 80)
  seen = f"Kolumner i filen: {', '.join(found)}." if found else f'Första raden: "{first_line}".'
  return _unparsed(
    "generic_csv",
    f"Kunde inte identifiera bankformatet. Stödda format: CSV- och Excel-exporter från {', '.join(csv_formats)} samt kontoutdrag i ISO 20022 "
    + f"camt.053 (XML, oavsett filändelse). {seen} En bankfil behöver minst en datumkolumn och en beloppskolumn. "
    + 'Välj bank manuellt eller använd "Annan CSV".',
  )


def unread_rows(result: BankFileParseResult) -> list[BankFileParseIssue]:
  """unreadRows: the rows the parser could not read, each a warning on its own row. A lost bank row is a hole in the
  books, so a door that imports the rest says which. A row left out on purpose (pending, preliminary) is no warning."""
  return [issue for issue in result["issues"] if issue["severity"] == "warning" and issue["row"] > 0]


def _js_text(value: Any) -> str:
  """`${value}` of a row's field."""
  if value is None:
    return "null"
  if isinstance(value, Decimal):
    return js_number(float(value))
  return js_number(value) if isinstance(value, int | float) else str(value)


def generate_external_id(tx: ParsedBankTransaction | Mapping[str, Any], format_id: BankFileFormatId | str, row_index: int) -> str:
  """generateExternalId: a stable external_id. camt.053 uses the entry reference and Wise the transfer id (both in
  raw_line), so a statement imported again collides exactly; CSV rows hash format, date, description, amount and row
  index, so two identical transactions on one day keep apart."""
  raw_line = tx.get("raw_line")
  if format_id == "camt053" and raw_line and not raw_line.startswith("camt053_entry_"):
    return f"camt053_{raw_line}"
  if format_id in ("wise", "wise_statement") and raw_line:
    return f"wise_{raw_line}"
  # A row posted without one of them hashes the text "undefined", as the template string did.
  date, description, amount = (_js_text(tx[key]) if key in tx else "undefined" for key in ("date", "description", "amount"))
  composite = f"{format_id}|{date}|{description}|{amount}|{row_index}"
  return f"{format_id}_{generate_file_hash(composite)[:16]}"


def import_source(format_id: BankFileFormatId | str) -> str:
  """The channel tag of a file's rows. Load-bearing: is_imported_transaction reads it to keep imported rows ignore-only,
  and ingest's cross-channel and hand-entered dedup mirrors are gated on the batch being an import feed."""
  return "camt053" if format_id == "camt053" else f"csv_{format_id}"


def to_raw_transaction(tx: ParsedBankTransaction | Mapping[str, Any], format_id: BankFileFormatId | str, row_index: int) -> RawTransaction:
  """toRawTransaction: a parsed file row as the ingest contract takes it, the one mapping for the dashboard and v1."""
  return {
    "external_id": generate_external_id(tx, format_id, row_index),
    "date": tx.get("date"),
    "description": tx.get("description"),
    "amount": tx.get("amount"),
    "currency": tx.get("currency") or "SEK",
    "reference": tx.get("reference") or None,
    "merchant_name": tx.get("counterparty") or None,
    "import_source": import_source(format_id),
    "value_date": tx.get("value_date") or None,
    "end_to_end_id": tx.get("end_to_end_id") or None,
    "provider_transaction_id": tx.get("provider_transaction_id") or None,
    "counterparty_iban": tx.get("counterparty_iban") or None,
    "bank_transaction_code": tx.get("bank_transaction_code") or None,
    "balance_after": tx.get("balance"),
  }


def generate_file_hash(content: str) -> str:
  """generateFileHash: the same file uploaded twice has the same hash (a lone surrogate hashes as U+FFFD, as Node)."""
  return hashlib.sha256(content.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace").encode()).hexdigest()
