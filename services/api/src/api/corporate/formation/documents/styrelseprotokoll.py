"""The styrelseprotokoll (src/lib/formation/documents/styrelseprotokoll.ts, corporate.api.06 part 2)."""

from api.common.port_stub import PortStub
from api.corporate.formation.answers import Answers
from api.corporate.formation.document_model import FormationDocument
from api.corporate.formation.documents.context import DocumentContext


def build_styrelseprotokoll(a: Answers, ctx: DocumentContext) -> FormationDocument:
  """buildStyrelseprotokoll. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/formation/documents/styrelseprotokoll.ts:buildStyrelseprotokoll")
