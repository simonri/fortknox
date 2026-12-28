"""A formation document as Word (src/lib/formation/docx.ts, corporate.api.06).

Stubs for the routes of corporate.api.01, which land before the library."""

from api.common.port_stub import PortStub
from api.corporate.formation.document_model import FormationDocument


async def render_docx(doc: FormationDocument) -> bytes:
  """renderDocx. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/formation/docx.ts:renderDocx")
