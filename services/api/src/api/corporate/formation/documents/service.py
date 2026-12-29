"""The formation package: every document Fortknox builds from the founder's answers (port of src/lib/formation/documents/index.ts), with the
formats it is offered in. The answer sheet and the Skatteverket and bank checklists are read, not edited, so they come as PDF only; the
founding documents also come as Word files the founders can edit."""

from collections.abc import Callable
from typing import Final

from api.corporate.formation.answers import Answers
from api.corporate.formation.document_model import FormationDocument
from api.corporate.formation.documents.aktieagaravtal import build_aktieagaravtal
from api.corporate.formation.documents.aktiebok import build_aktiebok
from api.corporate.formation.documents.answer_sheet import build_answer_sheet
from api.corporate.formation.documents.bank import build_bank_checklist
from api.corporate.formation.documents.bolagsordning import build_bolagsordning
from api.corporate.formation.documents.catalog import FORMATION_CATALOG, FormationDocumentSlug
from api.corporate.formation.documents.context import DocumentContext
from api.corporate.formation.documents.skatteverket import build_skatteverket
from api.corporate.formation.documents.stiftelseurkund import build_stiftelseurkund
from api.corporate.formation.documents.styrelseprotokoll import build_styrelseprotokoll

BUILDERS: Final[dict[FormationDocumentSlug, Callable[[Answers, DocumentContext], FormationDocument]]] = {
  "verksamt": build_answer_sheet,
  "bolagsordning": build_bolagsordning,
  "stiftelseurkund": build_stiftelseurkund,
  "styrelseprotokoll": build_styrelseprotokoll,
  "aktiebok": build_aktiebok,
  "skatteverket": build_skatteverket,
  "bank": build_bank_checklist,
  "aktieagaravtal": build_aktieagaravtal,
}


def build_formation_document(slug: str, answers: Answers, ctx: DocumentContext) -> FormationDocument | None:
  """The document for `slug`, or None when the slug is unknown or the document does not apply."""
  entry = next((e for e in FORMATION_CATALOG if e.slug == slug), None)
  return BUILDERS[entry.slug](answers, ctx) if entry is not None and entry.available(answers) else None
