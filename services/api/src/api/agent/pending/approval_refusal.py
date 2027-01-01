"""A refused approval, as a person reads it in the app: the server half of src/lib/pending-operations/approval-refusal.ts
(readApprovalRefusal and closedByRefusalReason read a route answer and a history row on the approvals page) and
refusal-answer.ts.

The executors behind an approval answer agents and people with the same sentence, so some of them name tools, arguments and
raw codes. The agent doors keep those words: they are the agent's next step. The app's approval strips them here.
"""

from collections.abc import Mapping
from typing import Any, TypedDict

from api.common.error_entry import StructuredErrorRemediation
from api.common.error_messages import is_swedish_user_message
from api.common.js_regex import js_re
from api.common.zod import js_trim

# A tool name in brackets after the sentence it belongs to: dropped, the sentence stays.
_TOOL_NAME_IN_BRACKETS = js_re(r"\s*\((?:gnubok|accounted)_[a-z0-9_]+\)")
# An identifier written for a machine: a tool name, an argument (allow_duplicate=true), a column, a raw code
# (ENTRY_NOT_OPEN). Swedish prose has no underscore inside a word.
_MACHINE_WORD = js_re(r"[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]*[A-Za-z0-9]")
_SENTENCE_BREAK = js_re(r"(?<=[.!?])\s+")


def strip_agent_wording(raw: str | None) -> str:
  """The refusal without the sentences written for an agent. A sentence that names a machine word is dropped whole (half of
  it would not read); what is left may be empty."""
  if not raw:
    return ""
  sentences = _SENTENCE_BREAK.split(_TOOL_NAME_IN_BRACKETS.sub("", raw))
  return js_trim(" ".join(sentence for sentence in sentences if not _MACHINE_WORD.search(sentence)))


def person_refusal_text(raw: str | None) -> str | None:
  """The executor's own sentence when it is Swedish written for a person, else None: the caller then answers with the
  registry's sentence for the code, or the sentence for the status."""
  cleaned = strip_agent_wording(raw)
  return cleaned if cleaned and is_swedish_user_message(cleaned) else None


class CommitRefusalAnswer(TypedDict, total=False):
  """The keyword arguments a refusal's own answer gives error_response_from_code."""

  message_sv: str
  message_en: str
  remediation: StructuredErrorRemediation


def _text(value: Any) -> str | None:
  return value if isinstance(value, str) and js_trim(value) else None


def commit_refusal_answer(result: Mapping[str, Any]) -> CommitRefusalAnswer:
  """The sentences and the next step a refused approval brings itself, empty when it brought none. A refusal that keeps a
  published code but speaks another registry entry's answer (attach-document on a locked year: PERIOD_LOCKED with
  DOC_UPLOAD_PERIOD_LOCKED's) carries its English and its next step in the result's data, beside its Swedish sentence as the
  error. The sentences come as a pair: a Swedish error alone is no reason to replace the registry's English, which would then
  say something else."""
  data = result.get("data") or {}
  answer: CommitRefusalAnswer = {}
  message_sv, message_en = _text(result.get("error")), _text(data.get("message_en"))
  if message_sv and message_en:
    answer["message_sv"], answer["message_en"] = message_sv, message_en
  remediation = data.get("remediation")
  if isinstance(remediation, dict) and _text(remediation.get("description")):
    answer["remediation"] = remediation
  return answer
