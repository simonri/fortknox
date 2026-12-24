"""Port of src/lib/invoices/__tests__/reference-in-text.test.ts: a reference, or a supplier giro, names a document only as
a whole number in the text, in the bank matcher and in the supplier invoice matcher."""

from typing import Any

import pytest
from api.common.invariants.reference_number import description_mentions_reference
from api.invoices.supplier_invoice_matching import find_supplier_invoice_match
from api.reconciliation.bank_reconciliation import try_reconcile_transaction


def matched(reference: str, line_text: str) -> str | None:
  """45 days from the verifikat: only a reference can pair them."""
  row = {"id": "t1", "date": "2026-04-15", "amount": 1000, "currency": "SEK", "reference": reference}
  line = {
    "line_id": "l1",
    "journal_entry_id": "e1",
    "debit_amount": 1000,
    "credit_amount": 0,
    "line_description": None,
    "entry_date": "2026-03-01",
    "voucher_number": 1,
    "voucher_series": "A",
    "entry_description": line_text,
    "source_type": "manual",
  }
  match = try_reconcile_transaction(row, [line])
  return match.method if match is not None else None


class TestAReferenceNamesADocumentOnlyAsAWholeNumberInTheText:
  @pytest.mark.parametrize(("reference", "line_text"), [("1234", "Faktura 212345"), ("1814", "Levbet Tele2 18145")])
  def test_digits_inside_a_longer_run_name_nothing(self, reference: str, line_text: str) -> None:
    assert matched(reference, line_text) is None

  @pytest.mark.parametrize("reference", ["2026-0042", "2026 0042", "20260042"])
  def test_compares_on_the_digits_whatever_separates_them_on_the_bank_row(self, reference: str) -> None:
    assert matched(reference, "Faktura 20260042") == "auto_reference"

  def test_still_reads_a_reference_as_it_was_written(self) -> None:
    assert matched("2026-0042", "Faktura 2026-0042") == "auto_reference"

  @pytest.mark.parametrize(("reference", "line_text"), [("Hyra mars", "Hyra mars"), ("123", "Faktura 123")])
  def test_a_reference_with_no_digits_or_too_few_names_nothing(self, reference: str, line_text: str) -> None:
    assert matched(reference, line_text) is None

  @pytest.mark.parametrize(("reference", "line_text"), [("Hyra feb 2026", "Hyra mars 2026"), ("Lokalhyra 2026", "Försäkring 2026-03-01")])
  def test_a_reference_with_words_never_falls_back_to_the_digits_inside_it(self, reference: str, line_text: str) -> None:
    assert matched(reference, line_text) is None

  @pytest.mark.parametrize(
    ("reference", "line_text", "method"),
    [
      ("Hyra feb 2026", "Hyra feb 2026", "auto_reference"),
      ("F-101", "Betalning faktura F-101", "auto_reference"),
      ("INV-42", "Faktura INV-42", "auto_reference"),
      ("R123", "Kvitto R123", "auto_reference"),
      ("F-101", "Betalning faktura F-1010", None),
    ],
  )
  def test_a_reference_with_letters_stands_as_written(self, reference: str, line_text: str, method: str | None) -> None:
    assert matched(reference, line_text) == method

  @pytest.mark.parametrize("line_text", ["Faktura 1234 2026-03-01", "2026-03-01 1234"])
  def test_a_whole_number_followed_by_another_number_is_still_whole(self, line_text: str) -> None:
    assert matched("1234", line_text) == "auto_reference"


class TestDescriptionMentionsReference:
  @pytest.mark.parametrize(
    ("description", "reference", "mentions"),
    [
      ("Faktura 1234 2026", 1234, True),
      ("OCR 1234 5678", "12345678", True),
      ("OCR 12345678", "1234 5678", True),
      ("Levbet Tele2 (1814)", 14, False),
      ("2026-05-11", 26, False),
    ],
  )
  def test_reads_the_boundary_on_the_text_as_written_and_the_groups_of_a_reference_through_whitespace(
    self, description: str, reference: str | int, mentions: bool
  ) -> None:
    assert description_mentions_reference(description, reference) is mentions

  def test_takes_a_reference_with_regex_characters_as_text(self) -> None:
    assert description_mentions_reference("Faktura (2026.1)", "(2026.1)") is True
    assert description_mentions_reference("Faktura 2026x1", "2026.1") is False


class TestASupplierGiroNamesTheSupplierOnlyAsAWholeNumberInTheText:
  def method(self, description: str, bankgiro: str) -> str | None:
    invoice: dict[str, Any] = {
      "id": "si1",
      "status": "approved",
      "remaining_amount": 500,
      "total": 500,
      "currency": "SEK",
      "supplier": {"bankgiro": bankgiro, "plusgiro": None},
    }
    match = find_supplier_invoice_match({"id": "t1", "date": "2026-04-15", "amount": -500, "currency": "SEK", "description": description}, [invoice])
    return match["matchMethod"] if match is not None else None

  def test_digits_inside_a_longer_run_are_no_giro(self) -> None:
    """An OCR number holding them scored 0.92."""
    assert self.method("OCR 91234567890", "123-4567") != "amount_bankgiro"

  def test_the_giro_as_a_whole_number_matches(self) -> None:
    assert self.method("BG 1234567 Hyra", "123-4567") == "amount_bankgiro"

  def test_a_giro_with_no_digits_matches_nothing(self) -> None:
    """It used to match every text."""
    assert self.method("vad som helst", "ej angivet") != "amount_bankgiro"
