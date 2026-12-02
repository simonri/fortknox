"""Port of src/lib/__tests__/heavy-libraries-on-demand.test.ts: heavy libraries load where the work happens, not when
a module that every route reaches is imported.

The TS mocked each library and recorded its load; here a fresh interpreter imports the modules and reads sys.modules.
The libraries are the Python ports' own: openpyxl (xlsx), segno (QR codes), WeasyPrint (PDFs, Accounted's
@react-pdf/renderer) and the salary tax-table fallback; the Anthropic and AI SDKs have no Python counterpart (api.ai
speaks HTTP). Of the TS's modules, lib/reports/xlsx-export and lib/import/shared/workbook-reader are not ported yet
(reports, import_export), so the first case imports the four that are. The salary tables load their fallback at
import until salary.delta.16 brings lib/salary/tax-tables.ts to the pin.
"""

import json
import subprocess
import sys

import pytest
from api.tests.port_manifest import behind_pin

HEAVY = ["openpyxl", "segno", "weasyprint", "api.salary.tax_tables_fallback"]
REACHED_BY_EVERY_ROUTE = ["api.ai", "api.invoices.payment_qr", "api.invoices.render_invoice_pdf", "api.salary.tax_tables"]


def loaded_after_importing(modules: list[str]) -> list[str]:
  script = (
    "import importlib, json, sys\n"
    f"for name in {modules!r}:\n"
    "  importlib.import_module(name)\n"
    f"print(json.dumps([h for h in {HEAVY!r} if h in sys.modules]))\n"
  )
  out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True)
  return json.loads(out.stdout.strip().splitlines()[-1])


class TestHeavyLibrariesLoadOnDemand:
  @behind_pin("files", "src/lib/salary/tax-tables.ts", "the tax-table fallback loads on first use, not at import")
  def test_importing_the_modules_that_every_route_or_the_invoice_editor_reaches_loads_none_of_them(self) -> None:
    assert loaded_after_importing(REACHED_BY_EVERY_ROUTE) == []

  @pytest.mark.needs_stub("api.reports.service.report_to_workbook")
  @pytest.mark.asyncio
  async def test_loads_xlsx_when_a_workbook_is_built(self) -> None:
    from api.reports.service import report_to_workbook

    await report_to_workbook([{"name": "Blad", "columns": [{"header": "A"}], "rows": [["1"]], "map_row": lambda r: r}])
    assert "openpyxl" in sys.modules
