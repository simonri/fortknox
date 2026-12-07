"""Port of src/lib/errors/__tests__/sie-voucher-delete-refusal.test.ts.

Deleting a verifikation that belongs to an SIE import (PH 212). The voucher DELETE route hands the raw error from
delete_last_voucher to get_error_message; the toast on the voucher page shows the route's text.
  - an imported verifikation: retain_sie_batch_entry refuses (55000). The raw English used to reach the user; now the
    sentence names the undo.
  - a storno of an undone import: retain_sie_undo_reversal refuses (P0001), with a sentence that says why and what to
    do instead.
"""

import re

from api.common.error_messages import get_error_message
from api.tests.platform.errors_at_pin import at_pin

BATCH_REFUSAL = {"code": "55000", "message": "SIE batch entries cannot be deleted; use batch storno", "details": None, "hint": None}
UNDONE_REFUSAL = {"code": "P0001", "message": "Voucher of an undone SIE import cannot be restored; its storno must stay", "details": None, "hint": None}


class TestDeletingAVerifikationOfAnSieImport:
  @at_pin("the SIE import delete refusals")
  def test_names_the_whole_import_undo_for_an_imported_verifikation_never_the_raw_english(self) -> None:
    message = get_error_message(BATCH_REFUSAL, context="journal_entry", status_code=400)
    assert re.match(r"Verifikationen kommer från en SIE-import", message)
    assert "Importhistorik" in message
    assert not re.search(r"batch|storno$", message, re.I)
    assert BATCH_REFUSAL["message"] not in message

  @at_pin("the SIE import delete refusals")
  def test_explains_the_refusal_for_a_storno_of_an_undone_import_and_points_at_a_new_import(self) -> None:
    message = get_error_message(UNDONE_REFUSAL, context="journal_entry", status_code=400)
    assert re.match(r"Verifikationen makulerar en ångrad SIE-import", message)
    assert "Importera/Exportera" in message
    assert "Gör om migrering" in message
    assert UNDONE_REFUSAL["message"] not in message

  @at_pin("the SIE import delete refusals")
  def test_keeps_the_route_sentence_when_the_voucher_page_maps_the_route_body_again(self) -> None:
    route_text = get_error_message(UNDONE_REFUSAL, context="journal_entry", status_code=400)
    assert get_error_message({"error": route_text}, context="journal_entry") == route_text
    batch_text = get_error_message(BATCH_REFUSAL, context="journal_entry", status_code=400)
    assert get_error_message({"error": batch_text}, context="journal_entry") == batch_text

  def test_leaves_the_other_delete_refusals_as_they_were(self) -> None:
    assert (
      get_error_message({"code": "P0001", "message": "Cannot delete voucher in a locked fiscal period"}) == "Verifikationen kan inte raderas: perioden är låst."
    )
