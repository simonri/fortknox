"""The kassaflödesanalys PDF (src/lib/reports/kassaflodesanalys-pdf-template.tsx). Stub (PLAN 4.10): the port comes with
reports.api.05, the PDF route of reports.api.01 needs it."""

from collections.abc import Mapping
from typing import Any

from api.common.port_stub import PortStub


async def render_kassaflodesanalys_pdf(*, report: Mapping[str, Any], company: Mapping[str, Any], generated_at: str) -> bytes:
  """KassaflodesanalysPDF, rendered."""
  raise PortStub("src/lib/reports/kassaflodesanalys-pdf-template.tsx:KassaflodesanalysPDF")
