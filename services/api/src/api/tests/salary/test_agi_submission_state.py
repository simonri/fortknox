"""Port of src/lib/salary/__tests__/agi-submission-state.test.ts (34 cases): the run-scoped AGI filing state, the
correction run sharing its period with a filed run, the receipt served from agi_declarations, and the run page / AGI
panel derivations pinned against the correction timeline."""

from typing import Any

from api.salary.agi_submission_state import derive_agi_filing_state, resolve_run_agi_kvittensnummer, resolve_run_agi_submission

ORIGINAL_ID = "11111111-1111-4111-8111-111111111111"
CORRECTION_ID = "22222222-2222-4222-8222-222222222222"


class TestDeriveAgiFilingState:
  bare: dict[str, Any] = {"agi_generated_at": None, "agi_submitted_at": None}
  generated: dict[str, Any] = {"agi_generated_at": "2026-07-13T09:48:58Z", "agi_submitted_at": None}

  def test_returns_none_when_nothing_has_happened(self) -> None:
    assert derive_agi_filing_state(self.bare, None) == "none"
    assert derive_agi_filing_state(self.bare, {}) == "none"

  def test_returns_generated_when_only_the_xml_exists(self) -> None:
    assert derive_agi_filing_state(self.generated, None) == "generated"

  def test_follows_the_submission_record_through_the_filing_steps(self) -> None:
    assert derive_agi_filing_state(self.generated, {"status": "underlag_submitted"}) == "underlag_submitted"
    assert derive_agi_filing_state(self.generated, {"status": "awaiting_signing"}) == "awaiting_signing"
    assert derive_agi_filing_state(self.generated, {"status": "signed"}) == "signed"

  def test_treats_a_rejected_underlag_as_back_to_generated(self) -> None:
    assert derive_agi_filing_state(self.generated, {"status": "underlag_rejected"}) == "generated"

  def test_a_rejected_underlag_with_no_generated_xml_falls_back_to_none(self) -> None:
    assert derive_agi_filing_state(self.bare, {"status": "underlag_rejected"}) == "none"

  def test_run_agi_submitted_at_is_authoritative_over_a_stale_record(self) -> None:
    filed = {"agi_generated_at": "2026-07-13T09:48:58Z", "agi_submitted_at": "2026-07-13T10:02:11Z"}
    assert derive_agi_filing_state(filed, None) == "signed"
    assert derive_agi_filing_state(filed, {"status": "awaiting_signing"}) == "signed"
    assert derive_agi_filing_state(filed, {"status": "underlag_submitted"}) == "signed"

  def test_a_signed_record_counts_before_the_run_row_is_stamped(self) -> None:
    assert derive_agi_filing_state(self.generated, {"status": "signed", "kvittensnummer": "abc-123"}) == "signed"


# T0 original generates XML, T1 original signs (K1), T2 correction generates XML, T3 correction signs (K2).
T0 = "2026-07-13T09:00:00Z"
T1 = "2026-07-13T10:00:00Z"
T2 = "2026-07-20T11:00:00Z"
T3 = "2026-07-20T12:00:00Z"


