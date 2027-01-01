"""Port of src/lib/agent/ask/errors.ts: the question box's failures and the sentences the route and the service add around
an answer, in the UI's language."""

from typing import Any, Final, Literal

type Locale = Literal["sv", "en"]


class EmptyModelAnswerError(Exception):
  """The model returned no visible text, even after the tool loop's final answer turn: max_tokens with the whole budget
  spent before the first text block, or a refusal with an empty body. `truncated`: the last turn hit max_tokens, so the
  question needed more than one answer holds."""

  def __init__(self, model: str, *, truncated: bool = False) -> None:
    super().__init__(f"Model {model} returned an empty answer")
    self.code = "empty_model_answer"
    self.truncated = truncated


_EMPTY: Final[dict[Locale, str]] = {
  "sv": "Assistenten gav inget svar. Försök igen.",
  "en": "The assistant gave no answer. Please try again.",
}
_EMPTY_TRUNCATED: Final[dict[Locale, str]] = {
  "sv": "Frågan krävde mer än assistenten får plats med i ett svar. Försök med en smalare fråga, till exempel en viss period eller ett visst konto.",
  "en": "The question needed more than the assistant can fit in one answer. Try a narrower question, for example one period or one account.",
}
_TRUNCATED_NOTE: Final[dict[Locale, str]] = {
  "sv": "(Svaret avbröts eftersom det blev för långt. Ställ en smalare fråga för resten.)",
  "en": "(The answer was cut off because it got too long. Ask a narrower question for the rest.)",
}
_PROVIDER_UNAVAILABLE: Final[dict[Locale, str]] = {
  "sv": "AI-tjänsten är tillfälligt otillgänglig. Försök igen om en stund.",
  "en": "The AI service is temporarily unavailable. Please try again in a moment.",
}


def _pick(message: dict[Locale, str], locale: Locale | None) -> str:
  return message["en"] if locale == "en" else message["sv"]


def empty_answer_message(err: EmptyModelAnswerError, locale: Locale | None = None) -> str:
  """What the user is told when no answer came back at all."""
  return _pick(_EMPTY_TRUNCATED if err.truncated else _EMPTY, locale)


def truncated_answer_note(locale: Locale | None = None) -> str:
  """Appended to an answer that was cut off at max_tokens, so a half answer never reads as a whole one."""
  return _pick(_TRUNCATED_NOTE, locale)


def provider_unavailable_message(locale: Locale | None = None) -> str:
  """What the user is told when the AI provider itself failed (outage, throttling) after the SDK's own retries."""
  return _pick(_PROVIDER_UNAVAILABLE, locale)


def is_ai_provider_unavailable(err: Any) -> bool:
  """Whether the model provider, not our code, failed the call: a 5xx, a 429 throttle, or no connection at all, after the
  SDK's own retries. Duck-typed on the status (the Python SDKs say `status_code`), so every provider's client is covered."""
  for name in ("status", "status_code"):
    status = getattr(err, name, None)
    if isinstance(status, int | float) and not isinstance(status, bool):
      return status == 429 or status >= 500
  return type(err).__name__ in ("APIConnectionError", "APITimeoutError", "APIConnectionTimeoutError")
