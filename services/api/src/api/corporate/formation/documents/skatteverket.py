"""What to answer in Skatteverket's Företagsregistrering (port of src/lib/formation/documents/skatteverket.ts, corporate.api.06 part 2).
Ported ahead: the VAT answer, which bolaget.md also states.

Sources (Skatteverket's pages, checked 2026-11-19): VAT registration is required above 120,000 kr turnover in a calendar year (since
2025-01-01), and regardless of turnover in some EU and reverse-charge cases."""

from typing import Final, Literal

from api.common.port_stub import PortStub
from api.corporate.formation.answers import Answers
from api.corporate.formation.document_model import FormationDocument
from api.corporate.formation.documents.context import DocumentContext

VAT_THRESHOLD: Final = 120_000

type VatAnswer = Literal["register", "not_required", "unknown"]


def vat_answer(a: Answers) -> VatAnswer:
  turnover = a["tax"]["expectedTurnover"]
  if turnover is None:
    return "unknown"
  return "register" if turnover > VAT_THRESHOLD else "not_required"


def build_skatteverket(a: Answers, ctx: DocumentContext) -> FormationDocument:
  """buildSkatteverket. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/formation/documents/skatteverket.ts:buildSkatteverket")