class TestCorrectionRunInTheSamePeriod:
  original_signed: dict[str, Any] = {"status": "signed", "kvittensnummer": "K1", "signeradTid": T1, "updatedAt": T1}
  original_filed: dict[str, Any] = {"id": ORIGINAL_ID, "agi_generated_at": T0, "agi_submitted_at": T1}
  correction_filed: dict[str, Any] = {"id": CORRECTION_ID, "agi_generated_at": T2, "agi_submitted_at": T3}
  correction_signed: dict[str, Any] = {"status": "signed", "kvittensnummer": "K2", "signeradTid": T3, "updatedAt": T3}

  def test_the_original_run_shows_done_with_its_own_kvittens(self) -> None:
    assert derive_agi_filing_state(self.original_filed, self.original_signed) == "signed"
    assert resolve_run_agi_kvittensnummer(self.original_filed, self.original_signed) == "K1"

  def test_a_correction_run_opened_afterwards_is_not_done_and_shows_no_kvittens(self) -> None:
    correction = {"id": CORRECTION_ID, "agi_generated_at": None, "agi_submitted_at": None}
    assert derive_agi_filing_state(correction, self.original_signed) == "none"
    assert resolve_run_agi_kvittensnummer(correction, self.original_signed) is None
    assert resolve_run_agi_submission(correction, self.original_signed) is None

  def test_a_correction_run_that_regenerated_its_xml_sits_at_generated(self) -> None:
    correction = {"id": CORRECTION_ID, "agi_generated_at": T2, "agi_submitted_at": None}
    assert derive_agi_filing_state(correction, self.original_signed) == "generated"
    assert resolve_run_agi_kvittensnummer(correction, self.original_signed) is None

  def test_the_correction_advances_on_its_own_underlag_matched_by_salary_run_id(self) -> None:
    correction = {"id": CORRECTION_ID, "agi_generated_at": T2, "agi_submitted_at": None}
    underlag = {"status": "underlag_submitted", "salaryRunId": CORRECTION_ID, "inlamningId": 4711, "updatedAt": T2}
    assert derive_agi_filing_state(correction, underlag) == "underlag_submitted"
    assert derive_agi_filing_state(self.original_filed, underlag) == "signed"
    assert resolve_run_agi_submission(self.original_filed, underlag) is None

  def test_an_underlag_posted_by_the_original_does_not_advance_the_correction(self) -> None:
    correction = {"id": CORRECTION_ID, "agi_generated_at": T2, "agi_submitted_at": None}
    underlag = {"status": "underlag_submitted", "salaryRunId": ORIGINAL_ID, "inlamningId": 4711, "updatedAt": T0}
    assert derive_agi_filing_state(correction, underlag) == "generated"

  def test_the_awaiting_signing_record_from_the_original_does_not_reach_the_correction(self) -> None:
    awaiting = {"status": "awaiting_signing", "signeringslank": "https://sso.skatteverket.se/…", "updatedAt": T1}
    correction = {"id": CORRECTION_ID, "agi_generated_at": T2, "agi_submitted_at": None}
    assert derive_agi_filing_state(correction, awaiting) == "generated"
    assert derive_agi_filing_state(correction, {**awaiting, "updatedAt": T2}) == "awaiting_signing"

  def test_the_correction_run_filed_shows_its_own_kvittens(self) -> None:
    assert derive_agi_filing_state(self.correction_filed, self.correction_signed) == "signed"
    assert resolve_run_agi_kvittensnummer(self.correction_filed, self.correction_signed) == "K2"

  def test_two_runs_in_the_same_month_never_share_a_kvittensnummer(self) -> None:
    assert resolve_run_agi_kvittensnummer(self.correction_filed, self.correction_signed) == "K2"
    assert resolve_run_agi_kvittensnummer(self.original_filed, self.correction_signed) is None
    assert derive_agi_filing_state(self.original_filed, self.correction_signed) == "signed"
    assert resolve_run_agi_kvittensnummer(self.original_filed, self.original_signed) == "K1"
    assert resolve_run_agi_kvittensnummer(self.correction_filed, self.original_signed) is None

  def test_tolerates_the_timestamptz_round_trip_format(self) -> None:
    filed = {"id": ORIGINAL_ID, "agi_generated_at": "2026-07-13T09:00:00+00:00", "agi_submitted_at": "2026-07-13T10:00:00+00:00"}
    assert resolve_run_agi_kvittensnummer(filed, self.original_signed) == "K1"


