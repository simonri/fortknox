"""The clarifying question a receipt warrants, decided after its reading (port of
src/extensions/general/whatsapp-inbox/lib/questions.ts): at most one, unreadable before representation before partial.

The triggers key on the reading's classification (documentKind, merchantCategory, legibility) and fall back to heuristics where an older
reading lacks those fields.

The representation question has no amount floor. What makes a representation expense deductible is documenting who attended and why (BFL
5 kap 6-7 §), and that duty is not conditioned on an amount; the 300 kr per person people remember is the VAT base cap, another rule.
Noise is held down by the triggers (receipts of restaurants, cafes and hotels), the budgets, and a single "nej"."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from api.common.js_regex import js_re
from api.tax.expense_warnings import MEAL_PATTERN, keyword_test
from api.whatsapp.conversation import QuestionType

# WhatsApp's chat photos are JPEG, nameless and small. Below this size with an empty reading, the compression is assumed to have destroyed
# the text. Never on the size alone.
COMPRESSED_PHOTO_MAX_BYTES: Final = 150 * 1024

_is_meal = keyword_test(MEAL_PATTERN)
# Venue words, bounded because "bar" sits inside "Barkarby".
_VENUE: Final = js_re(r"\b(krog|bar|pub|catering|bistro|pizzeria)\b", "i")
# Caption words that mark a business meal whatever the merchant.
_is_business_meal = keyword_test("kund|möte|representation")
_REPRESENTATION_CATEGORIES: Final = frozenset({"restaurant", "cafe", "hotel"})

type Reading = Mapping[str, Any]
"""An InvoiceExtractionResult as stored in invoice_inbox_items.extracted_data."""


def reading_field(reading: Reading | None, group: str, key: str) -> Any:
  """`reading?.group?.key ?? null`."""
  return ((reading or {}).get(group) or {}).get(key)


@dataclass(frozen=True, slots=True, kw_only=True)
class QuestionInput:
  extracted: Reading | None
  caption: str | None
  mime: str | None
  filename: str | None
  # Stored size of the ingested document.
  file_size_bytes: int | None
  # The reading was skipped: nothing read the file, so its empty fields say nothing about how legible it is.
  unread: bool = False


def _total(given: QuestionInput) -> Any:
  return reading_field(given.extracted, "totals", "total")


def _supplier(given: QuestionInput) -> str | None:
  return reading_field(given.extracted, "supplier", "name")


def _classified(given: QuestionInput, key: str) -> str | None:
  return (given.extracted or {}).get(key)


def _reads_like_a_meal(given: QuestionInput) -> bool:
  descriptions = [line.get("description") for line in (given.extracted or {}).get("lineItems") or []]
  texts = [text for text in (_supplier(given), *descriptions, given.caption) if text]
  return any(_is_meal(text) or _VENUE.search(text) for text in texts) or _is_business_meal(given.caption or "")


def _is_unreadable(given: QuestionInput) -> bool:
  if _classified(given, "legibility") == "unreadable":
    return True
  compressed = given.file_size_bytes is not None and given.file_size_bytes < COMPRESSED_PHOTO_MAX_BYTES
  chat_photo = (given.mime or "").lower() == "image/jpeg" and not given.filename and compressed
  return chat_photo and _total(given) is None and _supplier(given) is None


def _is_representation(given: QuestionInput) -> bool:
  if _classified(given, "documentKind") not in (None, "receipt"):
    return False
  category = _classified(given, "merchantCategory")
  return category in _REPRESENTATION_CATEGORIES if category is not None else _reads_like_a_meal(given)


def _is_partial(given: QuestionInput) -> bool:
  return _classified(given, "legibility") == "partial" or (_total(given) is None) != (_supplier(given) is None)


def evaluate_question(given: QuestionInput) -> QuestionType | None:
  """An unread file is not an unreadable one: asking for it again cannot help, since the same file is skipped the same way. Only its
  caption can still raise representation."""
  if not given.unread and _is_unreadable(given):
    return "resend"
  if _is_representation(given):
    return "representation"
  if not given.unread and _is_partial(given):
    return "context"
  return None


# Across the receipts of one burst: time-sensitive re-sends first, then representation (legal completeness), then free-text context.
QUESTION_PRIORITY: Final[dict[QuestionType, int]] = {"resend": 0, "representation": 1, "context": 2}
