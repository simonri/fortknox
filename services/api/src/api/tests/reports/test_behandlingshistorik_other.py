"""Port of src/lib/reports/__tests__/behandlingshistorik.test.ts, the events from beside the audit log: program versions,
collection cases, SIE imports and the decisions read as receipts."""

from datetime import UTC, datetime, timedelta
from typing import Any

from api.agent.suggestion_log.receipts import ReceiptContext, build_decision_receipts
from api.reports.behandlingshistorik_imports import sie_import_events
from api.reports.behandlingshistorik_other import app_release_event, app_release_events, collection_case_events, collection_decision_event, decision_events
from api.tests.reports.behandlingshistorik_rows import USER_ACTOR, has


class TestAppReleases:
  @staticmethod
  def release(version: str, at: str, source: str = "runtime") -> dict[str, Any]:
    return {"version": version, "first_seen_at": at, "source": source}

  def test_dates_a_program_version_as_a_system_event_with_no_human_actor(self) -> None:
    event = app_release_event(self.release("b643e6ce6d44", "2026-03-10T10:00:00.000Z"))
    assert has(event, category="ovrigt", code="system.release", object="b643e6ce6d44", event="Ny programversion i drift")
    assert event["actor"] == {"type": "system", "user_id": None, "actor_label": None}

  def test_names_a_non_runtime_source(self) -> None:
    assert app_release_event(self.release("aaaaaaaaaaaa", "2026-03-10T10:00:00.000Z", "backfill"))["details"] == ["Källa: backfill"]

  def test_keeps_a_single_deploy_as_a_single_named_version(self) -> None:
    [event] = app_release_events([self.release("aaaaaaaaaaaa", "2026-03-10T08:00:00.000Z")])
    assert has(event, code="system.release", object="aaaaaaaaaaaa")

  def test_collapses_a_day_of_deploys_into_one_event_that_names_every_build(self) -> None:
    versions = ["a1", "b2", "c3", "d4", "e5", "f6", "g7"]
    [event] = app_release_events([self.release(v, f"2026-03-10T0{hour}:00:00.000Z") for hour, v in enumerate(versions, 1)])
    assert has(event, code="system.release.bulk", object="7 versioner", count=7, details=["a1, b2, c3, d4, e5, f6, g7"])

  def test_a_year_of_deploys_stays_one_event_per_day(self) -> None:
    start = datetime(2026, 1, 1, 9, tzinfo=UTC)
    rows = [self.release(f"v{day}-{n}", (start + timedelta(days=day)).isoformat()) for day in range(365) for n in range(19)]
    assert len(app_release_events(rows)) == 365

  def test_groups_on_the_swedish_calendar_day(self) -> None:
    # Stockholm is UTC+2 in July: 21:00Z is the 10th at 23:00 and 23:00Z already the 11th.
    rows = [self.release("beforemidnight", "2026-07-10T21:00:00.000Z"), self.release("aftermidnight", "2026-07-10T23:00:00.000Z")]
    assert [event["object"] for event in app_release_events(rows)] == ["beforemidnight", "aftermidnight"]


CASE = {
  "id": "case-1",
  "submission_status": "registered",
  "opened_by": "user-1",
  "opened_at": "2026-03-01T09:00:00.000Z",
  "closed_at": "2026-04-02T07:00:00.000Z",
  "close_reason": "paid",
  "provider_case_number": "205506",
  "invoice_number": "1042",
}


