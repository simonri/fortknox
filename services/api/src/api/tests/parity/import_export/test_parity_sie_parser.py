"""The SIE parser and the preview's validation against Accounted's, on files with damage strewn in
(docs/port/tools/parity/record_import_export_sie_parser.py)."""

from datetime import date
from decimal import Decimal
from typing import Any

from api.sie.file_validation import validate_sie_file
from api.sie.parser import parse_sie_file


def _plain(value: Any) -> Any:
  """As the recording has it: a day as text, every number as a Decimal and an unread year index as null."""
  if isinstance(value, dict):
    return {key: _plain(item) for key, item in value.items()}
  if isinstance(value, list):
    return [_plain(item) for item in value]
  if isinstance(value, date):
    return value.isoformat()
  return Decimal(repr(value)) if isinstance(value, float) else value


def _read(content: str, import_opening_balances: bool) -> dict[str, Any]:
  parsed = parse_sie_file(content)
  validation = validate_sie_file(parsed, import_opening_balances=import_opening_balances)
  errors = [error.replace("Fortknox bokför bara", "Accounted bokför bara") for error in validation["errors"]]
  return _plain({"parsed": parsed, "validation": {**validation, "errors": errors}})


def test_reads_and_judges_a_file_as_accounted_does(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(_read, parity_fixture("import_export/sie_parser.expected.json.gz"), signed_zero=False)
