"""The wording of the board's proposal for the disposition of the result when the board has written none of its own
(src/lib/bolaget/meetings/disposition-sentence.ts, value stub until corporate.api.02; ÅRL 6 kap. 2 § första stycket): the
sentence above the table under "Förslag till resultatdisposition", and the board_proposal_text the årsstämma decides on.

It lives with the meetings, which the årsredovisning may read, so both read one wording: the årsredovisning formats the
amounts and builds the sentence (api.annual_report.disposition_text), the årsstämma template knows a generated sentence
from the board's own words."""

import re

from api.common.zod import js_trim
from api.money import Number, js_math_round, to_double

# The sentence when no dividend is proposed, as every report has printed it.
NO_DIVIDEND_DISPOSITION_TEXT = "Styrelsen föreslår att årets resultat balanseras i ny räkning."

# The dividend sentence as dividend_disposition_sentence writes it, for any amounts.
_DIVIDEND_SENTENCE = re.compile(
  r"Styrelsen föreslår att vinstmedlen disponeras så att [0-9][0-9\s]* kr delas ut och -?[0-9][0-9\s]* kr balanseras i ny räkning\."
)


def stated_dividend(proposed_dividend: Number) -> int:
  """The dividend the iXBRL table states: whole kronor (BFNAR 2016:10 punkt 3.9), never below zero. The sentence states
  the same amount, and what is carried forward is the total less it, so the two never differ by a rounded krona."""
  return max(0, int(js_math_round(to_double(proposed_dividend))))


def dividend_disposition_sentence(dividend_kronor: str, carried_forward_kronor: str) -> str:
  """The dividend sentence, for amounts already written as whole kronor."""
  return f"Styrelsen föreslår att vinstmedlen disponeras så att {dividend_kronor} kr delas ut och {carried_forward_kronor} kr balanseras i ny räkning."


def is_generated_disposition_text(text: str) -> bool:
  """Whether a text is a generated sentence, for whatever amounts: it states amounts, not the board's words, so it is
  written again from the amounts it stands beside. The editor used to save the sentence it showed as if the user had typed
  it, and a report text copied back through the API does the same."""
  trimmed = js_trim(text)
  return trimmed == NO_DIVIDEND_DISPOSITION_TEXT or _DIVIDEND_SENTENCE.fullmatch(trimmed) is not None


def proposal_text_without_amounts(stored: str | None, proposed_dividend: Number) -> str | None:
  """For a reader without the report's amounts (the årsstämma template before any version exists): the board's own text;
  else, without a dividend, the sentence every report prints; else None, since the dividend sentence needs the free equity
  only the report has."""
  if stored is not None and not is_generated_disposition_text(stored):
    return stored
  return None if stated_dividend(proposed_dividend) > 0 else NO_DIVIDEND_DISPOSITION_TEXT