class TestResolveRunAgiSubmission:
  def test_ignores_an_empty_or_absent_record(self) -> None:
    run = {"id": "r1", "agi_generated_at": "2026-07-13T09:00:00Z", "agi_submitted_at": None}
    assert resolve_run_agi_submission(run, None) is None
    assert resolve_run_agi_submission(run, {}) is None

  def test_requires_an_id_on_the_run_to_honour_a_salary_run_id_match(self) -> None:
    run = {"agi_generated_at": "2026-07-13T09:00:00Z", "agi_submitted_at": None}
    assert resolve_run_agi_submission(run, {"status": "underlag_submitted", "salaryRunId": "r1"}) is None

  def test_keeps_a_record_with_no_updated_at_when_the_run_has_generated_its_xml(self) -> None:
    run = {"id": "r1", "agi_generated_at": "2026-07-13T09:00:00Z", "agi_submitted_at": None}
    record = {"status": "awaiting_signing"}
    assert resolve_run_agi_submission(run, record) is record

  def test_accepts_a_signed_record_with_no_signerad_tid_on_a_filed_run(self) -> None:
    run = {"id": "r1", "agi_generated_at": "2026-07-13T09:00:00Z", "agi_submitted_at": "2026-07-13T10:00:00Z"}
    record = {"status": "signed", "kvittensnummer": "K1", "updatedAt": "2026-07-13T10:00:05Z"}
    assert resolve_run_agi_kvittensnummer(run, record) == "K1"

  def test_ignores_an_unparseable_timestamp_rather_than_dropping_the_record(self) -> None:
    run = {"id": "r1", "agi_generated_at": "not-a-date", "agi_submitted_at": None}
    assert resolve_run_agi_submission(run, {"status": "awaiting_signing", "updatedAt": "2026-07-13T10:00:00Z"}) is None


class TestReceiptServedFromAgiDeclarations:
  filed_run: dict[str, Any] = {"id": "r1", "agi_generated_at": "2026-07-13T09:00:00Z", "agi_submitted_at": "2026-07-14T08:30:00+00:00"}

  def test_the_run_whose_stamp_matches_signerad_tid_owns_the_receipt(self) -> None:
    record = {
      "status": "signed",
      "kvittensnummer": "K1",
      "signeradAv": "191212121212",
      "signeradTid": "2026-07-14T08:30:00Z",
      "submittedAt": "2026-07-14T08:30:00+00:00",
      "submittedAtEstimated": False,
      "updatedAt": "2026-07-14T08:30:00+00:00",
      "source": "declaration",
    }
    assert resolve_run_agi_submission(self.filed_run, record) is record
    assert resolve_run_agi_kvittensnummer(self.filed_run, record) == "K1"
    assert derive_agi_filing_state(self.filed_run, record) == "signed"

  def test_without_signerad_tid_the_reconciliation_stamp_decides(self) -> None:
    estimated = {
      "status": "signed",
      "kvittensnummer": "K1",
      "signeradAv": "191212121212",
      "submittedAt": "2026-07-14T08:30:00+00:00",
      "submittedAtEstimated": True,
      "updatedAt": "2026-07-14T08:30:00+00:00",
      "source": "declaration",
    }
    assert resolve_run_agi_submission(self.filed_run, estimated) is estimated
    other_run = {**self.filed_run, "agi_submitted_at": "2026-06-01T10:00:00Z"}
    assert resolve_run_agi_submission(other_run, estimated) is None
    assert resolve_run_agi_kvittensnummer(other_run, estimated) is None

  def test_a_correction_generated_after_the_receipt_does_not_inherit_it(self) -> None:
    record = {
      "status": "signed",
      "kvittensnummer": "K1",
      "signeradTid": "2026-07-14T08:30:00Z",
      "submittedAt": "2026-07-14T08:30:00+00:00",
      "updatedAt": "2026-07-14T08:30:00+00:00",
      "source": "declaration",
    }
    correction = {"id": "r2", "agi_generated_at": "2026-07-20T09:00:00Z", "agi_submitted_at": None}
    assert resolve_run_agi_submission(correction, record) is None
    assert derive_agi_filing_state(correction, record) == "generated"
    assert resolve_run_agi_kvittensnummer(self.filed_run, record) == "K1"


