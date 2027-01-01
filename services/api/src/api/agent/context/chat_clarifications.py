"""The answers a person gave about one underlag in a capture channel (the WhatsApp intake, stored on
invoice_inbox_items.channel_context), as an asking surface reads them (port of src/lib/agent-context/chat-clarifications.ts).

A denial is an answer. "nej" to the representation question is stored as `representation` with no participants, no purpose and
`denied: true`, so reading only the purpose turns a settled "this was not representation" into a half answer and asks for the
purpose of a meal the person just said was no business meal. The denial and the genuine half answer (participants named, purpose
missing, which BFL 5 kap 6-7 § wants completed) are separate fields here. The verifikat renderer
(api.documents.channel_context_notes) rightly prints nothing for a denial, so a prompt cannot be fed from it.

Pure: no database, no model.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from api.agent.chat.system_prompt import flatten_memory_content
from api.common.zod import js_trim


@dataclass(frozen=True, slots=True)
class Participant:
  name: str
  company: str | None


@dataclass(frozen=True, slots=True)
class Representation:
  participants: list[Participant]
  purpose: str | None


@dataclass(frozen=True, slots=True)
class OpenQuestion:
  type: Literal["representation", "context", "resend"]
  # moved_to_app: the channel gave up waiting (48 h) and the app owns the question.
  status: Literal["open", "moved_to_app"]


@dataclass(frozen=True, slots=True)
class ChatClarifications:
  # Who was there and why; None when unanswered.
  representation: Representation | None
  # The person answered that this is NOT representation: settled, unlike `representation is None`.
  representation_denied: bool
  # Participants were named but the purpose was not, so only the purpose may be asked for. Never true for a denial.
  representation_purpose_missing: bool
  event_date: str | None
  # The sender's note, as paraphrased at capture time.
  user_note: str | None
  # What the person typed when answering a context question.
  context_answer_raw: str | None
  # A question that was asked and is still unanswered.
  open_question: OpenQuestion | None
  # Only WhatsApp asks a person anything; the mail hunt writes the same column without answers.
  channel: Literal["whatsapp"] = "whatsapp"


def _trimmed(value: str | None) -> str | None:
  return js_trim(value or "") or None


def summarise_clarifications(ctx: Mapping[str, Any] | None) -> ChatClarifications | None:
  """None when the record carries no human answer at all. The photo caption is left out on purpose: nobody was asked for it and
  nobody reviewed it, so it must not enter a prompt that can call tools."""
  if not ctx:
    return None
  rep = ctx.get("representation") or {}
  denied = rep.get("denied") is True
  participants = [Participant(p["name"], p.get("company")) for p in rep.get("participants") or [] if p and _trimmed(p.get("name"))]
  purpose = _trimmed(rep.get("purpose"))
  answered = Representation(participants, purpose) if not denied and (participants or purpose is not None) else None
  user_note = _trimmed(ctx.get("user_note"))
  context_answer_raw = _trimmed((ctx.get("context_answer") or {}).get("raw_answer"))
  pending = ctx.get("pending_question")
  open_question = OpenQuestion(pending["type"], pending["status"]) if pending and pending.get("status") in ("open", "moved_to_app") else None
  if not (answered or denied or user_note or context_answer_raw or open_question):
    return None
  return ChatClarifications(
    representation=answered,
    representation_denied=denied,
    representation_purpose_missing=not denied and bool(participants) and purpose is None,
    event_date=rep.get("event_date"),
    user_note=user_note,
    context_answer_raw=context_answer_raw,
    open_question=open_question,
  )


_MISSING_ANSWER = {
  "representation": "deltagare och syfte (representation)",
  "resend": "ett tydligare foto av underlaget",
  "context": "vad köpet avsåg",
}


def _participant_text(participant: Participant) -> str:
  name = flatten_memory_content(participant.name)
  company = flatten_memory_content(participant.company) if participant.company else None
  return f"{name} ({company})" if company else name


def render_clarification_lines(c: ChatClarifications) -> list[str]:
  """The clarifications as Swedish prompt lines. An intent's prompt is seeded as a user message with no tool-output wrapper, so
  flattening every free-text field is all that stands between an answer typed in a chat and a line that reads as new
  instructions."""
  lines: list[str] = []
  if c.representation:
    names = [name for name in map(_participant_text, c.representation.participants) if name]
    if names:
      lines.append(f"deltagare (uppgivna av användaren): {', '.join(names)}")
    if c.representation.purpose:
      lines.append(f"syfte (uppgivet av användaren): {flatten_memory_content(c.representation.purpose)}")
  if c.event_date:
    lines.append(f"datum (uppgivet av användaren): {flatten_memory_content(c.event_date)}")
  if c.representation_purpose_missing:
    lines.append("syfte SAKNAS: fråga bara efter syftet, inte om deltagarna igen.")
  if c.representation_denied:
    lines.append("svar från användaren: detta är INTE representation. Fråga varken om deltagare eller syfte.")
  if c.user_note:
    lines.append(f"anteckning från användaren: {flatten_memory_content(c.user_note)}")
  if c.context_answer_raw and c.context_answer_raw != c.user_note:
    lines.append(f"användarens egna ord: {flatten_memory_content(c.context_answer_raw)}")
  if c.open_question:
    where = (
      "frågan ställdes i WhatsApp men förblev obesvarad och ägs nu av appen"
      if c.open_question.status == "moved_to_app"
      else "frågan är ställd i WhatsApp och väntar på svar"
    )
    # The intent's prompt template keys a rule to this marker, word for word.
    lines.append(f"OBESVARAD FRÅGA: {_MISSING_ANSWER[c.open_question.type]}. Detta är den ENDA fråga som saknar svar ({where}).")
  return lines
