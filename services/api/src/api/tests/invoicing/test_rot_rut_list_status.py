"""Port of src/lib/invoices/__tests__/rot-rut-list-status.test.ts (17 cases), pure."""

from typing import Any

from api.invoices.rot_rut_list_status import (
  ROT_RUT_LIST_FILTERS,
  matches_rot_rut_list_filter,
  parse_rot_rut_list_filter,
  payout_dialog_type_for,
  rot_rut_list_state_of,
)


def request(status: str, created_at: str = "2026-01-01T00:00:00Z") -> dict[str, Any]:
  return {"id": f"req-{status}", "created_at": created_at, "status": status}


def invoice(*, requests: list[dict[str, Any]] | None = None, **overrides: Any) -> dict[str, Any]:
  row: dict[str, Any] = {
    "status": "paid",
    "deduction_total": 3000,
    "rot_rut_items": [{"request": r} for r in requests] if requests is not None else None,
  }
  row.update(overrides)
  return row


def matching(row: dict[str, Any]) -> list[str]:
  return [f for f in ROT_RUT_LIST_FILTERS if matches_rot_rut_list_filter(row, f)]


class TestRotRutListStateOf:
  def test_reads_the_active_request_as_the_invoice_state(self) -> None:
    assert rot_rut_list_state_of(invoice(requests=[request("submitted")])) == "submitted"
    assert rot_rut_list_state_of(invoice(requests=[request("paid")])) == "paid"
    assert rot_rut_list_state_of(invoice(requests=[request("partially_paid")])) == "partially_paid"

  def test_lets_the_active_request_win_over_historical_avslag_and_cancelled_files(self) -> None:
    rows = [request("rejected", "2026-03-01T00:00:00Z"), request("generated", "2026-02-01T00:00:00Z"), request("cancelled", "2026-04-01T00:00:00Z")]
    assert rot_rut_list_state_of(invoice(requests=rows)) == "generated"

  def test_falls_back_to_the_newest_historical_row_when_nothing_is_active(self) -> None:
    rows = [request("cancelled", "2026-02-01T00:00:00Z"), request("rejected", "2026-03-01T00:00:00Z")]
    assert rot_rut_list_state_of(invoice(requests=rows)) == "rejected"

  def test_reads_postgrest_array_shaped_embeds_too(self) -> None:
    row = {"status": "paid", "deduction_total": 500, "rot_rut_items": [{"request": [request("submitted")]}]}
    assert rot_rut_list_state_of(row) == "submitted"

  def test_marks_a_paid_invoice_with_a_deduction_and_no_request_as_claimable(self) -> None:
    assert rot_rut_list_state_of(invoice(requests=[])) == "claimable"
    assert rot_rut_list_state_of(invoice(rot_rut_items=None)) == "claimable"

  def test_has_nothing_to_say_for_unpaid_invoices_or_invoices_without_a_deduction(self) -> None:
    assert rot_rut_list_state_of(invoice(status="sent")) is None
    assert rot_rut_list_state_of(invoice(status="overdue", deduction_total=3000)) is None
    assert rot_rut_list_state_of(invoice(deduction_total=0)) is None
    assert rot_rut_list_state_of(invoice(deduction_total=None)) is None

  def test_ignores_request_rows_with_an_unknown_status(self) -> None:
    assert rot_rut_list_state_of(invoice(requests=[request("weird")])) == "claimable"


class TestMatchesRotRutListFilter:
  def test_matches_everything_on_all_and_the_exact_state_otherwise(self) -> None:
    assert matching(invoice(requests=[request("submitted")])) == ["all", "submitted"]
    assert matching(invoice(requests=[])) == ["all", "claimable"]
    assert matching(invoice(status="sent", deduction_total=0)) == ["all"]

  def test_does_not_offer_cancelled_as_a_filter_but_still_matches_nothing_but_all_for_it(self) -> None:
    assert "cancelled" not in ROT_RUT_LIST_FILTERS
    assert matching(invoice(requests=[request("cancelled")])) == ["all"]


class TestParseRotRutListFilter:
  def test_accepts_filter_ids_and_rejects_everything_else(self) -> None:
    assert parse_rot_rut_list_filter("submitted") == "submitted"
    assert parse_rot_rut_list_filter("claimable") == "claimable"
    assert parse_rot_rut_list_filter("all") == "all"
    assert parse_rot_rut_list_filter("cancelled") is None
    assert parse_rot_rut_list_filter("") is None
    assert parse_rot_rut_list_filter(None) is None


GRON_LINES = [{"deduction_type": "gron_teknik"}, {"deduction_type": None}]


class TestGronTeknik:
  def test_reads_a_paid_gron_teknik_invoice_without_a_begaran_row_as_etjanst_not_claimable(self) -> None:
    assert rot_rut_list_state_of(invoice(requests=[], deduction_lines=GRON_LINES)) == "etjanst"

  def test_keeps_it_out_of_the_att_begara_filter_and_every_other_filter_but_all(self) -> None:
    assert matching(invoice(requests=[], deduction_lines=GRON_LINES)) == ["all"]
    assert "etjanst" not in ROT_RUT_LIST_FILTERS
    assert parse_rot_rut_list_filter("etjanst") is None

  def test_says_nothing_before_the_customer_has_paid(self) -> None:
    assert rot_rut_list_state_of(invoice(status="sent", deduction_lines=GRON_LINES)) is None

  def test_lets_a_begaran_row_speak_for_it_once_one_exists(self) -> None:
    assert rot_rut_list_state_of(invoice(requests=[request("submitted")], deduction_lines=GRON_LINES)) == "submitted"

  def test_leaves_rot_and_rut_invoices_claimable_with_or_without_their_lines_embedded(self) -> None:
    assert rot_rut_list_state_of(invoice(requests=[], deduction_lines=[{"deduction_type": "rot"}])) == "claimable"
    assert rot_rut_list_state_of(invoice(requests=[], deduction_lines=[{"deduction_type": "rut"}])) == "claimable"
    assert rot_rut_list_state_of(invoice(requests=[])) == "claimable"
    # A mix (refused at creation) is not grön teknik only: the ROT part is still to request with a file.
    mixed = [{"deduction_type": "rot"}, {"deduction_type": "gron_teknik"}]
    assert rot_rut_list_state_of(invoice(requests=[], deduction_lines=mixed)) == "claimable"


def lines(*kinds: str | None) -> dict[str, Any]:
  return {"deduction_lines": [{"deduction_type": k} for k in kinds]}


class TestPayoutDialogTypeFor:
  def test_opens_on_gron_teknik_when_every_deduction_invoice_is_gron_teknik(self) -> None:
    assert payout_dialog_type_for([lines("gron_teknik", None), lines(), lines("gron_teknik")]) == "gron_teknik"

  def test_stays_on_rot_as_soon_as_any_rot_or_rut_invoice_exists_or_none_at_all(self) -> None:
    assert payout_dialog_type_for([lines("gron_teknik"), lines("rut")]) == "rot"
    assert payout_dialog_type_for([lines("rot")]) == "rot"
    assert payout_dialog_type_for([lines(), {"deduction_lines": None}]) == "rot"
    assert payout_dialog_type_for([]) == "rot"
