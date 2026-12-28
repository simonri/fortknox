"""The register exports' file (port of src/lib/export/register-export.ts): customers, suppliers and articles, as xlsx or
csv. Both are written from one column spec, so that a file goes back in through the importer. `todayIso` is
api.common.dates.today_iso_stockholm."""

from typing import Any, Final, Literal

from api.reports import xlsx_export

type RegisterExportFormat = Literal["xlsx", "csv"]

_XLSX_MIME: Final = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def parse_export_format(raw: str | None) -> RegisterExportFormat:
  """parseExportFormat: `?format=`; anything but 'csv' is xlsx."""
  return "csv" if raw == "csv" else "xlsx"


async def build_register_export(spec: list[dict[str, Any]], *, export_format: RegisterExportFormat, slug: str, company_name: str, date: str) -> dict[str, Any]:
  """buildRegisterExport: `{buffer, content_type, filename}`. `spec` is report_to_workbook's sheets. The csv starts with a
  BOM, without which Excel misreads å, ä and ö."""
  content = await xlsx_export.report_to_workbook(spec, book_type=export_format)
  is_csv = export_format == "csv"
  return {
    "buffer": xlsx_export.UTF8_BOM.encode() + content if is_csv else content,
    "content_type": "text/csv; charset=utf-8" if is_csv else _XLSX_MIME,
    "filename": xlsx_export.export_filename(slug, company_name, date, export_format),
  }