class TestCollectionCases:
  def test_lists_a_handover_by_the_person_who_made_it_and_the_provider_closing_the_case(self) -> None:
    opened, closed = collection_case_events(CASE)
    assert has(opened, code="collection_case.handed_over", category="ovrigt", event="Faktura lämnad till inkasso", object="Faktura 1042")
    assert has(opened, actor=USER_ACTOR, source="collection_case")
    assert opened["details"] == ["Ärendenummer: 205506", "Fortknox skickar inga egna påminnelser för fakturan medan ärendet är öppet"]
    assert has(closed, code="collection_case.closed", occurred_at="2026-04-02T07:00:00.000Z", details=["Orsak: betald"])
    assert closed["actor"]["type"] == "system"

  def test_leaves_out_a_handover_that_never_reached_the_provider(self) -> None:
    assert collection_case_events({**CASE, "submission_status": "failed"}) == []
    assert collection_case_events({**CASE, "submission_status": "preparing", "closed_at": None}) == []
    assert len(collection_case_events({**CASE, "submission_status": "submitted", "closed_at": None})) == 1

  def test_a_case_whose_invoice_has_no_number_is_a_faktura(self) -> None:
    """The TS case is "reads the invoice number from either embed shape"; the join has one shape."""
    assert collection_case_events({**CASE, "invoice_number": "7"})[0]["object"] == "Faktura 7"
    assert collection_case_events({**CASE, "invoice_number": None})[0]["object"] == "Faktura"

  def test_names_a_decision_who_took_it_and_what_was_checked_first(self) -> None:
    row = {"id": "ev-1", "occurred_at": "2026-03-20T10:00:00.000Z", "label": "approve_step", "actor_user_id": "user-2"}
    raw = {"action": "approve_step", "channel": "agent", "bank_checked_at": "2026-03-20T09:59:00.000Z", "bank_attested": False}
    event = collection_decision_event({**row, "raw": raw}, CASE)
    assert has(event, code="collection_case.decision", event="Inkassoärende: nästa steg godkänt", object="Faktura 1042")
    assert event["actor"]["user_id"] == "user-2"
    assert event["details"] == ["Banken kontrollerad: ingen obokförd inbetalning", "Föreslaget av en agent eller API-nyckel"]
    withdrawn = collection_decision_event({**row, "label": "withdraw", "raw": {"action": "withdraw", "withdraw_fee_acknowledged": True}}, None)
    assert has(withdrawn, event="Inkassoärende: ärendet återkallat", object="Faktura")
    assert withdrawn["details"] == ["Användaren godkände att återkallelsen kan kosta en avgift"]


COMPLETED_JOB = {"job_state": "completed", "job_kind": "import", "job_phase": "finalize", "undone_at": None}
UNDONE_JOB = {
  "job_state": "undone",
  "job_kind": "import",
  "job_phase": "undo",
  "status": "replaced",
  "replaced_at": None,
  "undone_at": "2026-02-10T08:30:00.000Z",
  "execution_actor_id": "user-4",
  "undo_actor_type": "api_key",
  "undo_actor_label": "SIE undo: Byrånyckel",
}
"""The same job after undo_sie_import_chunk took its last chunk: status 'replaced', replaced_at never set."""

IMPORTED_AT, CREATED_AT, UNDONE_AT = "2026-01-05T10:00:00.000Z", "2026-01-05T09:55:00.000Z", "2026-02-10T08:30:00.000Z"
IMPORTED = ("sie:s1", IMPORTED_AT, "sie_import.completed", "SIE-fil importerad")
STARTED = ("sie:s1", CREATED_AT, "sie_import.started", "SIE-import påbörjad")
REPAIR = "Granskad rättelse av dubbla SIE-verifikationer"


def sie_events(*parts: dict[str, Any], **values: Any) -> Any:
  row = {
    "id": "s1",
    "user_id": "user-3",
    "filename": "bokio.se",
    "sie_type": 4,
    "fiscal_year_start": "2025-01-01",
    "fiscal_year_end": "2025-12-31",
    "accounts_count": 120,
    "transactions_count": 900,
    "status": "completed",
    "error_message": None,
    "imported_at": IMPORTED_AT,
    "created_at": CREATED_AT,
    "replaced_at": None,
  }
  for part in (*parts, values):
    row |= part
  return sie_import_events(row)


def summary(events: Any) -> list[tuple[str, str, str, str]]:
  return [(e["id"], e["occurred_at"], e["code"], e["event"]) for e in events]


def codes(events: Any) -> list[str]:
  return [event["code"] for event in events]


