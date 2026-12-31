"""Port of src/extensions/general/whatsapp-inbox/__tests__/questions.test.ts: which question, if any, a receipt warrants."""

from typing import Any

import pytest
from api.whatsapp.conversation import QuestionType
from api.whatsapp.questions import QUESTION_PRIORITY, QuestionInput, evaluate_question

NO_SUPPLIER = {"name": None}
NO_TOTAL = {"total": None}
UNCLASSIFIED = {"documentKind": None, "merchantCategory": None, "legibility": None}


def extraction(**over: Any) -> dict[str, Any]:
  return {
    "documentKind": "receipt",
    "merchantCategory": "grocery",
    "legibility": "good",
    "supplier": {"name": "ICA Maxi"},
    "invoice": {"invoiceDate": "2026-07-30", "currency": "SEK"},
    "lineItems": [],
    "totals": {"total": 234},
    **over,
  }


def asked(extracted: dict[str, Any] | None = None, **over: Any) -> QuestionType | None:
  given = {"caption": None, "mime": "image/jpeg", "filename": "kvitto.jpg", "file_size_bytes": 500_000, **over}
  return evaluate_question(QuestionInput(extracted=extracted or extraction(), **given))


class TestEvaluateQuestion:
  def test_none_for_a_clean_readable_non_representation_receipt(self) -> None:
    assert asked() is None

  def test_unreadable_legibility_triggers_the_resend_question(self) -> None:
    assert asked(extraction(legibility="unreadable")) == "resend"

  def test_never_asks_for_a_resend_or_for_context_about_a_file_nothing_read(self) -> None:
    # The skeleton is empty because the reading was skipped, not because the photo is bad.
    skeleton = extraction(**UNCLASSIFIED, supplier=NO_SUPPLIER, totals=NO_TOTAL)
    photo = {"filename": None, "file_size_bytes": 88_000}
    assert asked(skeleton, **photo, unread=True) is None
    assert asked(skeleton, **photo, unread=False) == "resend"
    assert asked(extraction(**UNCLASSIFIED, totals=NO_TOTAL), unread=True) is None
    # The caption still raises representation: it needs no reading.
    assert asked(skeleton, caption="lunch kundmöte", unread=True) == "representation"

  def test_a_compressed_chat_photo_triggers_resend_jpeg_nameless_small_and_empty(self) -> None:
    empty = extraction(legibility=None, supplier=NO_SUPPLIER, totals=NO_TOTAL)
    assert asked(empty, filename=None, file_size_bytes=90_000) == "resend"
    # Never on the size alone: a reading that worked stops the trigger.
    assert asked(filename=None, file_size_bytes=90_000) is None
    # A filename means it was sent as a document, at full quality; and with both key fields missing it is not "partial" either.
    assert asked(empty, filename="scan.jpg", file_size_bytes=90_000) is None

  @pytest.mark.parametrize("category", ["restaurant", "cafe", "hotel"])
  def test_restaurant_cafe_and_hotel_receipts_trigger_representation(self, category: str) -> None:
    assert asked(extraction(merchantCategory=category, totals={"total": 450})) == "representation"

  def test_asks_about_a_small_business_meal_too(self) -> None:
    assert asked(extraction(merchantCategory="cafe", totals={"total": 120})) == "representation"

  def test_still_asks_when_the_total_is_unreadable(self) -> None:
    assert asked(extraction(merchantCategory="restaurant", totals=NO_TOTAL)) == "representation"

  def test_a_supplier_invoice_never_triggers_representation(self) -> None:
    assert asked(extraction(documentKind="supplier_invoice", merchantCategory="restaurant", totals={"total": 4500})) is None

  def test_without_a_classification_meal_and_venue_words_decide(self) -> None:
    def legacy(name: str, caption: str | None = None, **over: Any) -> QuestionType | None:
      return asked(extraction(**UNCLASSIFIED, supplier={"name": name}, totals={"total": 600}, **over), caption=caption)

    assert legacy("Restaurang Prinsen") == "representation"
    assert legacy("Pizzeria Roma") == "representation"
    assert legacy("O Learys Pub") == "representation"
    assert legacy("Statoil", lineItems=[{"description": None}, {"description": "Dagens lunch"}]) == "representation"
    # "bar" inside a place name.
    assert legacy("Barkarby Bygg") is None
    # The caption says it is business, whatever the merchant.
    assert legacy("Statoil", "lunch med kund") == "representation"
    assert legacy("Statoil", "MÖTE i Kista") == "representation"

  def test_partial_legibility_or_exactly_one_key_field_missing_asks_for_context(self) -> None:
    assert asked(extraction(legibility="partial")) == "context"
    assert asked(extraction(legibility=None, totals=NO_TOTAL)) == "context"
    # Both missing is the unreadable or empty case.
    assert asked(extraction(legibility=None, supplier=NO_SUPPLIER, totals=NO_TOTAL)) is None

  def test_unreadable_beats_representation_beats_partial(self) -> None:
    assert asked(extraction(legibility="unreadable", merchantCategory="restaurant", totals={"total": 800})) == "resend"
    assert asked(extraction(legibility="partial", merchantCategory="restaurant", totals={"total": 800})) == "representation"
    assert QUESTION_PRIORITY["resend"] < QUESTION_PRIORITY["representation"] < QUESTION_PRIORITY["context"]
