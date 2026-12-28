"""The formation package: every document built from the founder's answers (src/lib/formation/documents/index.ts, corporate.api.06).

Stubs for the routes of corporate.api.01, which land before the library."""

from api.common.port_stub import PortStub
from api.corporate.formation.answers import Answers
from api.corporate.formation.document_model import FormationDocument
from api.corporate.formation.documents.context import DocumentContext


def build_formation_document(slug: str, answers: Answers, ctx: DocumentContext) -> FormationDocument | None:
  """buildFormationDocument: None when the slug is unknown or the document does not apply. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/formation/documents/index.ts:buildFormationDocument")