def removal(**plan: Any) -> dict[str, Any]:
  """What support_remove_undone_sie_import leaves on the undone import, as read from job_result."""
  series = {
    "series": "A",
    "mode": "renumber",
    "removed_numbers": [{"from": 1, "to": 800}],
    "renumbered": 558,
    "renumbered_from": {"from": 801, "to": 1358},
    "renumbered_to": {"from": 1, "to": 558},
    "gap_explanations": [],
    **plan,
  }
  return {
    "removed_at": "2027-03-02T09:00:00.000Z",
    "fiscal_period_id": "period-1",
    "imported_verifikat": 400,
    "stornos": 400,
    "reason": "Den första importen var ofullständig.",
    "actor_label": "Support: Anna",
    "series": [series],
  }


class TestSieImportEvents:
  def test_a_completed_durable_import_is_imported_at_imported_at(self) -> None:
    events = sie_events(COMPLETED_JOB)
    assert summary(events) == [IMPORTED]
    assert events[0]["details"] == ["Filtyp: SIE4", "Räkenskapsår: 2025-01-01 till 2025-12-31", "120 konton, 900 transaktioner"]

  def test_an_undone_import_is_imported_then_undone_by_storno_by_who_asked(self) -> None:
    events = sie_events(UNDONE_JOB)
    undone = "SIE-import ångrad (importerade verifikationer makulerade med vändningsverifikationer (storno))"
    assert summary(events) == [IMPORTED, ("sie:s1:undone", UNDONE_AT, "sie_import.undone", undone)]
    assert events[1]["actor"] == {"type": "api_key", "user_id": "user-4", "actor_label": "SIE undo: Byrånyckel"}
    # The import itself stays the importer's.
    assert events[0]["actor"] == {"type": "user", "user_id": "user-3", "actor_label": None}

  def test_an_import_support_removed_says_what_was_renumbered(self) -> None:
    events = sie_events(UNDONE_JOB, support_removal=removal())
    assert codes(events) == ["sie_import.completed", "sie_import.undone", "sie_import.removed"]
    assert has(
      events[2],
      id="sie:s1:removed",
      occurred_at="2027-03-02T09:00:00.000Z",
      category="import",
      event="Ångrad SIE-import borttagen ur bokföringen av support",
      object="bokio.se",
      actor={"type": "system", "user_id": None, "actor_label": "Support: Anna"},
      details=[
        "Raderade: 400 importerade verifikationer och 400 vändningsverifikationer (A1-A800)",
        "Serie A: A801-A1358 omnumrerade till A1-A558, det tidigare systemets nummer",
        "Skäl: Den första importen var ofullständig.",
      ],
    )

  def test_a_removal_that_renumbered_nothing_explained_the_freed_numbers_as_a_gap(self) -> None:
    gap = [{"gap_start": 1, "gap_end": 800}]
    plan = removal(mode="gap_explanations", renumbered=0, renumbered_from=None, renumbered_to=None, gap_explanations=gap)
    details = sie_events(UNDONE_JOB, support_removal=plan)[2]["details"]
    assert details[1] == "Serie A: inte omnumrerad, de borttagna numren är förklarade som lucka (A1-A800)"

  def test_names_the_user_when_the_undo_recorded_no_credential(self) -> None:
    _, undo = sie_events(UNDONE_JOB, undo_actor_type=None, undo_actor_label=None)
    assert undo["actor"] == {"type": "user", "user_id": "user-4", "actor_label": None}

  def test_an_undo_before_the_time_was_recorded_happened_without_an_invented_time(self) -> None:
    events = sie_events(UNDONE_JOB, undone_at=None)
    assert summary(events) == [IMPORTED]
    assert events[0]["details"][-1] == (
      "Senare ångrad: importerade verifikationer makulerade med vändningsverifikationer (storno). Tidpunkten för ångringen finns inte registrerad."
    )

  def test_an_undo_in_progress_is_the_import_with_the_undo_pending(self) -> None:
    for state in ("undoing", "reconciling", "paused"):
      events = sie_events(COMPLETED_JOB, job_state=state, job_phase="undo")
      assert codes(events) == ["sie_import.completed"]
      assert events[0]["details"][-1] == "Ångring pågår: importerade verifikationer makuleras med vändningsverifikationer (storno)"

  def test_an_import_undone_before_it_completed_is_started_then_undone(self) -> None:
    events = sie_events(UNDONE_JOB, imported_at=None)
    assert summary(events)[0] == STARTED
    assert has(events[1], code="sie_import.undone", occurred_at=UNDONE_AT)

  def test_a_running_import_is_started_and_a_failed_one_failed_with_the_error(self) -> None:
    running = sie_events(job_state="running", job_kind="import", job_phase="vouchers", status="pending", imported_at=None)
    assert summary(running) == [STARTED]
    failure = {"status": "failed", "imported_at": None, "error_message": "Obalanserad verifikation"}
    [failed] = sie_events(failure, job_state="failed", job_kind="import", job_phase="prepare")
    assert has(failed, code="sie_import.failed", event="SIE-import misslyckades", occurred_at=CREATED_AT)
    assert failed["details"][-1] == "Fel: Obalanserad verifikation"

  def test_a_completed_job_is_completed_whatever_status_a_reset_wrote(self) -> None:
    assert codes(sie_events(COMPLETED_JOB, status="undone", replaced_at="2026-03-01T12:00:00.000Z")) == ["sie_import.completed"]

  def test_a_legacy_import_goes_by_status_and_replaced_at(self) -> None:
    replaced_at = "2026-03-01T12:00:00.000Z"
    undone = "SIE-import ångrad (importerade verifikationer raderade)"
    events = sie_events(status="undone", replaced_at=replaced_at)
    assert summary(events) == [IMPORTED, ("sie:s1:replaced", replaced_at, "sie_import.undone", undone)]


