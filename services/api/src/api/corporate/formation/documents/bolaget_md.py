"""bolaget.md: the founder's planned company as plain markdown, for their own AI assistant next to the start-company skill
(src/lib/formation/documents/bolaget-md.ts, corporate.api.06). Personnummer show only their last four digits: the file leaves
Fortknox.

Stub for the routes of corporate.api.01, which land before the library."""

from api.common.port_stub import PortStub
from api.corporate.formation.answers import Answers
from api.corporate.formation.documents.context import DocumentContext


def build_bolaget_markdown(answers: Answers, ctx: DocumentContext) -> str:
  """buildBolagetMarkdown. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/formation/documents/bolaget-md.ts:buildBolagetMarkdown")
