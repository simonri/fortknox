"""Port of src/lib/providers/__tests__/document-state.test.ts."""

from decimal import Decimal
from typing import Any

from api.migration_providers.document_state import DocumentState, StatedPayment, document_payment, document_state


def _state(**over: Any) -> DocumentState:
  return document_state(**{"issued": True, "cancelled": False, "credit_flag": False, "total": Decimal(1000), **over})


class TestDocumentState:
  def test_an_issued_ordinary_invoice_leaves_its_status_to_the_provider(self) -> None:
    assert _state() == (None, None)

  def test_a_provider_flag_or_a_negative_total_makes_a_credit_note(self) -> None:
    assert _state(credit_flag=True) == ("381", "credited")
    assert _state(total=Decimal(-100)) == ("381", "credited")

  def test_a_zero_total_is_no_credit_note(self) -> None:
    assert _state(total=Decimal(0)).invoice_type_code is None

  def test_an_unissued_document_is_a_draft_and_an_unissued_credit_note_stays_one(self) -> None:
    assert _state(issued=False) == (None, "draft")
    assert _state(issued=False, total=Decimal(-100)) == ("381", "draft")
    assert _state(issued=False, credit_flag=True) == ("381", "draft")

  def test_a_stated_payment_says_the_document_went_out_unless_there_is_no_amount_to_pay(self) -> None:
    assert _state(issued=False, payment_stated=True).status is None
    assert _state(issued=False, payment_stated=True, total=Decimal(-100)) == ("381", "credited")
    assert _state(issued=False, payment_stated=True, total=Decimal(0)).status == "draft"
    assert _state(cancelled=True, payment_stated=True).status == "cancelled"

  def test_a_voided_document_is_cancelled_ahead_of_everything_else_and_keeps_its_type(self) -> None:
    assert _state(cancelled=True) == (None, "cancelled")
    assert _state(cancelled=True, issued=False) == (None, "cancelled")
    assert _state(cancelled=True, total=Decimal(-100)) == ("381", "cancelled")


class TestDocumentPayment:
  stated = StatedPayment(paid=True, balance=Decimal(0))

  def test_an_unissued_document_settled_nothing_and_owes_its_whole_total(self) -> None:
    assert document_payment(_state(issued=False), Decimal(1000), self.stated) == (False, 1000)

  def test_leaves_every_other_document_to_what_its_fields_say(self) -> None:
    assert document_payment(_state(), Decimal(1000), self.stated) == self.stated
    assert document_payment(_state(cancelled=True), Decimal(1000), self.stated) == self.stated
    assert document_payment(_state(total=Decimal(-100)), Decimal(-100), self.stated) == self.stated
