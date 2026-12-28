"""The sentence above the table under "Förslag till resultatdisposition" when the board has written none of its own
(src/lib/bokslut/arsredovisning/disposition-text.ts; ÅRL 6 kap. 2 § första stycket). It states what the table states: with
a proposed dividend, the dividend and what is carried forward; without one, that the result is carried forward. The amounts
are whole kronor, like the table (BFNAR 2016:10 punkt 3.9), and the proposal covers the sum of fritt eget kapital (punkt
5.8), so the carried-forward amount is that sum less the dividend.

The report, the iXBRL and the editor all read the sentence from here, its wording from the meetings
(api.corporate.disposition_sentence, which the årsstämma template reads too): the editor saves no text of its own while its
text is this sentence, so the sentence keeps following the amounts when the dividend changes.
"""

from decimal import Decimal

from api.annual_report.pdf_format import format_pdf_kronor
from api.common.zod import js_trim
from api.corporate.disposition_sentence import NO_DIVIDEND_DISPOSITION_TEXT, dividend_disposition_sentence, is_generated_disposition_text, stated_dividend
from api.money import Number, to_double


def default_disposition_text(proposed_dividend: Number, total: Number) -> str:
  """`total` is the sum at the meeting's disposal: fritt eget kapital."""
  dividend = stated_dividend(proposed_dividend)
  if dividend <= 0:
    return NO_DIVIDEND_DISPOSITION_TEXT
  return dividend_disposition_sentence(format_pdf_kronor(Decimal(dividend)), format_pdf_kronor(to_double(total) - dividend))


def disposition_text(stored: str | None, *, proposed_dividend: Number, total: Number) -> str:
  """The sentence the report prints: the board's own text, else the sentence for these amounts. A stored sentence that
  already says it is kept as stored, so the content hash of such a report stays."""
  generated = default_disposition_text(proposed_dividend, total)
  if stored is None or (is_generated_disposition_text(stored) and js_trim(stored) != generated):
    return generated
  return stored
