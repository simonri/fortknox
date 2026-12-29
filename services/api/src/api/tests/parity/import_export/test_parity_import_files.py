"""The import file parsers against Accounted's (docs/port/tools/parity/record_import_export_files.py)."""

from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
from api.sie.bank_file.date_utils import normalize_date
from api.sie.skattekonto_file.parser import detect_skattekonto_file, parse_skattekonto_file
from api.sie.suppliers.parser import parse_suppliers_file


def _suppliers(text: str) -> Any:
  parsed = parse_suppliers_file(text.encode(), "leverantorer.csv")
  # The confidence is a score, so the port keeps it a float; the parity check compares decimals.
  columns = parsed["detected_columns"]
  return {**parsed, "detected_columns": {**columns, "confidence": Decimal(str(columns["confidence"]))}}


@pytest.mark.parametrize(
  ("port", "fixture"),
  [
    (normalize_date, "normalize_date"),
    (detect_skattekonto_file, "detect_skattekonto_file"),
    (parse_skattekonto_file, "parse_skattekonto_file"),
    (_suppliers, "parse_suppliers_csv"),
  ],
)
def test_reads_files_as_accounted_does(port: Callable[..., Any], fixture: str, parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(port, parity_fixture(f"import_export/{fixture}.expected.json.gz"))