class TestThePeriodsRecordedReceipts:
  """agi_kvittenser: the original filed and was signed on 14 July, the correction for the same month on 2 August, and
  the period record has moved on to it."""

  original: dict[str, Any] = {"id": "r1", "agi_generated_at": "2026-07-13T09:00:00Z", "agi_submitted_at": "2026-07-14T08:30:00+00:00"}
  correction: dict[str, Any] = {"id": "r2", "agi_generated_at": "2026-08-01T09:00:00Z", "agi_submitted_at": "2026-08-02T09:00:00+00:00"}
  period_record: dict[str, Any] = {
    "status": "signed",
    "kvittensnummer": "K2",
    "signeradAv": "191212121212",
    "signeradTid": "2026-08-02T09:00:00Z",
    "submittedAt": "2026-08-02T09:00:00+00:00",
    "submittedAtEstimated": False,
    "source": "declaration",
    "receipts": [
      {"kvittensnummer": "K2", "signeradAv": "191212121212", "signeradTid": "2026-08-02T09:00:00Z"},
      {"kvittensnummer": "K1", "signeradAv": "197001011234", "signeradTid": "2026-07-14T08:30:00Z"},
    ],
  }

  def test_the_original_of_a_corrected_month_shows_its_own_kvittens(self) -> None:
    assert resolve_run_agi_kvittensnummer(self.original, self.period_record) == "K1"
    assert resolve_run_agi_submission(self.original, self.period_record) == {
      "status": "signed",
      "kvittensnummer": "K1",
      "signeradAv": "197001011234",
      "signeradTid": "2026-07-14T08:30:00Z",
      "submittedAt": "2026-07-14T08:30:00Z",
      "submittedAtEstimated": False,
      "source": "declaration",
    }

  def test_the_correction_keeps_the_period_record_without_the_periods_receipt_list(self) -> None:
    own = resolve_run_agi_submission(self.correction, self.period_record)
    assert own == {k: v for k, v in self.period_record.items() if k != "receipts"}

  def test_a_run_that_has_not_filed_owns_no_recorded_receipt(self) -> None:
    unfiled = {"id": "r3", "agi_generated_at": "2026-08-05T09:00:00Z", "agi_submitted_at": None}
    assert resolve_run_agi_submission(unfiled, {"receipts": self.period_record["receipts"]}) is None

  def test_a_filed_run_whose_signing_moment_matches_no_recorded_receipt_shows_no_number(self) -> None:
    stamped_elsewhere = {**self.original, "agi_submitted_at": "2026-07-20T10:00:00+00:00"}
    assert resolve_run_agi_kvittensnummer(stamped_elsewhere, self.period_record) is None


def _panel_view(run: dict[str, Any], submission: dict[str, Any] | None) -> dict[str, Any]:
  """AGIPanel: the in-flight machine is PERIOD-scoped (Skatteverket locks a period), the receipt RUN-scoped."""
  own = resolve_run_agi_submission(run, submission)
  status = submission.get("status") if submission else None
  return {
    "awaitingSigning": status == "awaiting_signing",
    "underlagSubmitted": status == "underlag_submitted",
    "isSigned": (own or {}).get("status") == "signed" or bool(run.get("agi_submitted_at")),
    "kvittens": (own or {}).get("kvittensnummer"),
    "signeradAv": (own or {}).get("signeradAv"),
  }


def _rail_agi_step(run: dict[str, Any], submission: dict[str, Any] | None) -> dict[str, Any]:
  """The run's AGI step: a kvittens is attributed only to a signed declaration."""
  state = derive_agi_filing_state(run, submission)
  return {"state": state, "kvittens": resolve_run_agi_kvittensnummer(run, submission) if state == "signed" else None}


