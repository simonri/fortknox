"""Port of src/lib/reports/__tests__/behandlingshistorik.test.ts, the events of the verifikat: what is selected, bokföring, storno,
rättelse and bypassed guards, the labels of who did it, order and burst collapse.

"reads exactly AUDITED_TABLES" and "splits the window" read the statement built from those constants; the constants themselves are
compared with Accounted's in the parity suite."""

import re
from typing import Any, get_args

import pytest
from api.common.shared_types import JournalEntrySourceType
from api.reports.behandlingshistorik import actor_with_verified, collapse_bursts, format_stockholm_timestamp, sort_events
from api.reports.behandlingshistorik_audit import NormaliseContext, audit_row_to_event, commit_event_from_entry, rattelse_event
from api.reports.behandlingshistorik_labels import AUDITED_TABLES, GLOBAL_ACTIONS
from api.reports.behandlingshistorik_repository import _OUTSIDE, _WINDOW
from api.reports.behandlingshistorik_values import diff_fields, format_actor_label, format_verified_label, to_ms
from api.reports.system_rules import SOURCE_TYPE_LABELS_SV
from api.tests.reports.behandlingshistorik_rows import BASE_ENTRY, LABELS, NBSP, audit_event, audit_row, entry, has, later, raw_event, silent


def committed(**values: Any) -> Any:
  event = commit_event_from_entry(entry(**values))
  assert event is not None
  return event


class TestTheRowsTheSourcesSelect:
  def test_reads_exactly_the_audited_tables_and_global_actions(self) -> None:
    assert _array_literals(_WINDOW, r"a\.table_name = ANY") == [list(AUDITED_TABLES)]
    assert _array_literals(_WINDOW, r"a\.action = ANY") == [list(GLOBAL_ACTIONS)]

  def test_splits_the_window_on_the_same_global_actions_in_both_parts(self) -> None:
    assert _array_literals(_WINDOW, r"a\.action (?:= ANY|<> ALL)") == [list(GLOBAL_ACTIONS)] * 2
    # The global actions are read without the exclusion, whose cases all name an INSERT, COMMIT or UPDATE.
    assert not {"INSERT", "COMMIT", "UPDATE"} & set(GLOBAL_ACTIONS)

  def test_leaves_out_only_rows_that_turn_into_nothing(self) -> None:
    voucher = {"voucher_series": "A", "voucher_number": 1}
    states: list[dict[str, Any] | None] = [
      None,
      {"status": "draft", **voucher, "description": "x", "entry_date": "2026-03-01"},
      {"status": "posted", **voucher, "description": "x", "entry_date": "2026-03-01"},
      {"status": "reversed", **voucher},
      {"file_name": "kvitto.pdf", "journal_entry_id": "entry-1"},
    ]
    for old in states:
      for new in states:
        assert all(silent("journal_entries", action, old, new) for action in ("INSERT", "COMMIT"))
        assert all(silent("document_attachments", action, old, new) for action in ("INSERT", "UPDATE"))
    # A draft being edited: neither state posted or reversed.
    for status in (None, "draft", "cancelled", 5, True):
      draft = {"status": status, **voucher, "description": "före", "entry_date": "2026-03-01", "notes": "a"}
      assert silent("journal_entries", "UPDATE", draft, {**draft, "description": "efter", "notes": "b"})
    assert silent("journal_entries", "UPDATE", {**voucher, "description": "före"}, {**voucher, "description": "efter"})
    # An UPDATE of a posted verifikat still renders.
    posted = {"status": "posted", **voucher, "description": "före"}
    assert audit_event("journal_entries", "UPDATE", posted, {**posted, "description": "efter"})

  def test_excludes_those_classes_and_only_those_in_the_sql(self) -> None:
    assert "(a.table_name = 'journal_entries' AND a.action IN ('INSERT', 'COMMIT'))" in _WINDOW
    assert "(a.table_name = 'document_attachments' AND a.action IN ('INSERT', 'UPDATE'))" in _WINDOW
    for sql in (_WINDOW, _OUTSIDE):
      assert "coalesce(a.old_state->>'status', '') NOT IN ('posted', 'reversed')" in sql


