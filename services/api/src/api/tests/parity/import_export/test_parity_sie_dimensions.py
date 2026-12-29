"""The dimensions an SIE file mentions against Accounted's (docs/port/tools/parity/record_import_export_sie_dimensions.py).
Accounted's parser read the files, so what it read is in the fixture."""

from typing import Any

from api.reports.sie_export import SIE_RESERVED_DIMENSIONS
from api.sie.dimensions import collect_sie_dimension_usage


def test_collect_sie_dimension_usage(parity_fixture: Any) -> None:
  cases = parity_fixture("import_export/collect_sie_dimension_usage.expected.json.gz").cases
  assert any(case.result["invalidCodes"] for case in cases)
  for case in cases:
    usage = collect_sie_dimension_usage(case.result["parsed"])
    assert {
      "parsed": case.result["parsed"],
      "dims": [[number, dim.name, dim.parent] for number, dim in usage.dims.items()],
      "values": [[value.sie_dim_no, value.code, value.name] for value in usage.values.values()],
      "taggedLines": usage.tagged_lines,
      "invalidCodes": sorted(usage.invalid_codes),
    } == case.result


def test_sie_reserved_dimensions(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(
    lambda: [[number, name, parent] for number, (name, parent) in SIE_RESERVED_DIMENSIONS.items()],
    parity_fixture("import_export/sie_reserved_dimensions.expected.json.gz"),
  )
