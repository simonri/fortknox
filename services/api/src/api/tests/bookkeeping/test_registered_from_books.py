"""Port of src/lib/bookkeeping/__tests__/registered-from-books.test.ts (crm#1131): one predicate decides that an invoice is
a registration of a document issued elsewhere, for the register's coverage boundary, the invoice page and the agent read
alike."""

from api.bookkeeping.registered_from_books import is_registered_from_books


def test_is_true_for_an_invoice_linked_to_its_verifikat_and_written_without_lines() -> None:
  assert is_registered_from_books({"journal_entry_id": "je-1"}, []) is True
  assert is_registered_from_books({"journal_entry_id": "je-1", "credited_invoice_id": None}, []) is True


def test_is_false_for_an_invoice_with_lines_linked_or_not() -> None:
  assert is_registered_from_books({"journal_entry_id": "je-1"}, [{"id": "item-1"}]) is False
  assert is_registered_from_books({"journal_entry_id": None}, [{"id": "item-1"}]) is False


def test_is_false_without_a_verifikat_a_draft_without_lines_is_just_empty() -> None:
  assert is_registered_from_books({"journal_entry_id": None}, []) is False
  assert is_registered_from_books({}, []) is False


def test_does_not_judge_a_row_whose_lines_were_not_read() -> None:
  assert is_registered_from_books({"journal_entry_id": "je-1"}, None) is False


def test_is_false_for_the_kreditfaktura_of_a_registration_issued_and_booked_here_without_lines_to_mirror() -> None:
  assert is_registered_from_books({"journal_entry_id": "je-2", "credited_invoice_id": "invoice-1"}, []) is False