def _array_literals(sql: str, condition: str) -> list[list[str]]:
  return [re.findall(r"'([^']+)'", literal) for literal in re.findall(rf"{condition} \(ARRAY\[([^\]]*)\]\)", sql)]


class TestDiffFields:
  def test_reports_only_labelled_keys_that_changed_in_the_labels_order(self) -> None:
    before, after = {"a": 1, "b": "x", "c": True, "noise": 1}, {"a": 1, "b": "y", "c": False, "noise": 2}
    lines, keys = diff_fields(before, after, {"c": "C-etikett", "b": "B-etikett"})
    assert (keys, lines) == (["c", "b"], ["C-etikett: Ja → Nej", "B-etikett: x → y"])

  def test_renders_an_empty_value_as_tomt_and_a_known_setting_in_swedish(self) -> None:
    lines, _ = diff_fields({"accounting_method": None}, {"accounting_method": "cash"}, {"accounting_method": "Redovisningsmetod"})
    assert lines == ["Redovisningsmetod: (tomt) → Kontantmetoden"]


class TestCommitEventFromEntry:
  def test_a_posted_entry_is_bokford_at_its_registreringsdatum(self) -> None:
    assert committed() == {
      "id": "entry:entry-1",
      "occurred_at": "2026-03-10T09:30:00.000Z",
      "category": "verifikation",
      "code": "journal_entry.committed",
      "event": "Verifikation bokförd",
      "object": "A12",
      "actor": {"type": "user", "user_id": "user-1", "actor_label": None},
      "details": ["Datum: 2026-03-09", "Text: Hyra mars", "Källa: Manuell verifikation", "Bokföringssätt: Godkänd av användare"],
      "source": "journal_entries",
      "count": 1,
    }

  def test_skips_drafts_and_cancelled_entries(self) -> None:
    assert commit_event_from_entry(entry(status="draft", committed_at=None)) is None
    assert commit_event_from_entry(entry(status="cancelled")) is None

  def test_carries_the_machine_actor(self) -> None:
    event = committed(committed_actor_type="api_key", committed_actor_label="Zapier", commit_method="api_key")
    assert event["actor"] == {"type": "api_key", "user_id": "user-1", "actor_label": "Zapier"}
    # A verifikat from before the actor columns: the commit method says it was a key.
    assert committed(commit_method="api_key")["actor"]["type"] == "api_key"

  def test_a_commit_by_a_service_account_names_the_account_and_its_sponsor(self) -> None:
    event = committed(committed_actor_type="service_account", committed_actor_label="Nattlig synk")
    assert event["actor"] == {"type": "service_account", "user_id": "user-1", "actor_label": "Nattlig synk"}

  def test_names_an_sie_imported_verifikat_and_who_submitted_the_import(self) -> None:
    label = "SIE import: Claude (Anthropic)"
    event = committed(source_type="import", commit_method="migration", committed_actor_type="mcp_oauth", committed_actor_label=label)
    assert "Bokföringssätt: Importerad (SIE)" in event["details"]
    assert event["actor"] == {"type": "mcp_oauth", "user_id": "user-1", "actor_label": label}

  def test_names_the_storno_of_an_sie_undo_apart_from_an_import(self) -> None:
    event = committed(
      source_type="storno",
      reverses_id="imported-1",
      commit_method="migration",
      committed_actor_type="api_key",
      committed_actor_label="SIE undo: Byrånyckel",
    )
    assert event["details"][3:] == ["Bokföringssätt: Makulering av importerad verifikation (SIE)", "Vändningsverifikation (storno)"]
    assert event["actor"] == {"type": "api_key", "user_id": "user-1", "actor_label": "SIE undo: Byrånyckel"}

  def test_carries_the_principal_the_database_verified_next_to_the_asserted_actor(self) -> None:
    event = committed(committed_actor_type="cron", committed_actor_label="bank-sync", committed_auth_role="service_role", committed_auth_uid=None)
    assert event["actor"] == {"type": "cron", "user_id": "user-1", "actor_label": "bank-sync"}
    assert event["verified"] == {"role": "service_role", "user_id": None}
    by_user = committed(committed_auth_role="authenticated", committed_auth_uid="user-2")
    assert by_user["verified"] == {"role": "authenticated", "user_id": "user-2"}

  def test_a_verifikat_posted_before_the_stamp_has_no_verified_key(self) -> None:
    assert "verified" not in committed()
    assert "verified" not in committed(committed_auth_role=None, committed_auth_uid=None)

  def test_marks_storno_and_rattelse_vouchers(self) -> None:
    assert "Vändningsverifikation (storno)" in committed(reverses_id="x", source_type="storno")["details"]
    assert "Rättelseverifikation" in committed(correction_of_id="x", source_type="correction")["details"]

  @pytest.mark.parametrize("source_type", get_args(JournalEntrySourceType.__value__))
  def test_labels_every_source_type_in_swedish(self, source_type: str) -> None:
    label = SOURCE_TYPE_LABELS_SV[source_type]
    assert label
    assert label != source_type
    assert f"Källa: {label}" in committed(source_type=source_type)["details"]