class TestAReviewedDuplicateRepair:
  JOB = {
    "filename": REPAIR,
    "job_kind": "duplicate_repair",
    "job_phase": "undo",
    "accounts_count": 0,
    "transactions_count": 3,
    "imported_at": None,
  }
  REPAIR_STARTED = ("sie:s1", CREATED_AT, "sie_import.repair_started", f"{REPAIR} påbörjad")

  def test_is_a_repair_done_at_undone_at_never_an_import(self) -> None:
    events = sie_events(self.JOB, job_state="undone", status="replaced", undone_at=UNDONE_AT)
    done = f"{REPAIR} slutförd (dubbletterna makulerade med vändningsverifikationer)"
    assert summary(events) == [self.REPAIR_STARTED, ("sie:s1:repaired", UNDONE_AT, "sie_import.repair_completed", done)]
    assert events[0]["details"] == ["Räkenskapsår: 2025-01-01 till 2025-12-31", "Dubbla verifikationer att makulera: 3"]

  def test_a_stopped_repair_is_stopped_at_its_stop_time(self) -> None:
    stopped = {"repair_outcome": "stopped", "repair_stopped_at": "2026-02-09T16:00:00.123456+00:00"}
    events = sie_events(self.JOB, stopped, job_state="completed")
    at = "2026-02-09T16:00:00.123Z"
    assert summary(events) == [self.REPAIR_STARTED, ("sie:s1:stopped", at, "sie_import.repair_stopped", f"{REPAIR} avbruten")]

  def test_a_repair_in_progress_is_started_only(self) -> None:
    assert codes(sie_events(self.JOB, job_state="undoing", status="pending")) == ["sie_import.repair_started"]


# ── decisions ───────────────────────────────────────────────────────────

