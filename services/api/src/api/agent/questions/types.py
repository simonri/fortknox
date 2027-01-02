"""The question list (company_questions): one row per question put to a company, with the records it rests on and how it ended (port of
src/lib/questions/types.ts)."""

from typing import Final, Literal, TypedDict

from api.events.types import QuestionCloseReason

type QuestionStatus = Literal["open", "answered", "closed"]
type EvidenceKind = Literal["transaction", "journal_entry", "document", "invoice", "supplier_invoice", "fact", "account"]

# The limits a filed question is held to (QUESTION_LIMITS).
MAX_OPEN: Final = 5  # Open questions a company holds at once.
MAX_FILED_PER_DAY: Final = 3  # Questions filed for a company in any 24 hours.
MAX_EVIDENCE: Final = 8  # Evidence references on one question.
MAX_OPTIONS: Final = 3  # Answer options on one question.
MAX_OPTION_LABEL: Final = 20  # Characters in an option's label.
MAX_OPTION_ID: Final = 40  # Characters in an option's id.
MAX_TEXT: Final = 500  # Characters in the question, and in why.
MAX_ANSWER_TEXT: Final = 2000  # Characters in a written answer.
MAX_CLOSE_NOTE: Final = 300  # Characters in the note on a question closed as settled.
RECENT_DAYS: Final = 90  # Days an answered or closed question stays in the list.
MAX_OPERATIONS: Final = 5  # Staged operations linked to one question.


class EvidenceRef(TypedDict):
  kind: EvidenceKind
  id: str


class QuestionOption(TypedDict):
  id: str
  label: str


class CompanyQuestion(TypedDict):
  question_id: str
  status: QuestionStatus
  close_reason: QuestionCloseReason | None
  # On a question closed as settled: where the answer is, and the records that hold it.
  close_note: str | None
  close_evidence: list[EvidenceRef]
  question: str
  why: str | None
  options: list[QuestionOption]
  evidence: list[EvidenceRef]
  asked_by: str | None
  client: str | None
  answer_option: str | None
  answer_text: str | None
  answered_at: str | None
  answered_via: str | None
  fact_id: str | None
  created_at: str
