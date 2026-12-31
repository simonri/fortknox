"""Schema on read (port of src/lib/arkiv/ask.ts): ask a document one question and get the answer from its own text, with the page
and the sentence it came from, or an honest "not in the document". Nothing is pre-extracted for this and nothing is stored
except the question itself as an activity; an answer a person wants kept becomes a fact through the normal proposal path."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.ai import get_ai_service, get_ai_status
from api.ai.types import AiMeter, GenerateStructuredRequest, StructuredSchema
from api.arkiv import repository
from api.arkiv.events import capture_arkiv_event
from api.arkiv.untrusted import DOCUMENT_TEXT_NOTICE, fence_document_text, fence_file_name
from api.arkiv.usage import record_arkiv_usage
from api.common.db_error import db_error
from api.common.js_error import js_slice
from api.common.js_regex import js_re
from api.common.zod import js_length, js_trim
from api.documents.extract.extract import prompt_sha256
from api.documents.extract.fields import is_number
from api.documents.extract.locate import PageText, locate_quote, tokens
from api.documents.provenance import ActivityInput, record_activity, software_agent
from api.documents.read.on_demand import ensure_document_read

# Text budget per question, in UTF-16 code units: the whole document when it fits, the most relevant pages otherwise.
_MAX_CHARS = 60_000
_MAX_TOKENS = 700


class Answered(TypedDict):
  status: Literal["answered"]
  answer: str | None
  page: int | None
  quote: str | None
  quote_verified: bool
  confidence: float
  pages_read: list[int]
  page_count: int
  not_found: bool


class NotAnswered(TypedDict):
  """skipped: ai_unconfigured, not_found or no_text."""

  status: Literal["skipped", "error"]
  reason: str


type AskOutcome = Answered | NotAnswered

_ANSWER_SCHEMA: Final[dict[str, Any]] = {
  "type": "object",
  "additionalProperties": False,
  "required": ["answer", "page", "quote", "confidence", "not_found"],
  "properties": {
    "answer": {
      "type": ["string", "null"],
      "description": "The answer in the language of the question, as written in the document. Null when the document does not answer it.",
    },
    "page": {"type": ["integer", "null"], "description": "The page the answer stands on."},
    "quote": {"type": ["string", "null"], "description": "The exact sentence or fragment the answer is taken from, copied verbatim."},
    "confidence": {"type": "number", "description": "0 to 1: how clearly the document answers the question."},
    "not_found": {"type": "boolean", "description": "True when the document does not contain the answer."},
  },
}


@dataclass(frozen=True, slots=True)
class AskInput:
  company_id: UUID | str
  document_id: str
  question: str
  company_name: str
  # The software that asked, recorded as the activity's agent.
  agent_name: str
  agent_version: str
  pages: Sequence[int] | None = None


def build_ask_system(company_name: str) -> str:
  """The file name never enters the system prompt: it is written by the file's author and arrives fenced with the pages."""
  return f'You answer one question about one document in the accounting archive of {company_name}. Answer only from the page text you are given: never infer, never compute, never use outside knowledge. Quote the exact fragment the answer comes from and say which page. If the document does not answer the question, say so (not_found true) and leave answer null. Never write a placeholder such as "not stated". {DOCUMENT_TEXT_NOTICE}'  # noqa: E501


def select_ask_pages(pages: list[PageText], question: str, wanted: Sequence[int] | None = None) -> list[PageText]:
  """The pages sent with a question: the ones asked for, else the whole document when it fits, else the pages that mention
  the question."""
  sizes = {p["pageNo"]: js_length(p["text"]) for p in pages}
  chosen: list[PageText] = []
  used = 0
  if wanted:
    for page in pages:
      if page["pageNo"] not in wanted:
        continue
      if used + sizes[page["pageNo"]] > _MAX_CHARS:
        break
      chosen.append(page)
      used += sizes[page["pageNo"]]
    return chosen
  if sum(sizes.values()) <= _MAX_CHARS:
    return pages
  # A prefix stands in for a stem: "uppsägningstiden" finds "uppsägningstid".
  stems = [js_slice(word, 8) for word in tokens(question) if js_length(word) >= 4]
  hits = {p["pageNo"]: sum(stem in p["text"].lower() for stem in stems) for p in pages}
  for page in sorted(pages, key=lambda p: (-hits[p["pageNo"]], p["pageNo"])):
    if used + sizes[page["pageNo"]] > _MAX_CHARS:
      continue
    chosen.append(page)
    used += sizes[page["pageNo"]]
  first = pages[0]
  if first not in chosen and sizes[first["pageNo"]] + used <= _MAX_CHARS * 1.1:
    chosen.append(first)
  return sorted(chosen, key=lambda p: p["pageNo"])


