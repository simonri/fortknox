"""The card a bank row was paid with, as far as the bank's own text names it, against the card a receipt says it was
paid with (extracted_data.payment.cardLast4) (port of src/lib/documents/bank-match/card-token.ts).

A card statement row prints the card's last four digits as a token beside the merchant: "X CORP. PAID FEATURES
K3667", or a masked number ("****3667", "XXXX 3667", "Kort 3667"). Only those shapes count: four digits anywhere else
in the text (an amount, a year, an order number) are not a card. Pure: no client, no I/O. The patterns are the TS
sources with JS semantics (`js_re`: ASCII `\\b` and `\\d`).
"""

from collections.abc import Sequence
from typing import Literal

from api.common.js_regex import js_re

# The shapes a card token takes in a bank row's text; each captures the last four digits.
_CARD_TOKEN_PATTERNS = (
  # The bank's own card token: a capital K straight before the four digits, standing alone.
  js_re(r"\bK(\d{4})\b", "g"),
  # A masked card number: asterisks or X's before the last four.
  js_re(r"(?:\*{2,}|\bX{4,})\s?(\d{4})\b", "gi"),
  # Kort, kortnr or kortnummer before the four digits.
  js_re(r"\bkort(?:nr|nummer)?[.:]?\s*\**\s*(\d{4})\b", "gi"),
)
_CARD_SEPARATORS = js_re(r"[\s*•·xX.-]", "g")
_FOUR_DIGITS = js_re(r"^\d{4}$")


def normalise_card_last4(value: object) -> str | None:
  """Four digits, the way a card's last four are printed; anything else is no card."""
  if not isinstance(value, str):
    return None
  digits = _CARD_SEPARATORS.sub("", value)
  return digits if _FOUR_DIGITS.search(digits) else None


def card_tokens_in(texts: Sequence[str | None]) -> list[str]:
  """The card last-fours the texts name, each once, in the order found."""
  found: list[str] = []
  for text in texts:
    if not text:
      continue
    for pattern in _CARD_TOKEN_PATTERNS:
      for match in pattern.finditer(text):
        digits = match.group(1)
        if digits and digits not in found:
          found.append(digits)
  return found


# What the row's card says about a document paid with `card_last4`:
#   - agrees: the row names that card;
#   - contradicts: the row names a card, and never that one: another card paid it, so it is another payment;
#   - none: the document names no card, or the row none.
type CardEvidence = Literal["agrees", "contradicts", "none"]


def card_evidence(card_last4: str | None, texts: Sequence[str | None]) -> CardEvidence:
  card = normalise_card_last4(card_last4)
  if not card:
    return "none"
  tokens = card_tokens_in(texts)
  if len(tokens) == 0:
    return "none"
  return "agrees" if card in tokens else "contradicts"
