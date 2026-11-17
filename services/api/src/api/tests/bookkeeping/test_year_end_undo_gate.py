"""Port of scripts/__tests__/year-end-undo-gate.test.ts (12 cases): the årsredovisning gate of the administrative
year-end undo (scripts/lib/year-end-undo-gate.ts, api.bookkeeping.year_end_undo.evaluate_year_end_undo_gate)."""

import dataclasses
import re
from typing import Any

import pytest
from api.bookkeeping.year_end_undo import GateSignatureRequest, GateVersion, YearEndUndoGateInput, evaluate_year_end_undo_gate

V2: GateVersion = {"id": "v2", "version_number": 2, "status": "ready_for_signature"}


def request(**overrides: Any) -> GateSignatureRequest:
  base: GateSignatureRequest = {"id": "r1", "status": "pending", "signed_at": None, "annual_report_version_id": "v2"}
  return {**base, **overrides}  # type: ignore[typeddict-item]


def gate_input(**overrides: Any) -> YearEndUndoGateInput:
  base = YearEndUndoGateInput(submissions=[], signature_requests=[], versions=[], agm_date=None, today="2026-09-25")
  return dataclasses.replace(base, **overrides)


class TestEvaluateYearEndUndoGate:
  def test_passes_a_period_with_no_annual_report_state_at_all(self) -> None:
    result = evaluate_year_end_undo_gate(gate_input())
    assert result.blockers == []
    assert result.warnings == []
    assert result.versions_to_supersede == []
    assert result.voided_requests == []

  def test_does_not_block_on_pending_requests_supersedes_their_ready_for_signature_version(self) -> None:
    result = evaluate_year_end_undo_gate(
      gate_input(
        versions=[{"id": "v1", "version_number": 1, "status": "superseded"}, V2],
        signature_requests=[request(id="r1"), request(id="r2")],
      )
    )
    assert result.blockers == []
    assert result.versions_to_supersede == [V2]
    assert [r["id"] for r in result.voided_requests] == ["r1", "r2"]
    assert re.search(r"2 pending signature request\(s\)", " ".join(result.warnings))

  def test_blocks_when_any_signer_has_signed_even_if_the_version_is_not_fully_signed(self) -> None:
    result = evaluate_year_end_undo_gate(
      gate_input(versions=[V2], signature_requests=[request(id="r1", status="signed", signed_at="2026-09-23T10:00:00Z"), request(id="r2")])
    )
    assert len(result.blockers) == 1
    assert re.search(r"already signed", result.blockers[0])

  def test_treats_a_set_signed_at_as_signed_regardless_of_status(self) -> None:
    result = evaluate_year_end_undo_gate(gate_input(signature_requests=[request(signed_at="2026-09-23T10:00:00Z")]))
    assert re.search(r"already signed", result.blockers[0])

  @pytest.mark.parametrize("status", ["signed", "filed", "registered"])
  def test_blocks_on_a_binding_version(self, status: str) -> None:
    result = evaluate_year_end_undo_gate(gate_input(versions=[{"id": "v3", "version_number": 3, "status": status}]))
    assert result.blockers == [f"årsredovisning version 3 is {status}: refuse to reopen"]

  def test_blocks_on_any_submission_row_whatever_its_status(self) -> None:
    result = evaluate_year_end_undo_gate(gate_input(submissions=[{"id": "s1", "status": "draft"}]))
    assert re.search(r"submission exists .*status: draft", result.blockers[0])

  def test_does_not_block_on_draft_or_superseded_versions_and_does_not_supersede_them(self) -> None:
    result = evaluate_year_end_undo_gate(
      gate_input(versions=[{"id": "v1", "version_number": 1, "status": "draft"}, {"id": "v2", "version_number": 2, "status": "superseded"}])
    )
    assert result.blockers == []
    assert result.versions_to_supersede == []

  def test_keeps_unbound_pending_roster_slots_and_declined_requests_with_a_note(self) -> None:
    result = evaluate_year_end_undo_gate(
      gate_input(signature_requests=[request(id="roster", annual_report_version_id=None), request(id="no", status="declined")])
    )
    assert result.blockers == []
    assert result.voided_requests == []
    assert re.search(r"1 unbound pending signer slot", " ".join(result.warnings))
    assert re.search(r"1 declined signature request", " ".join(result.warnings))

  def test_does_not_void_pending_requests_bound_to_a_version_that_is_already_superseded(self) -> None:
    result = evaluate_year_end_undo_gate(gate_input(versions=[{"id": "v2", "version_number": 2, "status": "superseded"}], signature_requests=[request()]))
    assert result.voided_requests == []

  def test_warns_without_blocking_when_an_agm_date_on_or_before_today_is_recorded(self) -> None:
    past = evaluate_year_end_undo_gate(gate_input(agm_date="2026-09-24"))
    assert past.blockers == []
    assert re.search(r"årsstämma date \(2026-09-24\)", " ".join(past.warnings))

    future = evaluate_year_end_undo_gate(gate_input(agm_date="2026-10-30"))
    assert future.warnings == []
