"""Port of src/lib/errors/__tests__/bank-row-already-booked-at-posting.test.ts.

#205: guard_bank_row_single_booking refuses a verifikat whose bank row another posted verifikat already books, raised
by name with PT409 (20261113133511). Every booking door posts through the engine, which wraps the refusal in a
BookkeepingDatabaseError; the person must read what was refused, not the generic "reload the page" conflict.
"""

from api.bookkeeping.service import BookkeepingDatabaseError
from api.common.error_messages import get_error_message
from api.common.errors import get_structured_error
from api.common.structured_errors import conflict_code, get_error_entry
from api.tests.platform.errors_at_pin import at_pin

SV = (
  "Transaktionen är redan bokförd på en annan verifikation, så ingenting bokfördes. Ladda om sidan. Står transaktionen "
  "ändå kvar som obokförd är verifikationen bokförd från den men aldrig kopplad till den: koppla den under Avstämning, "
  "Matcha manuellt, eller återför den (storno)."
)


@at_pin("BANK_ROW_ALREADY_BOOKED in the registry and the readers")
class TestBankRowAlreadyBookedTheRefusalWhereTheVerifikatIsPosted:
  def test_is_a_registered_database_conflict_its_own_code_a_409(self) -> None:
    assert conflict_code("BANK_ROW_ALREADY_BOOKED") == "BANK_ROW_ALREADY_BOOKED"
    found = get_error_entry("BANK_ROW_ALREADY_BOOKED")
    assert found is not None
    assert (found.http_status, found.message_sv) == (409, SV)

  def test_reaches_the_person_through_the_engines_commit_error_in_swedish_and_english(self) -> None:
    err = BookkeepingDatabaseError("commit_entry", "BANK_ROW_ALREADY_BOOKED", "PT409")
    assert err.code == "BANK_ROW_ALREADY_BOOKED"
    assert get_structured_error(err).code == "BANK_ROW_ALREADY_BOOKED"
    assert get_error_message(err, context="transaction") == SV
    assert "The bank transaction is already booked on another voucher, so nothing was booked." in get_error_message(
      err, context="transaction", locale="en"
    )

  def test_reads_the_same_from_the_raw_database_error_a_direct_rpc_answers_with(self) -> None:
    raw = {"code": "PT409", "message": "BANK_ROW_ALREADY_BOOKED", "details": '{"transaction_id":"t","journal_entry_id":"j"}', "hint": None}
    assert get_structured_error(raw).code == "BANK_ROW_ALREADY_BOOKED"
    assert get_error_message(raw) == SV