class TestAuditedVerifikat:
  def test_renders_the_voucher_identities_and_hash_of_an_sie_receipt(self) -> None:
    receipt = {
      "import_id": "batch-1",
      "phase": "vouchers",
      "chunk_no": 2,
      "payload_hash": "hash-1",
      "entries": [{"id": "entry-7", "series": "A", "voucherNumber": 7}],
    }
    event = audit_event("sie_import_chunks", "COMMIT", None, receipt)
    assert has(event, code="sie_import.chunk_committed", object="batch-1")
    assert event["details"] == ["Del: vouchers 2", "Kontrollsumma: hash-1", "A7: entry-7"]

  def test_ignores_commit_rows(self) -> None:
    assert silent("journal_entries", "COMMIT", None, {"status": "posted"})

  def test_a_reversal_is_makulerad_with_the_voucher_label(self) -> None:
    voucher = {"voucher_series": "A", "voucher_number": 5}
    event = audit_event("journal_entries", "REVERSE", {**voucher, "status": "posted"}, {**voucher, "status": "reversed"})
    assert has(event, code="journal_entry.reversed", object="A5", category="verifikation")

  def test_names_who_reversed_from_the_storno_not_the_booker_the_row_carries(self) -> None:
    voucher = {"voucher_series": "A", "voucher_number": 5}
    reverse = audit_row(
      "journal_entries",
      "REVERSE",
      {**voucher, "status": "posted"},
      {**voucher, "status": "reversed", "reversed_by_id": "storno-1"},
      user_id="booker",
      actor_id="booker",
    )
    storno = entry(id="storno-1", source_type="storno", reverses_id="entry-1", user_id="reverser")

    def actor(row: dict[str, Any], *stornos: dict[str, Any]) -> Any:
      event = audit_row_to_event(row, NormaliseContext(entry_by_id={s["id"]: s for s in stornos}))
      assert event is not None
      return event["actor"]

    # The storno records the credential: it wins.
    by_key = {**storno, "committed_actor_type": "api_key", "committed_actor_label": "Bokföringsagent"}
    assert actor(reverse, by_key) == {"type": "api_key", "user_id": "reverser", "actor_label": "Bokföringsagent"}
    # An older storno without the stamp: still the reverser, never the booker.
    assert actor(reverse, storno) == {"type": "user", "user_id": "reverser", "actor_label": None}
    # An actor on the row itself (an SIE undo) wins over an unstamped storno.
    undo = {**reverse, "actor_type": "cron", "actor_label": "cron.x"}
    assert actor(undo, storno) == {"type": "cron", "user_id": "booker", "actor_label": "cron.x"}
    # No storno in the report: the row speaks for itself.
    assert actor(reverse) == {"type": "user", "user_id": "booker", "actor_label": None}

  def test_a_deletion_shows_only_for_booked_entries(self) -> None:
    assert silent("journal_entries", "DELETE", {"status": "draft", "voucher_series": "A", "voucher_number": None})
    booked = {"status": "posted", "voucher_series": "A", "voucher_number": 7, "entry_date": "2026-01-02", "description": "Fel"}
    event = audit_event("journal_entries", "DELETE", booked)
    assert has(event, code="journal_entry.deleted", object="A7", details=["Datum: 2026-01-02", "Text: Fel"])

  def test_diffs_updates_of_booked_entries_and_skips_draft_edits_and_noops(self) -> None:
    assert silent("journal_entries", "UPDATE", {"status": "draft", "description": "a"}, {"status": "draft", "description": "b"})
    assert silent("journal_entries", "UPDATE", {"status": "posted", "updated_at": "1"}, {"status": "posted", "updated_at": "2"})
    booked = {"status": "posted", "voucher_series": "A", "voucher_number": 3}
    event = audit_event("journal_entries", "UPDATE", {**booked, "notes": None}, {**booked, "notes": "Kvitto saknas"})
    assert has(event, code="journal_entry.updated", object="A3", details=["Notering: (tomt) → Kvitto saknas"])

  def test_leaves_out_the_update_row_that_duplicates_a_metadata_rattelse(self) -> None:
    booked = {"status": "posted", "voucher_series": "A", "voucher_number": 9}
    old, new = {**booked, "description": "a"}, {**booked, "description": "b"}
    row = audit_row("journal_entries", "UPDATE", old, new, record_id="entry-9", created_at="2026-03-10T10:00:05.000Z")
    ctx = NormaliseContext(rattelse_metadata_at={"entry-9": [to_ms("2026-03-10T10:00:00.000Z")]})
    assert audit_row_to_event(row, ctx) is None
    # A different entry, a rättelse longer ago, or a change that is not just description or date, is kept.
    assert audit_row_to_event({**row, "record_id": "entry-8"}, ctx) is not None
    assert audit_row_to_event({**row, "created_at": "2026-03-10T10:00:30.001Z"}, ctx) is not None
    assert audit_row_to_event({**row, "new_state": {**new, "notes": "n"}}, ctx) is not None

  def test_a_preset_registration_time_shows_with_the_wall_clock(self) -> None:
    state = {"preset_committed_at": "2025-01-01T00:00:00Z", "wall_clock": "2026-08-17T10:00:00Z", "jwt_role": "service_role"}
    event = audit_event("journal_entries", "COMMITTED_AT_OVERRIDE", None, state, actor_type="system")
    assert has(event, code="journal_entry.committed_at_override", object="Verifikat rec-1")
    assert event["actor"]["type"] == "system"
    assert event["details"][0] == "Förinställd tidpunkt: 2025-01-01T00:00:00Z"