class TestRunPageAndAgiPanelDerivations:
  original_filed: dict[str, Any] = {"id": ORIGINAL_ID, "agi_generated_at": T0, "agi_submitted_at": T1}
  signed_k1: dict[str, Any] = {"status": "signed", "kvittensnummer": "K1", "signeradAv": "199001011234", "signeradTid": T1, "updatedAt": T1}
  signed_k2: dict[str, Any] = {"status": "signed", "kvittensnummer": "K2", "signeradAv": "199001011234", "signeradTid": T3, "updatedAt": T3}

  def test_state_1_the_original_before_any_correction_shows_its_receipt(self) -> None:
    assert _panel_view(self.original_filed, self.signed_k1) == {
      "awaitingSigning": False,
      "underlagSubmitted": False,
      "isSigned": True,
      "kvittens": "K1",
      "signeradAv": "199001011234",
    }
    assert _rail_agi_step(self.original_filed, self.signed_k1) == {"state": "signed", "kvittens": "K1"}

  def test_state_2_a_correction_with_no_xml_is_not_filed_and_offers_the_actions(self) -> None:
    correction = {"id": CORRECTION_ID, "agi_generated_at": None, "agi_submitted_at": None}
    assert _panel_view(correction, self.signed_k1) == {
      "awaitingSigning": False,
      "underlagSubmitted": False,
      "isSigned": False,
      "kvittens": None,
      "signeradAv": None,
    }
    assert _rail_agi_step(correction, self.signed_k1) == {"state": "none", "kvittens": None}

  def test_state_3_a_filed_correction_shows_its_own_kvittens_never_k1(self) -> None:
    correction_filed = {"id": CORRECTION_ID, "agi_generated_at": T2, "agi_submitted_at": T3}
    assert _panel_view(correction_filed, self.signed_k2)["kvittens"] == "K2"
    assert _panel_view(correction_filed, self.signed_k2)["isSigned"] is True
    assert _rail_agi_step(correction_filed, self.signed_k2) == {"state": "signed", "kvittens": "K2"}

  def test_state_4_the_original_after_the_correction_filed_stays_filed_without_k2(self) -> None:
    view = _panel_view(self.original_filed, self.signed_k2)
    assert view["isSigned"] is True
    assert view["kvittens"] is None
    assert view["signeradAv"] is None
    assert _rail_agi_step(self.original_filed, self.signed_k2) == {"state": "signed", "kvittens": None}

  def test_the_ordinary_single_run_month_is_untouched_at_every_step(self) -> None:
    run = {"id": ORIGINAL_ID, "agi_generated_at": T0, "agi_submitted_at": None}
    assert _rail_agi_step({**run, "agi_generated_at": None}, None)["state"] == "none"
    assert _rail_agi_step(run, None)["state"] == "generated"

    underlag = {"status": "underlag_submitted", "salaryRunId": ORIGINAL_ID, "inlamningId": 4711, "updatedAt": T0}
    assert _panel_view(run, underlag)["underlagSubmitted"] is True
    assert _rail_agi_step(run, underlag)["state"] == "underlag_submitted"

    awaiting = {"status": "awaiting_signing", "signeringslank": "https://sso.skatteverket.se/x", "updatedAt": T1}
    assert _panel_view(run, awaiting)["awaitingSigning"] is True
    assert _rail_agi_step(run, awaiting)["state"] == "awaiting_signing"

    filed = {**run, "agi_submitted_at": T1}
    assert _panel_view(filed, self.signed_k1)["kvittens"] == "K1"
    assert _rail_agi_step(filed, self.signed_k1) == {"state": "signed", "kvittens": "K1"}

  def test_keeps_the_stale_draft_recovery_reachable_when_the_run_regenerates_its_xml(self) -> None:
    run = {"id": ORIGINAL_ID, "agi_generated_at": T2, "agi_submitted_at": None}
    locked_draft = {"status": "awaiting_signing", "signeringslank": "https://sso.skatteverket.se/x", "updatedAt": T1}
    assert resolve_run_agi_submission(run, locked_draft) is None
    assert _panel_view(run, locked_draft)["awaitingSigning"] is True
    assert _panel_view(run, locked_draft)["isSigned"] is False
