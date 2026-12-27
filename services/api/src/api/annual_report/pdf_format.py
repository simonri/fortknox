"""Whole-krona amounts for the text of the årsredovisning (src/lib/bokslut/arsredovisning/pdf-format.ts)."""

from api.common.format import intl_decimal
from api.common.pdf.number_text import UNICODE_MINUS
from api.money import Number, js_math_round, to_double


def format_pdf_kronor(amount: Number) -> str:
  """Grouped with U+00A0 and signed with an ASCII hyphen-minus: the standard PDF fonts have no U+2212, so a loss
  printed with it loses its sign and reads as a profit. Never "-0"."""
  rounded = js_math_round(to_double(amount))
  grouped = intl_decimal(abs(rounded))
  return f"-{grouped}" if rounded < 0 else grouped


def format_note_kronor(amount: Number) -> str:
  """Whole kronor for the text of a note, signed with U+2212. A note is printed in the PDF and untagged in the iXBRL
  document, whose own number writer signs with U+2212, so the filed document has one sign; the PDF templates turn it
  into a hyphen where they take in the report (pdf_text_deep)."""
  text = format_pdf_kronor(amount)
  return f"{UNICODE_MINUS}{text[1:]}" if text.startswith("-") else text