class TestBypassedGuards:
  @staticmethod
  def bypassed(*entries: dict[str, Any], **state: Any) -> Any:
    new = {
      "guard": "supplier_invoice_duplicate_payment",
      "reason": "force",
      "supplier_invoice_id": "si-1",
      "supplier_invoice_number": "LF-7",
      "payment_amount": 1000,
      "payment_currency": "SEK",
      "payment_date": "2026-05-12",
      "payment_account": "1930",
      "journal_entry_id": "entry-1",
      "detector_failed": False,
      "candidate_count": 0,
      "candidates": [],
      **state,
    }
    row = audit_row("supplier_invoices", "GUARD_BYPASSED", None, new, record_id="si-1", description="Duplicate-payment guard bypassed")
    return audit_row_to_event(row, NormaliseContext(entry_by_id={e["id"]: e for e in entries}))

  def test_labels_the_override_in_swedish_and_hangs_it_on_the_payment_voucher(self) -> None:
    event = self.bypassed(entry(id="entry-1", voucher_series="B", voucher_number=4))
    assert has(
      event,
      category="verifikation",
      code="supplier_invoice.duplicate_payment_guard_bypassed",
      event="Dubbelbetalningskontroll förbikopplad",
      object="B4",
      details=[
        "Kontroll: möjlig dubbelbetalning av leverantörsfaktura LF-7",
        "Orsak: användaren valde att bokföra ändå (force)",
        f"Betalning: 1{NBSP}000,00 SEK, 2026-05-12, konto 1930",
        "Kontrollen hittade inga möjliga dubbletter vid bokföringstillfället.",
      ],
    )

  def test_labels_a_customer_invoice_the_same_way(self) -> None:
    event = self.bypassed(guard="invoice_duplicate_payment", supplier_invoice_number=None, invoice_number="F-7", journal_entry_id=None)
    assert has(event, code="invoice.duplicate_payment_guard_bypassed", event="Dubbelbetalningskontroll förbikopplad", object="Kundfaktura F-7")
    assert event["details"][0] == "Kontroll: möjlig dubbelbetalning av kundfaktura F-7"

  def test_names_each_flagged_bank_row_and_the_verifikat_an_already_booked_row_carries(self) -> None:
    booked = {"date": "2026-05-11", "amount": -1000, "match_reason": "already_booked", "match_confidence": 0.85, "journal_entry_id": "entry-2"}
    fuzzy = {"date": "2026-05-10", "amount": -1000, "match_reason": "name_amount_fuzzy", "match_confidence": 0.7, "journal_entry_id": None}
    entries = entry(id="entry-1", voucher_series="B", voucher_number=4), entry(id="entry-2", voucher_series="A", voucher_number=9)
    event = self.bypassed(*entries, candidate_count=2, candidates=[booked, fuzzy])
    first = f"2026-05-11 1{NBSP}000,00 (redan bokförd som egen verifikation, verifikation A9)"
    second = f"2026-05-10 1{NBSP}000,00 (motpart och belopp stämmer)"
    assert event["details"][3] == f"Möjliga dubbletter vid bokföringstillfället (2): {first}; {second}"

  def test_says_so_when_the_guard_could_not_be_run_again(self) -> None:
    event = self.bypassed(detector_failed=True)
    assert event["object"] == "Leverantörsfaktura LF-7"
    assert event["details"][3] == "Kontrollen kunde inte köras om vid bokföringstillfället."

  def test_an_accounting_method_corrected_mid_year_shows_its_reason(self) -> None:
    state = {
      "guard": "accounting_method_mid_year",
      "from": "accrual",
      "to": "cash",
      "reason": "Fel metod valdes vid inflyttningen",
      "fiscal_period_id": "fp-2026",
      "fiscal_year": "Räkenskapsår 2026",
      "posted_entries": 112,
      "method_timed_entries": 1,
    }
    event = audit_event("company_settings", "GUARD_BYPASSED", {"accounting_method": "accrual"}, state)
    assert has(
      event,
      category="installningar",
      code="settings.accounting_method_corrected",
      event="Redovisningsmetod rättad under räkenskapsåret",
      object="Räkenskapsår 2026",
      details=[
        "Redovisningsmetod: Faktureringsmetoden → Kontantmetoden",
        "Skäl: Fel metod valdes vid inflyttningen",
        "Bokförda verifikationer i räkenskapsåret vid rättelsen: 112",
        "Varav bokförda av fakturaflödet enligt tidigare metod: 1 (oförändrade)",
      ],
    )

  def test_drops_a_row_whose_guard_this_version_does_not_know(self) -> None:
    assert self.bypassed(guard="some_future_guard") is None