RULE = {
  "source": "rule",
  "source_id": "rule:r1",
  "rank": 0,
  "proposal": {
    "booking": {"kind": "account", "account": "5410", "vat_treatment": "standard_25", "category": "expense_equipment"},
    "debit_account": "5410",
    "credit_account": "1930",
    "vat_treatment": "standard_25",
  },
  "confidence": 0.92,
  "model": None,
  "prompt_sha256": None,
  "matches_final": True,
}
ASSISTANT = {**RULE, "source": "assistant", "source_id": "assistant:tx-1", "rank": 1, "confidence": 0.64, "model": "claude-x", "matches_final": False}
OPERATION = {
  "id": "op-1",
  "operation_type": "categorize_transaction",
  "actor_type": "mcp_oauth",
  "actor_id": "key-1",
  "actor_label": "Claude",
  "risk_level": "low",
  "agent_metadata": None,
  "created_at": "2026-03-10T09:29:00.000Z",
  "resolved_at": "2026-03-10T09:30:02.000Z",
  "journal_entry_id": "entry-1",
  "registration_journal_entry_id": None,
}
VOUCHER = {
  "id": "entry-1",
  "voucher_series": "A",
  "voucher_number": 12,
  "status": "posted",
  "committed_actor_type": None,
  "committed_actor_label": "Claude",
  "commit_method": "agent",
}


def suggestion(**values: Any) -> dict[str, Any]:
  return {
    "id": "sl-1",
    "kind": "bank_line",
    "transaction_id": "tx-1",
    "inbox_item_id": None,
    "document_id": None,
    "suggestions": [RULE, ASSISTANT],
    "acted_on": 0,
    "final": {"journal_entry_id": "entry-1", "booking": None, "account": "5410", "vat_treatment": "standard_25", "lines": []},
    "outcome": "accepted",
    "actor_type": "api_key",
    "resolved_by": "user-1",
    "created_at": "2026-03-10T09:30:01.000Z",
    **values,
  }


def decided(*rows: dict[str, Any], operation: dict[str, Any] | None = None, known: bool = True) -> Any:
  """The events of the decisions, `known` with the voucher they booked and the operation that proposed it."""
  entries, operations = ({"entry-1": VOUCHER}, {"entry-1": OPERATION}) if known else ({}, {})
  by_id = {operation["id"]: operation} if operation else {}
  return decision_events(build_decision_receipts(list(rows), ReceiptContext(entries=entries, operations=operations, operations_by_id=by_id)))


def approval(operation_type: str, risk: str = "low", model: str | None = None, *, operation_id: str = "op-9", **values: Any) -> dict[str, Any]:
  """An approved staged operation's row."""
  offered = {
    "source": "pending_operation",
    "source_id": operation_id,
    "rank": 0,
    "proposal": {"operation_type": operation_type, "risk_level": risk},
    "confidence": None,
    "model": model,
    "prompt_sha256": None,
    "matches_final": True,
  }
  final = {"journal_entry_id": "entry-1", "operation_type": operation_type, "journal_entry_ids": ["entry-1"]}
  kind = {"id": "sl-op", "kind": "operation", "transaction_id": None, "pending_operation_id": operation_id}
  return suggestion(**{**kind, "suggestions": [offered], "final": final, **values})


