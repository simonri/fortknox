"""Port of src/lib/errors/__tests__/match-tx-already-booked.test.ts (its subject match-si-tx-already-booked.ts is
ported early by platform.delta.04 as api.common.match_si_tx_already_booked; the UI and registry cases wait for
get-error-message.ts and structured-errors.ts at the pin)."""

from api.common.error_messages import get_error_message
from api.common.match_si_tx_already_booked import bank_row_already_booked_messages, match_invoice_tx_already_booked_messages
from api.common.structured_errors import get_error_entry
from api.tests.platform.errors_at_pin import at_pin


class TestMatchInvoiceTxAlreadyBookedMessages:
  def test_names_the_undo_of_a_booking_on_the_pointer(self) -> None:
    messages = match_invoice_tx_already_booked_messages({"voucher": "A12", "undo": "uncategorize"})
    assert messages is not None
    assert "återför A12" in messages["message_sv"]
    assert "gnubok_uncategorize_transaction" in messages["message_en"]

  def test_never_sends_a_reconciliation_link_to_uncategorize_that_reverses_the_independent_verifikat(self) -> None:
    messages = match_invoice_tx_already_booked_messages({"voucher": "A12", "undo": "unlink"})
    assert messages is not None
    assert "Koppla bort" in messages["message_sv"]
    assert "gnubok_reconcile_unmatch" in messages["message_en"]
    assert "uncategorize" not in messages["message_en"]

  def test_says_a_storno_of_a_samlingsverifikat_brings_every_row_back(self) -> None:
    messages = match_invoice_tx_already_booked_messages({"voucher": "A12", "undo": "reverse_voucher"})
    assert messages is not None
    assert "alla transaktioner på verifikatet" in messages["message_sv"]
    assert "gnubok_reverse_journal_entry" in messages["message_en"]
    assert "uncategorize" not in messages["message_en"]

  def test_stays_with_the_registry_sentence_when_no_verifikat_is_named_a_failed_read_a_concurrent_booking(self) -> None:
    assert match_invoice_tx_already_booked_messages({"voucher": None, "undo": None}) is None


class TestBankRowAlreadyBookedMessages:
  def test_answers_for_the_two_match_codes_and_for_a_row_only_a_verifikat_names_on_any_booking_door(self) -> None:
    assert bank_row_already_booked_messages("MATCH_INVOICE_TX_ALREADY_BOOKED", {"voucher": "A12", "undo": "uncategorize"}) is not None
    assert bank_row_already_booked_messages("MATCH_SI_TX_ALREADY_BOOKED", {"voucher": "A12", "storno_allowed": True}) is not None
    assert bank_row_already_booked_messages("TRANSACTION_ALREADY_CATEGORIZED", {"voucher": "A12"}) is None
    assert bank_row_already_booked_messages("TRANSACTION_ALREADY_CATEGORIZED", {"journal_entry_id": "je-1", "via": "named"}) is not None
    assert bank_row_already_booked_messages("BULK_BOOK_TX_ALREADY_BOOKED", {"voucher": "A31", "via": "named"}) is not None
    assert bank_row_already_booked_messages("SOME_OTHER_CODE", {"voucher": "A31", "via": "named"}) is None

  def test_names_a_verifikat_booked_from_the_row_but_never_linked_to_it_and_both_ways_on(self) -> None:
    # #203: the row reads as unbooked, so "undo the categorization" leads nowhere.
    messages = bank_row_already_booked_messages("MATCH_INVOICE_TX_ALREADY_BOOKED", {"voucher": "A31", "via": "named", "undo": "reverse_voucher"})
    assert messages is not None
    assert "verifikat A31, som bokfördes från den men aldrig kopplades till den" in messages["message_sv"]
    assert "Matcha manuellt" in messages["message_sv"]
    assert "gnubok_link_transaction_to_journal_entry" in messages["message_en"]
    assert "gnubok_reverse_journal_entry" in messages["message_en"]

    # The categorize and book doors name the verifikat by id only.
    by_id = bank_row_already_booked_messages("TRANSACTION_ALREADY_CATEGORIZED", {"journal_entry_id": "je-1", "via": "named"})
    assert by_id is not None
    assert "ett verifikat, som bokfördes från den" in by_id["message_sv"]
    assert "verifikat je-1" in by_id["message_en"]

  @at_pin("getErrorMessage reads the booked-row sentences")
  def test_reaches_the_ui_in_its_own_language(self) -> None:
    body = {"error": {"code": "MATCH_INVOICE_TX_ALREADY_BOOKED", "details": {"voucher": "A12", "undo": "uncategorize"}}}
    assert "återför A12" in get_error_message(body, locale="sv")
    assert "booked on verifikat A12" in get_error_message(body, locale="en")


class TestTheRegistry:
  @at_pin("BANK_ROW_IGNORED in the registry")
  def test_holds_a_409_for_a_booked_row_and_for_an_ignored_row_in_both_languages(self) -> None:
    for code in ("MATCH_INVOICE_TX_ALREADY_BOOKED", "BANK_ROW_IGNORED"):
      found = get_error_entry(code)
      assert found is not None
      assert found.http_status == 409
      assert found.message_sv
      assert found.message_en