class TestRattelseEvent:
  LINES = {
    "struck_lines": [{"account_number": "6540", "debit_amount": 1200, "credit_amount": 0}],
    "added_lines": [{"account_number": "6550", "debit_amount": 1200, "credit_amount": 0}],
  }

  @staticmethod
  def event(entries: dict[str, Any] | None = None, **values: Any) -> Any:
    row = {
      "id": "r1",
      "journal_entry_id": "entry-1",
      "rattelse_type": "lines",
      "old_description": None,
      "new_description": None,
      "old_entry_date": None,
      "new_entry_date": None,
      "struck_lines": None,
      "added_lines": None,
      "actor": "user-2",
      "created_at": "2026-03-11T08:00:00Z",
      **values,
    }
    return rattelse_event(row, {"entry-1": BASE_ENTRY} if entries is None else entries)

  def test_describes_struck_and_added_lines(self) -> None:
    event = self.event(**self.LINES)
    assert has(event, code="journal_entry.corrected_lines", object="A12", occurred_at="2026-03-11T08:00:00.000Z")
    assert event["actor"]["user_id"] == "user-2"
    assert event["details"] == [f"Strukna rader (1): 6540 D 1{NBSP}200,00", f"Tillagda rader (1): 6550 D 1{NBSP}200,00"]

  def test_labels_imported_correction_history_apart_from_a_rattelse_made_here(self) -> None:
    event = self.event(**self.LINES, actor=None, source="sie_import", sie_import_id="import-1", external_signature="EL")
    assert has(
      event,
      code="journal_entry.imported_correction_history",
      event="Rättelsehistorik från källsystemet (SIE-import)",
      object="A12",
      actor={"type": "system", "user_id": None, "actor_label": "SIE-import"},
      source="rattelse_log",
      details=[
        f"Strukna rader i källsystemet (1): 6540 D 1{NBSP}200,00",
        f"Tillagda rader i källsystemet (1): 6550 D 1{NBSP}200,00",
        "Signatur i källsystemet: EL",
        "Tidpunkt = registrering vid SIE-import; rättelsedatum saknas i SIE-formatet",
      ],
    )

  def test_describes_metadata_changes(self) -> None:
    dates = {"old_entry_date": "2026-03-01", "new_entry_date": "2026-03-01"}
    event = self.event({}, rattelse_type="metadata", old_description="Hyra", new_description="Hyra mars", **dates)
    assert has(event, object=None, details=["Beskrivning: Hyra → Hyra mars"], actor={"type": "user", "user_id": "user-2", "actor_label": None})

  def test_names_the_key_client_or_job_that_relayed_the_rattelse(self) -> None:
    by_key = self.event(**self.LINES, actor_type="api_key", actor_label="Bokföringsagent")
    assert by_key["actor"] == {"type": "api_key", "user_id": "user-2", "actor_label": "Bokföringsagent"}
    assert format_actor_label(by_key["actor"], LABELS) == "Bokföringsagent åt anna@example.se"
    by_connector = self.event({}, **self.LINES, actor_type="mcp_oauth", actor_label="Claude (Anthropic)")
    assert format_actor_label(by_connector["actor"], LABELS) == "Claude åt anna@example.se"
    by_person = self.event({}, **self.LINES, actor_type="user", actor_label=None)
    assert format_actor_label(by_person["actor"], LABELS) == "anna@example.se"