class TestDecisionEvents:
  def test_one_decision_says_what_was_offered_taken_and_booked_and_who_proposed_it(self) -> None:
    [event] = decided(suggestion(actor_type="mcp_oauth"))
    assert has(
      event,
      id="decision:sl-1",
      category="beslut",
      code="decision.accepted",
      event="Förslag följt",
      object="A12",
      actor={"type": "mcp_oauth", "user_id": "user-1", "actor_label": "Claude"},
      source="suggestion_log",
      count=1,
      details=[
        "Gäller: banktransaktion",
        "Förslag: 2 (regel, assistenten)",
        "Valt förslag: regel, konto 5410",
        "Säkerhet: 92 %",
        "Bokfört konto: 5410",
        "Föreslaget av: Claude",
      ],
    )

  def test_quotes_the_agents_reason_after_who_proposed_it(self) -> None:
    reason = "Clas Ohlson every month on 5410; the receipt is attached."
    [event] = decided(suggestion(actor_type="mcp_oauth", agent_reason=reason))
    assert event["details"][-2:] == ["Föreslaget av: Claude", f"Agentens motivering: {reason}"]
    [plain] = decided(suggestion(actor_type="mcp_oauth", agent_reason=None))
    assert not any(detail.startswith("Agentens motivering") for detail in plain["details"])

  def test_keeps_the_reason_on_a_samlingsbeslut(self) -> None:
    reason = {"actor_type": "mcp_oauth", "agent_reason": "Twelve card lines from the same Stripe payout."}
    [event] = decided(suggestion(id="sl-a", **reason), suggestion(id="sl-b", transaction_id="tx-2", **reason))
    assert event["code"] == "decision.batch"
    assert f"Agentens motivering: {reason['agent_reason']}" in event["details"]

  def test_says_when_the_score_is_the_models_own_and_names_the_changed_fields(self) -> None:
    offered = {"source": "extraction", "source_id": "doc-1", "rank": 0, "proposal": {"fields": {"total": 100}}, "confidence": 0.9}
    row = suggestion(
      kind="inbox_item",
      transaction_id=None,
      suggestions=[{**offered, "model": "reader-1", "prompt_sha256": None, "matches_final": False}],
      outcome="changed",
      final={
        "supplier_invoice_id": "si-1",
        "journal_entry_id": None,
        "fields": {"total": 120},
        "lines": [],
        "changed_fields": ["total", "due_date"],
      },
    )
    [event] = decided(row, known=False)
    assert has(event, code="decision.changed", event="Förslag ändrat före bokföring", object="Underlag")
    assert event["details"] == [
      "Förslag: 1 (dokumentläsning)",
      "Valt förslag: dokumentläsning",
      "Modellens egen säkerhet: 90 %",
      "Modell: reader-1",
      "Ändrade fält: belopp, förfallodatum",
    ]

  def test_an_ignored_bank_line_and_a_booking_with_nothing_on_offer(self) -> None:
    nothing = {"suggestions": [], "acted_on": None, "actor_type": "user"}
    final = {"journal_entry_id": "entry-9", "booking": None, "account": None, "vat_treatment": None, "lines": []}
    events = decided(
      suggestion(id="sl-2", **nothing, outcome="dismissed", final=None), suggestion(id="sl-3", **nothing, outcome="manual", final=final), known=False
    )
    by_id = {event["id"]: event for event in events}
    assert has(by_id["decision:sl-2"], event="Banktransaktion ignorerad", object="Banktransaktion", details=["Inga förslag fanns"])
    # The voucher is outside what the context knows: the subject stands in for its number.
    assert has(by_id["decision:sl-3"], event="Bokfört utan förslag", object="Banktransaktion", details=["Inga förslag fanns"])

  def test_names_the_rules_policy_and_band_and_every_guard_that_did_not_simply_pass(self) -> None:
    policy = "direct-booking.1;assistant_sure=0.8;counterpart_seen=3;calibrator=none"
    row = suggestion(
      actor_type="user",
      rule_version="bank-proposals.1+a38016f12abc",
      policy_version=policy,
      input_hash="a" * 64,
      confidence_band="review",
      checks=[
        {"id": "already_booked", "result": "pass", "detail": None},
        {"id": "duplicate", "result": "warn", "detail": "force:journal_entry:je-0"},
        {"id": "period_lock", "result": "pass", "detail": None},
      ],
    )
    [event] = decided(row, known=False)
    assert event["details"] == [
      "Förslag: 2 (regel, assistenten)",
      "Valt förslag: regel, konto 5410",
      "Säkerhet: 92 %",
      "Bokfört konto: 5410",
      "Regelversion: bank-proposals.1+a38016f12abc",
      f"Policy: {policy}, bedömning: krävde granskning",
      "Kontroller: 3",
      "Kontroll med varning: dubblettkontroll (force:journal_entry:je-0)",
    ]

  def test_a_samlingsverifikat_is_one_event_carrying_its_count(self) -> None:
    [event] = decided(suggestion(id="sl-b", acted_on=None, outcome="manual"), suggestion(id="sl-a"), suggestion(id="sl-c"))
    assert has(event, id="decision:sl-a:batch", code="decision.batch", event="Samlingsbeslut", object="A12", count=3)
    assert event["details"] == ["3 banktransaktioner i en verifikation", "Förslag följt: 2", "Bokfört utan förslag: 1", "Föreslaget av: Claude"]

  def test_an_approved_operation_names_who_staged_it_and_the_approval_policy(self) -> None:
    staged = {**OPERATION, "id": "op-7", "operation_type": "create_voucher", "actor_type": "service_account", "actor_label": "Attestharness"}
    policy = {"policy_version": "staged-approval.1;approver=person", "confidence_band": "review", "input_hash": "b" * 64}
    row = approval("create_voucher", "medium", "claude-x", operation_id="op-7", actor_type="user", **policy)
    [event] = decided(row, operation={**staged, "agent_metadata": {"model": "claude-x"}})
    assert has(event, id="decision:sl-op", code="decision.accepted", event="Agentförslag godkänt", object="A12")
    assert (event["actor"]["type"], event["actor"]["user_id"]) == ("user", "user-1")
    assert event["details"] == [
      "Gäller: agentförslag",
      "Förslag: 1 (agentförslag)",
      "Valt förslag: agentförslag",
      "Modell: claude-x",
      "Föreslaget av: Tjänstekontot Attestharness",
      "Policy: staged-approval.1;approver=person, bedömning: krävde granskning",
    ]

  def test_a_posting_a_company_grant_let_through_names_the_rule_with_its_version(self) -> None:
    grant_id = "55555555-5555-4555-8555-555555555555"
    policy = f"grant.1;grant_id={grant_id};grant_version=2"
    row = approval("categorize_transaction", "medium", operation_id="op-8", policy_version=policy, confidence_band="direct")
    [event] = decided(row, operation={**OPERATION, "id": "op-8", "actor_type": "api_key"})
    assert has(event, event="Bokfört automatiskt enligt regel", object="A12")
    assert event["actor"]["type"] == "api_key"
    assert f"Bokfört utan godkännande av en person, enligt regel {grant_id} version 2" in event["details"]
    assert f"Policy: {policy}, bedömning: kunde bokföras direkt" in event["details"]

  @staticmethod
  def mcp_approval(policy: str, band: str) -> Any:
    row = approval("categorize_transaction", actor_type="mcp_oauth", policy_version=policy, confidence_band=band)
    [event] = decided(row, operation={**OPERATION, "id": "op-9"})
    return event

  def test_a_click_in_the_approval_view_is_the_persons_with_the_clients_word_marked_as_such(self) -> None:
    policy = "staged-approval.1;approver=person_in_client;unattended_limit=none;door=mcp_view"
    event = self.mcp_approval(policy, "review")
    assert has(event, event="Agentförslag godkänt i granskningsrutan", actor=USER_ACTOR)
    clicked = "en person klickade Godkänn i granskningsrutan i Claude (intygat av klienten, inte en inloggning i Fortknox)"
    assert f"Godkännande: {clicked}" in event["details"]
    assert f"Policy: {policy}, bedömning: krävde granskning" in event["details"]

  def test_an_approval_the_ai_made_itself_says_what_the_history_cannot_know(self) -> None:
    event = self.mcp_approval("staged-approval.1;approver=credential;unattended_limit=none;door=mcp_chat", "direct")
    assert has(event, event="Agentförslag godkänt av AI-assistenten", actor={"type": "mcp_oauth", "user_id": "user-1", "actor_label": "Claude"})
    itself = "AI-assistenten (Claude) godkände förslaget själv; om en person bad om det i chatten syns inte i Fortknox"
    assert f"Godkännande: {itself}" in event["details"]

  def test_an_mcp_approval_recorded_before_the_door_reads_as_before(self) -> None:
    event = self.mcp_approval("staged-approval.1;approver=credential;unattended_limit=none", "direct")
    assert event["event"] == "Agentförslag godkänt"
    assert not any(detail.startswith("Godkännande:") for detail in event["details"])

  def test_a_samlingsverifikat_names_the_rules_version_its_decisions_share(self) -> None:
    shared = {"rule_version": "bank-proposals.1+a38016f12abc"}
    [event] = decided(suggestion(id="sl-a", **shared), suggestion(id="sl-b", **shared))
    assert "Regelversion: bank-proposals.1+a38016f12abc" in event["details"]
