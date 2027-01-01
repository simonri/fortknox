"""Port of src/lib/questions/answer-fact.ts: a person's answer in words, and the fact it saves: the question and the
answer in one sentence ("<question> Svar: <answer>"). The doors that save the sentence and the views that read it back
share this one wording."""

from collections.abc import Sequence
from typing import Final, Literal

from api.agent.questions.types import QuestionOption
from api.common.zod import js_trim

type AnswerLocale = Literal["sv", "en"]

# The languages an answer is saved in.
ANSWER_LOCALES: Final[tuple[AnswerLocale, ...]] = ("sv", "en")


def answer_fact_content(question: str, answer: str, locale: AnswerLocale) -> str:
  """The fact an answer becomes: the question and the answer in one sentence."""
  return f"{js_trim(question)} {'Answer' if locale == 'en' else 'Svar'}: {js_trim(answer)}"


def is_answer_fact_content(content: str, question: str, answer: str) -> bool:
  """Whether a stored fact text is the sentence that answer saved, in either language. False for a text that was changed
  since, and for a fact worded any other way."""
  stored = js_trim(content)
  return any(stored == answer_fact_content(question, answer, locale) for locale in ANSWER_LOCALES)


def answer_as_given(*, answer_option: str | None, answer_text: str | None, options: Sequence[QuestionOption]) -> str | None:
  """The answer as the person gave it: the chosen option's label, else the written text."""
  chosen = next((option for option in options if answer_option and option["id"] == answer_option), None)
  if chosen is not None:
    return chosen["label"]
  return (js_trim(answer_text) if isinstance(answer_text, str) else "") or None
