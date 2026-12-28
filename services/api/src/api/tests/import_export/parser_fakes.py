"""Stand-ins for the file parsers later import_export chunks port (docs/port/manifest/stubs/import_export.csv): three banks'
CSV columns and two redirect detectors, enough for the parse route's tests. Each is installed only while the real
one is still a stub, so the tests move onto the real parsers by themselves."""

from decimal import Decimal
from functools import partial

import pytest
from api.sie.bank_file import endpoints, formats
from api.sie.bank_file.columns import empty_parse_result, header_like_cells, normalize_header, sniff_delimiter, split_cells
from api.sie.bank_file.types import BankFileFormat, BankFileFormatId, BankFileParseResult, ExpectedColumns
from api.tests.ledger.owner_fakes import fake_if_stubbed

# id -> (name, a column only this bank has, date columns, text columns)
_BANKS: dict[BankFileFormatId, tuple[str, str, list[str], list[str]]] = {
  "swedbank": ("Swedbank", "Radnr", ["Bokfdag"], ["Referens"]),
  "lansforsakringar": ("Länsförsäkringar", "Meddelande", ["Bokföringsdag", "Bokföringsdatum", "Transaktionsdatum", "Datum"], ["Meddelande"]),
  "seb": ("SEB", "Verifikationsnummer", ["Bokföringsdag"], ["Text"]),
}


def _header(content: str) -> list[str]:
  return [normalize_header(cell) for cell in header_like_cells(content)]


def _parse(format_id: BankFileFormatId, content: str) -> BankFileParseResult:
  name, _, dates, texts = _BANKS[format_id]
  header = _header(content)

  def column(names: list[str]) -> int | None:
    return next((header.index(normalize_header(n)) for n in names if normalize_header(n) in header), None)

  date, amount, text = column(dates), column(["Belopp"]), column(texts)
  if date is None or amount is None or text is None:
    expected: ExpectedColumns = {"date": dates, "amount": ["Belopp"], "optional": texts}
    return empty_parse_result(
      format_id, name, {"row": 0, "message": "Inga kolumner", "severity": "error"}, {"found": header_like_cells(content), "expected": expected}
    )

  rows = [split_cells(line, sniff_delimiter(line)) for line in content.split("\n") if line]
  start = next(i for i, row in enumerate(rows) if [normalize_header(cell) for cell in row] == header) + 1
  result = empty_parse_result(format_id, name, {"row": 0, "message": "", "severity": "info"})
  for row in rows[start:]:
    result["transactions"].append(
      {"date": row[date], "description": row[text], "amount": Decimal(row[amount].replace(",", ".")), "currency": "SEK", "raw_line": ""}
    )
  if format_id == "swedbank":
    result["account"] = {"iban": None, "clearing": rows[start][1], "account_number": rows[start][2]}
  return result


_FORMATS = tuple(
  BankFileFormat(
    id=i,
    name=bank[0],
    description="",
    file_extensions=(".csv",),
    detect=lambda content, _f, own=bank[1]: normalize_header(own) in _header(content),
    parse=partial(_parse, i),
  )
  for i, bank in _BANKS.items()
)


def _is_stub(bank_format: BankFileFormat) -> bool:
  return "PortStub" in bank_format.detect.__code__.co_names


def leave_stubs_out(monkeypatch: pytest.MonkeyPatch) -> None:
  """Detection runs through the ported formats only, instead of raising at the first stub."""
  monkeypatch.setattr(formats, "FORMATS", tuple(f for f in formats.FORMATS if not _is_stub(f)))


def install(monkeypatch: pytest.MonkeyPatch) -> None:
  fakes = {f.id: f for f in _FORMATS}
  registry = (fakes.get(f.id) if _is_stub(f) else f for f in formats.FORMATS)
  monkeypatch.setattr(formats, "FORMATS", tuple(f for f in registry if f is not None))
  fake_if_stubbed(monkeypatch, endpoints, "detect_bg_max", lambda content: content.startswith("01BGMAX"))
  fake_if_stubbed(monkeypatch, endpoints, "detect_camt054", lambda content: "<BkToCstmrDbtCdtNtfctn>" in content)
