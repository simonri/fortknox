"""Port of src/lib/questions/types.ts: the shapes and the limit the WhatsApp channel uses (RULINGS 1; the rest comes with agent.api.25)."""

from typing import Final, Literal, TypedDict

type QuestionStatus = Literal["open", "answered", "closed"]
type QuestionCloseReason = Literal["dont_know", "not_relevant", "settled", "withdrawn"]
type EvidenceKind = Literal["transaction", "journal_entry", "document", "invoice", "supplier_invoice", "fact", "account"]

# Characters in the note on a question closed as settled (QUESTION_LIMITS.maxCloseNote).
MAX_CLOSE_NOTE: Final = 300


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
