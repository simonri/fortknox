"""src/lib/reports/full-archive-export.ts's table contract against Node (fixture from
docs/port/tools/parity/record_reports_archive.py): MASTER_DATA_DUMP_TABLES, ARCHIVE_COVERED_ELSEWHERE_TABLES and
ARCHIVE_EXCLUDED_TABLES, which platform stubs as typed values in api.reports.full_archive_export (RULINGS 2026-11-15
#1) for the coverage guards in tests/integrity/test_pg_full_archive_coverage.py. Order is compared too."""

from typing import Any

from api.reports.full_archive_export import ARCHIVE_COVERED_ELSEWHERE_TABLES, ARCHIVE_EXCLUDED_TABLES, MASTER_DATA_DUMP_TABLES, MasterDataTableSpec


def _ts_spec(t: MasterDataTableSpec) -> dict[str, Any]:
  """The TS object literal: optional keys absent when unset, camelCase names."""
  out: dict[str, Any] = {"name": t.name, "file": t.file}
  if t.order_by is not None:
    out["orderBy"] = t.order_by
  if t.page_key is not None:
    out["pageKey"] = t.page_key
  if t.via is not None:
    out["via"] = {"parent": t.via.parent, "fk": t.via.fk}
  if t.columns is not None:
    out["columns"] = t.columns
  if t.denormalize is not None:
    out["denormalize"] = {"prefix": t.denormalize.prefix, "columns": list(t.denormalize.columns)}
  return out


def test_full_archive_contract_matches_ts(parity_fixture) -> None:
  expected = parity_fixture("platform/full_archive_contract.expected.json.gz").cases[0].result
  ported = {
    "MASTER_DATA_DUMP_TABLES": [_ts_spec(t) for t in MASTER_DATA_DUMP_TABLES],
    "ARCHIVE_COVERED_ELSEWHERE_TABLES": [list(entry) for entry in ARCHIVE_COVERED_ELSEWHERE_TABLES.items()],
    "ARCHIVE_EXCLUDED_TABLES": [list(entry) for entry in ARCHIVE_EXCLUDED_TABLES.items()],
  }
  assert ported == expected