class TestCollapseBursts:
  T0 = "2026-03-10T10:00:00.000Z"

  def test_collapses_a_run_of_account_inserts_and_keeps_short_runs(self) -> None:
    burst = [raw_event(occurred_at=later(self.T0, i * 1000), object=f"{1000 + i} Konto {i}") for i in range(12)]
    other = raw_event(code="settings.updated", category="installningar", occurred_at=later(self.T0, 20_000), object=None)
    small = [raw_event(occurred_at=later(self.T0, 30_000 + i * 1000), object=f"20{i}0 Konto") for i in range(3)]
    out = collapse_bursts(sort_events([*small, other, *burst]))
    assert len(out) == 1 + 1 + 3
    assert has(out[0], code="account.created.bulk", event="Kontoplan upplagd", object="12 konton", count=12, details=["Konton 1000 till 1011"])
    assert out[1]["code"] == "settings.updated"

  def test_splits_runs_on_actor_change_and_on_a_gap(self) -> None:
    sync = {"type": "api_key", "user_id": None, "actor_label": "Sync"}
    a = [raw_event(occurred_at=later(self.T0, i * 1000)) for i in range(10)]
    b = [raw_event(occurred_at=later(self.T0, 10_000 + i * 1000), actor=sync) for i in range(10)]
    c = [raw_event(occurred_at=later(self.T0, 600_000 + i * 1000), actor=sync) for i in range(10)]
    assert [event["count"] for event in collapse_bursts(sort_events([*a, *b, *c]))] == [10, 10, 10]

  def test_collapses_bulk_underlag_deletions_and_lists_the_first_file_names(self) -> None:
    run = [raw_event(code="document.deleted", category="ovrigt", occurred_at=later(self.T0, i * 100), object=f"Receipt-{i // 2}.pdf") for i in range(7)]
    assert len(collapse_bursts(run[:2])) == 2
    [out] = collapse_bursts(run)
    assert has(out, code="document.deleted.bulk", event="Underlag borttagna", object="7 underlag", category="ovrigt", count=7)
    assert out["details"] == ["Receipt-0.pdf, Receipt-1.pdf, Receipt-2.pdf, Receipt-3.pdf"]

  def test_summarises_which_fields_a_bulk_update_touched(self) -> None:
    details = ["Namn: a → b"], ["Momskod: 25 → 12"]
    [out] = collapse_bursts([raw_event(code="account.updated", occurred_at=later(self.T0, i), details=details[i % 2]) for i in range(10)])
    assert "Ändrade fält: Namn, Momskod" in out["details"]


