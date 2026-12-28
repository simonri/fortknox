"""A formation document as PDF (src/lib/formation/pdf.tsx, corporate.api.06).

Stubs for the routes of corporate.api.01, which land before the library."""

from api.common.port_stub import PortStub
from api.corporate.formation.document_model import FormationDocument


async def render_formation_pdf(doc: FormationDocument) -> bytes:
  """renderFormationPdf. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/formation/pdf.tsx:renderFormationPdf")
