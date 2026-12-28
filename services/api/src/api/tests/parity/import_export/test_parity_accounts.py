"""The accounts an SIE import maps to and creates against Accounted's
(docs/port/tools/parity/record_import_export_accounts.py)."""

from decimal import Decimal
from typing import Any

from api.reports.full_archive_export import ARCHIVE_OVERHEAD_BYTES
from api.reports.service import UTF8_BOM
from api.sie.account_mapper import suggest_mappings
from api.sie.account_sync import build_sie_account_rows


def _stated(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """A confidence and a VAT rate are JSON numbers here, floats and no money."""
  return [{key: Decimal(str(value)) if isinstance(value, float) else value for key, value in row.items()} for row in rows]


def test_build_sie_account_rows(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(lambda *args: _stated(build_sie_account_rows(*args)), parity_fixture("import_export/build_sie_account_rows.expected.json.gz"))


def test_suggest_mappings(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(lambda *args: _stated(suggest_mappings(*args)), parity_fixture("import_export/suggest_mappings.expected.json.gz"))


def test_report_values(parity_fixture: Any) -> None:
  """reports' own, spelled out in its package until it lands (RULINGS 1)."""
  [case] = parity_fixture("import_export/report_values.expected.json.gz").cases
  assert case.result == {"ARCHIVE_OVERHEAD_BYTES": ARCHIVE_OVERHEAD_BYTES, "UTF8_BOM": UTF8_BOM}
