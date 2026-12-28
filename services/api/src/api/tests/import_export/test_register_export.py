"""src/lib/export/register-export.ts has no suite of its own; its routes' (tests/parties) wait for reports' workbook."""

from typing import Any, Literal

import pytest
from api.reports import service as reports
from api.sie.register_export import build_register_export, parse_export_format


@pytest.mark.parametrize(("raw", "expected"), [("csv", "csv"), ("xlsx", "xlsx"), (None, "xlsx"), ("CSV", "xlsx"), ("pdf", "xlsx")])
def test_anything_but_csv_is_xlsx(raw: str | None, expected: str) -> None:
  assert parse_export_format(raw) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
  ("export_format", "expected"),
  [
    ("csv", {"buffer": b"\xef\xbb\xbfcsv", "content_type": "text/csv; charset=utf-8", "filename": "kunder|Bolaget AB|2026-03-01|csv"}),
    (
      "xlsx",
      {
        "buffer": b"xlsx",
        "content_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "filename": "kunder|Bolaget AB|2026-03-01|xlsx",
      },
    ),
  ],
)
async def test_only_the_csv_starts_with_a_bom(monkeypatch: pytest.MonkeyPatch, export_format: Literal["csv", "xlsx"], expected: dict[str, Any]) -> None:
  spec = [{"name": "Kunder", "columns": [], "rows": [], "map_row": list}]

  async def workbook(sheets: Any, *, book_type: str = "xlsx") -> bytes:
    assert sheets is spec
    return book_type.encode()

  monkeypatch.setattr(reports, "report_to_workbook", workbook)
  monkeypatch.setattr(reports, "export_filename", lambda *parts: "|".join(parts))
  assert await build_register_export(spec, export_format=export_format, slug="kunder", company_name="Bolaget AB", date="2026-03-01") == expected