def _fold(s: str) -> str:
  """Letters and digits only: a quote read across table cells or markdown marks still matches the page."""
  return " ".join(tokens(s))


_ELLIPSIS = js_re(r"\s*(?:\[\.\.\.\]|\.\.\.|…)\s*")


def quote_on_page(page_text: str, quote: str) -> bool:
  """A quote stitched from fragments ("... ", "[...]") is verified when one page holds every fragment."""
  fragments = [f for f in map(_fold, _ELLIPSIS.split(quote)) if js_length(f) >= 12]
  text = _fold(page_text)
  return all(f in text for f in fragments or [_fold(quote)])


def _text(value: Any) -> str | None:
  return (js_trim(value) or None) if isinstance(value, str) else None


async def ask_document(session: AsyncSession, input_: AskInput) -> AskOutcome:
  if not get_ai_status().configured:
    return {"status": "skipped", "reason": "ai_unconfigured"}
  try:
    return await _ask(session, input_)
  except Exception as err:
    return {"status": "error", "reason": js_slice(str(err), 300)}


async def _ask(session: AsyncSession, input_: AskInput) -> AskOutcome:
  company_id = str(input_.company_id)
  found = await repository.document_to_ask(session, company_id, input_.document_id)
  if found.error is not None:
    raise db_error(found.error, "document fetch failed")
  if found.first is None:
    return {"status": "skipped", "reason": "not_found"}
  doc = found.first
  # History the lanes left unread or half read is read now: a question is what it waited for.
  await ensure_document_read(session, company_id, input_.document_id)
  stored = await repository.page_texts(session, input_.document_id)
  if stored.error is not None:
    raise db_error(stored.error, "pages fetch failed")
  pages: list[PageText] = [{"pageNo": p["page_no"], "text": p["text"], "words": p["words"]} for p in stored.rows]
  if not any(js_trim(p["text"]) for p in pages):
    return {"status": "skipped", "reason": "no_text"}
  sent = select_ask_pages(pages, input_.question, input_.pages)
  if not sent:
    return {"status": "skipped", "reason": "no_text"}

  system = build_ask_system(input_.company_name)
  body = "\n\n".join(f"=== PAGE {p['pageNo']} ===\n{fence_document_text(p['text'], {'page': p['pageNo']})}" for p in sent)
  prompt = f"FILE NAME: {fence_file_name(doc['file_name'])}\n\n{body}\n\nQUESTION: {input_.question}"
  started_at = datetime.now(UTC)
  result = await get_ai_service().generate_structured(
    GenerateStructuredRequest(
      tier="extraction",
      meter=AiMeter(feature="arkiv_ask", company_id=company_id),
      system=system,
      prompt=prompt,
      max_tokens=_MAX_TOKENS,
      schema=StructuredSchema(name="document_answer", description="The answer to one question about the document.", json_schema=_ANSWER_SCHEMA),
    )
  )
  raw: Mapping[str, Any] = result.value if isinstance(result.value, Mapping) else {}
  answer, quote = _text(raw.get("answer")), _text(raw.get("quote"))
  claimed_page = raw.get("page") if is_number(raw.get("page")) else None
  located_page = locate_quote(pages, quote, claimed_page)["page"]
  verified = quote is not None and any((located_page is None or p["pageNo"] == located_page) and quote_on_page(p["text"], quote) for p in pages)
  not_found = raw.get("not_found") is True or answer is None
  # A "not in the document" carries no page, quote or confidence, whatever the model put beside it.
  stated = raw.get("confidence")
  confidence = 0 if not_found else max(0, min(1, stated)) if is_number(stated) else 0.5
  page = None if not_found else located_page

  await record_activity(
    session,
    ActivityInput(
      company_id=company_id,
      document_id=input_.document_id,
      agent_id=await software_agent(session, input_.agent_name, input_.agent_version),
      kind="ask",
      model_ids=[result.model],
      prompt_sha256=prompt_sha256(system, [prompt]),
      started_at=started_at,
      outcome="settled",
      detail={
        "question": js_slice(input_.question, 500),
        "answered": not not_found,
        "page": page,
        "quote_verified": not not_found and verified,
        "pages_sent": [p["pageNo"] for p in sent],
      },
    ),
  )
  await record_arkiv_usage(session, company_id, "asks", 1)
  capture_arkiv_event("arkiv_document_asked", {"companyId": company_id, "answered": not not_found, "pages_sent": len(sent), "agent": input_.agent_name})
  return {
    "status": "answered",
    "answer": None if not_found else answer,
    "page": page,
    "quote": None if not_found else quote,
    "quote_verified": not not_found and verified,
    "confidence": confidence,
    "pages_read": [p["pageNo"] for p in sent],
    "page_count": doc["page_count"] if doc["page_count"] is not None else len(pages),
    "not_found": not_found,
  }