class TestLabels:
  @pytest.mark.parametrize(
    ("type_", "user_id", "label", "expected"),
    [
      ("user", "user-1", None, "anna@example.se"),
      ("user", "deadbeef-0000", None, "Användare deadbeef"),
      ("user", None, None, "Okänd användare"),
      # An agent is named with the person it acted for, never by its credential.
      ("api_key", "user-1", "Zapier", "Zapier åt anna@example.se"),
      ("api_key", "user-1", "Claude (Anthropic)", "Claude åt anna@example.se"),
      ("api_key", "user-1", "MCP-klient (OAuth)", "AI-anslutning åt anna@example.se"),
      ("api_key", "deadbeef-0000", "Zapier", "Zapier åt Användare deadbeef"),
      ("mcp_oauth", None, None, "AI-anslutning"),
      ("agent_chat", "user-1", None, "Assistenten åt anna@example.se"),
      ("cron", None, None, "Schemalagd körning"),
      ("system", None, "seed", "Systemet: seed"),
      # A service account acts for its sponsor, the user the row carries.
      ("service_account", "user-1", "Nattlig synk", "Tjänstekontot Nattlig synk åt anna@example.se"),
      ("service_account", None, None, "Ett tjänstekonto"),
    ],
  )
  def test_maps_every_actor_type(self, type_: Any, user_id: str | None, label: str | None, expected: str) -> None:
    assert format_actor_label({"type": type_, "user_id": user_id, "actor_label": label}, LABELS) == expected

  @pytest.mark.parametrize(
    ("role", "user_id", "expected"),
    [
      ("authenticated", "user-1", "Inloggad användare: anna@example.se"),
      ("authenticated", "deadbeef-0000", "Inloggad användare: Användare deadbeef"),
      ("authenticated", None, "Inloggad användare (inget användar-id)"),
      ("service_role", None, "Applikationsservern (service_role)"),
      ("anon", None, "Ej inloggad (anon)"),
      ("postgres", None, "Direkt databasanslutning (postgres)"),
    ],
  )
  def test_names_the_role_the_request_ran_as(self, role: str, user_id: str | None, expected: str) -> None:
    assert format_verified_label({"role": role, "user_id": user_id}, LABELS) == expected

  def test_the_export_cell_puts_the_verified_principal_beside_the_actor(self) -> None:
    actor = {"type": "cron", "user_id": None, "label": "Schemalagd körning: bank-sync"}
    assert actor_with_verified({"actor": actor}) == "Schemalagd körning: bank-sync"
    verified = {"role": "service_role", "user_id": None, "label": "Applikationsservern (service_role)"}
    expected = "Schemalagd körning: bank-sync (verifierat av databasen: Applikationsservern (service_role))"
    assert actor_with_verified({"actor": actor, "verified": verified}) == expected

  def test_a_timestamp_renders_as_swedish_local_time(self) -> None:
    assert format_stockholm_timestamp("2026-03-10T10:00:00.000Z") == "2026-03-10 11:00:00"
    assert format_stockholm_timestamp("2026-07-10T10:00:00.000Z") == "2026-07-10 12:00:00"
    assert format_stockholm_timestamp("not a date") == "not a date"
