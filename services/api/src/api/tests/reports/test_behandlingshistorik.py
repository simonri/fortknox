"""Port of src/lib/reports/__tests__/behandlingshistorik.test.ts, the generator and the exports, on real rows where Accounted's test
answered a table-keyed mock client. The rows are written past the triggers, whose own audit rows are cleared first.

Not ported: "reads the imports without undone_at until its migration has run", whose retry exists for a database behind the code; here
the schema is the code's own."""

import io
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import uuid4

import openpyxl
import pytest
import pytest_asyncio
from api.reports import behandlingshistorik as bh
from api.reports.behandlingshistorik import build_behandlingshistorik_export, generate_behandlingshistorik
from api.tests.reports.behandlingshistorik_rows import BASE_ENTRY, NBSP, audit_row, has
from api.tests.reports.conftest import Books
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.asyncio

NOW = datetime.fromisoformat("2026-08-21T12:00:00Z")


@dataclass
class History:
  books: Books
  anna: str
  """The company's user."""

  async def person(self, email: str) -> str:
    return await self.books.insert("profiles", email=email, full_name=None)

  async def entry(self, number: int, **values: Any) -> str:
    return await self.books.insert(
      "journal_entries",
      **{
        **{key: value for key, value in BASE_ENTRY.items() if key not in ("id", "user_id")},
        "fiscal_period_id": self.books.period_id,
        "voucher_number": number,
        **values,
      },
    )

  async def audit(self, table: str, action: str, at: str, old: dict[str, Any] | None = None, new: dict[str, Any] | None = None, **values: Any) -> str:
    row = {"actor_id": self.books.user_id, "actor_type": "user", "record_id": str(uuid4()), **values}
    return await self.books.insert("audit_log", table_name=table, action=action, created_at=at, old_state=old, new_state=new, **row)

  async def sie(self, *parts: dict[str, Any], **values: Any) -> str:
    row = {
      "filename": "bokio.se",
      "file_hash": str(uuid4()),
      "sie_type": 4,
      "status": "completed",
      "imported_at": "2026-01-05T10:00:00+00:00",
      "created_at": "2026-01-05T09:55:00+00:00",
    }
    for part in (*parts, values):
      row |= part
    return await self.books.insert("sie_imports", **row)

  async def report(self, **options: Any) -> Any:
    report = await generate_behandlingshistorik(self.books.session, self.books.company_id, period_id=self.books.period_id, now=NOW, **options)
    assert report is not None
    return report


@pytest_asyncio.fixture
async def history(books: Books) -> History:
  await books.session.execute(text("SET LOCAL session_replication_role = replica"))
  await books.session.execute(text("DELETE FROM audit_log"))
  await books.session.execute(text("DELETE FROM app_releases"))
  await books.session.execute(text("UPDATE profiles SET email = 'anna@example.se' WHERE id = :u"), {"u": books.user_id})
  await books.session.execute(text("SET LOCAL session_replication_role = origin"))
  return History(books, str(books.user_id))


def codes(report: Any, source: str | None = None) -> list[str]:
  return [event["code"] for event in report["events"] if source in (None, event["source"])]


class TestGenerateBehandlingshistorik:
  async def test_is_none_for_a_period_of_another_company(self, history: History) -> None:
    elsewhere = await history.books.insert("fiscal_periods", company_id=uuid4(), name="RÅ 2026", period_start="2026-01-01", period_end="2026-12-31")
    for period_id in (elsewhere, str(uuid4())):
      assert await generate_behandlingshistorik(history.books.session, history.books.company_id, period_id=period_id) is None

  async def test_assembles_sorts_and_labels_events_from_every_source_in_fiscal_year_mode(self, history: History) -> None:
    kim = await history.person("kim@example.se")
    first = await history.entry(12)
    closing = {"entry_date": "2026-12-31", "source_type": "year_end", "description": "Bokslut"}
    bokslut = await history.entry(40, committed_at="2027-02-15T12:00:00+00:00", **closing)
    await history.entry(0, status="draft", committed_at=None)
    await history.audit("company_settings", "UPDATE", "2026-02-01T08:00:00+00:00", {"moms_period": "quarterly"}, {"moms_period": "monthly"})
    account = {"account_number": "6540", "account_name": "IT"}
    await history.audit("chart_of_accounts", "INSERT", "2026-02-02T08:00:00+00:00", None, account)
    # About one of the year's verifikat: the bokslut's storno, logged after the period's end.
    voucher = {"voucher_series": "A", "voucher_number": 40}
    reversal = await history.audit(
      "journal_entries",
      "REVERSE",
      "2027-03-01T09:00:00+00:00",
      {**voucher, "status": "posted"},
      {**voucher, "status": "reversed"},
      record_id=bokslut,
      user_id=history.books.user_id,
      actor_type="api_key",
      actor_label="Revisorn",
    )
    imported = await history.sie(user_id=kim)
    before = await history.sie(imported_at="2025-06-01T10:00:00+00:00", created_at="2025-06-01T10:00:00+00:00")
    bank_file = {"filename": "seb.csv", "file_hash": "h", "file_format": "seb", "status": "completed", "created_at": "2026-02-03T08:00:00+00:00"}
    await history.books.insert("bank_file_imports", **bank_file, transaction_count=40, imported_count=38, duplicate_count=2)

    report = await history.report(app_version="abc1234")

    assert has(report, mode="fiscal_year", app_version="abc1234", range={"from": "2026-01-01", "to": "2026-12-31"}, category_filter=None)
    assert has(report, generated_at="2026-08-21T12:00:00.000Z", total_events=7)
    assert report["company"]["name"] == "Testbolaget AB"
    assert report["period"]["id"] == str(history.books.period_id)
    # Both booked entries, the bokslut's committed after the period's end included, and no draft.
    assert codes(report) == [
      "sie_import.completed",
      "settings.updated",
      "account.created",
      "bank_file_import.completed",
      "journal_entry.committed",
      "journal_entry.committed",
      "journal_entry.reversed",
    ]
    counts = {category: n for category, n in report["by_category"].items() if n}
    assert counts == {"verifikation": 3, "kontoplan": 1, "installningar": 1, "import": 2}
    by_id = {event["id"]: event for event in report["events"]}
    assert by_id[f"entry:{first}"]["actor"] == {"type": "user", "user_id": history.anna, "label": "anna@example.se"}
    assert by_id[f"sie:{imported}"]["actor"]["label"] == "kim@example.se"
    # A key is named with the person it acted for.
    assert by_id[f"audit:{reversal}"]["actor"]["label"] == "Revisorn åt anna@example.se"
    # The import outside the window is not included.
    assert f"sie:{before}" not in by_id

  async def test_date_range_mode_keeps_what_was_registered_inside_and_filters_categories(self, history: History) -> None:
    inside = await history.entry(12)
    later = await history.entry(13, committed_at="2026-05-02T10:00:00+00:00")
    # A window row that looks the later verifikat up brings it along; it is no bokföringspost of the window.
    guard = {"guard": "supplier_invoice_duplicate_payment", "journal_entry_id": later, "candidates": []}
    bypassed = await history.audit("supplier_invoices", "GUARD_BYPASSED", "2026-03-20T08:00:00+00:00", None, guard)
    await history.audit("chart_of_accounts", "DELETE", "2026-03-15T08:00:00+00:00", {"account_number": "6540", "account_name": "IT"})
    march = {"from_date": "2026-03-01", "to_date": "2026-03-31"}
    report = await history.report(**march, categories=["verifikation"])
    assert (report["mode"], report["category_filter"]) == ("date_range", ["verifikation"])
    assert [event["id"] for event in report["events"]] == [f"entry:{inside}", f"audit:{bypassed}"]
    assert report["events"][1]["object"] == "A13"
    assert report["by_category"]["kontoplan"] == 0
    assert codes(await history.report(**march)) == ["journal_entry.committed", "account.deleted", *codes(report)[1:]]

  async def test_shows_the_verified_principal_beside_the_asserted_actor_and_nothing_on_older_verifikat(self, history: History) -> None:
    bo = await history.person("bo@example.se")
    await history.entry(12)
    stamp = {"committed_actor_type": "user", "committed_auth_role": "authenticated", "committed_auth_uid": bo}
    await history.entry(13, committed_at="2026-03-11T10:00:00+00:00", **stamp)
    older, verified = (await history.report())["events"]
    assert "verified" not in older
    assert verified["actor"]["label"] == "anna@example.se"
    assert verified["verified"] == {"role": "authenticated", "user_id": bo, "label": "Inloggad användare: bo@example.se"}

  async def test_shows_the_same_events_in_the_same_order_whatever_order_the_rows_come_in(self, history: History, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = {**BASE_ENTRY, "user_id": history.anna}

    def audit(id_: str, table: str, action: str, at: str, old: Any = None, new: Any = None, record_id: str = "rec-1") -> dict[str, Any]:
      return audit_row(table, action, old, new, id=id_, created_at=at, record_id=record_id, user_id=history.anna, actor_id=history.anna)

    def rattelse(id_: str, entry_id: str, new: str, at: str) -> dict[str, Any]:
      changed = {"old_description": "Hyra", "new_description": new, "old_entry_date": None, "new_entry_date": None}
      lines = {"struck_lines": None, "added_lines": None}
      return {"id": id_, "journal_entry_id": entry_id, "rattelse_type": "metadata", **changed, **lines, "actor": history.anna, "created_at": at}

    entries = [
      entry,
      {**entry, "id": "entry-2", "voucher_number": 13},
      {**entry, "id": "entry-3", "voucher_number": 14, "source_type": "storno", "reverses_id": "entry-1", "committed_at": "2026-04-01T08:00:00Z"},
      {**entry, "id": "entry-4", "voucher_number": 15, "committed_at": "2026-05-01T08:00:00Z"},
    ]
    voucher = {"voucher_series": "A", "voucher_number": 12}
    accounts = [{"account_number": str(4000 + i), "account_name": f"Konto {i}"} for i in range(12)]
    rows = [
      *(audit(f"acc-{i}", "chart_of_accounts", "INSERT", f"2026-02-01T08:00:0{min(i, 9)}Z", None, a) for i, a in enumerate(accounts)),
      *(audit(f"doc-{i}", "document_attachments", "DELETE", "2026-06-01T08:00:00Z", {"file_name": f"{'abc'[i]}.pdf"}) for i in range(3)),
      # At the same instant as two commits: the source decides, then the id.
      audit("settings", "company_settings", "UPDATE", entry["committed_at"], {"moms_period": "quarterly"}, {"moms_period": "monthly"}),
      audit(
        "reverse",
        "journal_entries",
        "REVERSE",
        "2026-04-01T08:00:00Z",
        {**voucher, "status": "posted"},
        {**voucher, "status": "reversed", "reversed_by_id": "entry-3"},
      ),
      # The trigger's twin of the metadata rättelse below: left out.
      audit(
        "twin",
        "journal_entries",
        "UPDATE",
        "2026-03-11T08:00:00Z",
        {"status": "posted", "description": "Hyra"},
        {"status": "posted", "description": "Hyra mars"},
        "entry-2",
      ),
    ]
    corrections = [
      rattelse("r1", "entry-2", "Hyra mars", "2026-03-11T08:00:00Z"),
      rattelse("r2", "entry-4", "Hyra maj", "2026-05-02T08:00:00Z"),
    ]

    async def report(order: Callable[[list[Any]], list[Any]]) -> Any:
      async def sources(*_: Any) -> dict[str, Any]:
        return {"entries": order(entries), "audit": order(rows), "audit_outside": [], "rattelse": order(corrections)}

      monkeypatch.setattr(bh, "behandlingshistorik_sources", sources)
      return await history.report()

    as_read = await report(lambda given: given)
    assert [event["id"] for event in as_read["events"]] == [
      "audit:acc-0:bulk",
      "entry:entry-1",
      "entry:entry-2",
      "audit:settings",
      "rattelse:r1",
      "entry:entry-3",
      "audit:reverse",
      "entry:entry-4",
      "rattelse:r2",
      "audit:doc-0:bulk",
    ]
    assert await report(lambda given: given[::-1]) == as_read
    assert await report(lambda given: [*given[2:], *given[:2]]) == as_read
    assert await report(lambda given: sorted(given, key=str, reverse=True)) == as_read

  @pytest.mark.parametrize("table", ["journal_entry_rattelse_log", "suggestion_log", "sie_imports"])
  async def test_fails_with_the_sqlstate_when_a_read_fails(self, history: History, table: str) -> None:
    """The table is the one the sources, the decisions and the imports ("fails on any other read error") read."""
    await history.books.session.execute(text(f"ALTER TABLE {table} RENAME TO gone"))
    with pytest.raises(DBAPIError) as failure:
      await history.report()
    assert getattr(failure.value.orig, "sqlstate", None) == "42P01"

  async def test_names_the_linked_verifikat_whatever_its_period(self, history: History) -> None:
    last_year = await history.entry(7, voucher_series="B", fiscal_period_id=uuid4())
    row = {"transaktionsdatum": "2026-03-12", "transaktionstext": "Skatt", "belopp_skatteverket": -12345.5, "journal_entry_id": None}
    at = "2026-04-01T08:00:00+00:00"
    await history.audit("skattekonto_transactions", "UPDATE", at, row, {**row, "journal_entry_id": last_year})
    report = await history.report()
    [event] = report["events"]
    assert has(event, code="skattekonto.linked", details=[f"Belopp: −12{NBSP}345,50 kr", "Verifikat: B7"])
    assert report["by_category"]["beslut"] == 1

  async def test_reads_collection_cases_and_decisions_inside_the_window(self, history: History) -> None:
    invoice = await history.books.invoice(await history.books.customer(), "1042", 100)
    case = {
      "connection_id": uuid4(),
      "origin": "handover",
      "start_step": "reminder",
      "claim_amount": 100,
      "bank_check": {},
      "provider_case_ref": "ref",
      "invoice_id": invoice,
      "submission_status": "registered",
      "opened_by": history.anna,
      "opened_at": "2026-03-01T09:00:00+00:00",
    }
    closed = {"is_open": False, "closed_at": "2026-04-02T07:00:00+00:00", "close_reason": "paid"}
    case_id = await history.books.insert("collection_cases", **case, **closed)
    await history.books.insert("collection_cases", **{**case, "provider_case_ref": "old", "opened_at": "2025-11-01T09:00:00+00:00"})
    pause = {"action": "pause", "until": "2026-03-31"}
    for occurred_at in ("2026-03-02T10:00:00+00:00", "2025-12-02T10:00:00+00:00"):
      await history.books.insert(
        "collection_case_events",
        case_id=case_id,
        occurred_at=occurred_at,
        kind="user_action",
        label="pause",
        actor_user_id=history.anna,
        raw=pause,
      )
    report = await history.report()
    assert codes(report) == ["collection_case.handed_over", "collection_case.decision", "collection_case.closed"]
    assert {event["object"] for event in report["events"]} == {"Faktura 1042"}
    assert report["events"][1]["details"] == ["Till och med 2026-03-31"]
    assert report["by_category"]["ovrigt"] == 3

  async def test_reads_releases_the_payroll_constants_and_arkivs_facts_and_versions(self, history: History) -> None:
    """The system-wide sources of p. 9.16's second paragraph; the TS mocks answer them empty."""
    insert = history.books.insert
    await insert("app_releases", version="abc123def456", first_seen_at="2026-02-01T08:00:00+00:00", source="runtime")
    year = {"config_year": 2026, "employer_fee_rate": 0.3142}
    changed = {**year, "employer_fee_rate": 0.3097}
    at = "2026-02-02T08:00:00+00:00"
    await history.audit("salary_payroll_config", "UPDATE", at, year, changed, company_id=None, user_id=None, actor_id=None, actor_type="system")
    fact = {"subject_kind": "company", "subject_id": history.books.company_id, "predicate": "vat_period", "value": "kvartal", "value_text": "kvartal"}
    await insert("company_facts", **fact, source_kind="extraction", sys_from="2026-02-03T08:00:00+00:00")
    await insert("company_facts", **{**fact, "predicate": "accounting_method"}, source_kind="extraction", sys_from="2027-02-03T08:00:00+00:00")
    agent = await insert("agents", kind="software", name="arkiv.extract", version="7")
    run = {"agent_id": agent, "kind": "extract", "schema_type": "agreement.loan", "schema_version": 3, "outcome": "settled"}
    await insert("activities", **run, model_ids=["sonnet"], started_at="2026-02-04T08:00:00+00:00", ended_at="2026-02-04T08:01:00+00:00")
    report = await history.report()
    assert codes(report) == ["system.release", "payroll_config.updated", "fact.recorded", "arkiv.agent_in_use", "arkiv.schema_in_use"]
    assert report["events"][2]["object"] == "Momsperiod: kvartal"

  async def test_reads_a_migration_reset_from_either_side(self, history: History) -> None:
    reset = {
      "actor_id": history.books.user_id,
      "reason": "Fel fil lästes in från början",
      "source_counts": {"journal_entries": 12},
      "confirmation_snapshot": {},
      "created_at": "2026-02-01T08:00:00+00:00",
    }
    ours = history.books.company_id
    await history.books.insert("company_migration_resets", source_company_id=ours, replacement_company_id=uuid4(), **reset)
    await history.books.insert("company_migration_resets", source_company_id=uuid4(), replacement_company_id=ours, **reset)
    report = await history.report()
    assert set(codes(report)) == {"migration.reset_archived", "migration.reset_started"}
    assert report["events"][0]["details"] == ["Skäl: Fel fil lästes in från början", "Omfattning: journal_entries: 12"]


UNDONE_JOB = {
  "job_state": "undone",
  "job_kind": "import",
  "job_phase": "undo",
  "status": "replaced",
  "undone_at": "2026-02-10T08:30:00+00:00",
  "undo_actor_type": "api_key",
  "undo_actor_label": "SIE undo: Byrånyckel",
}


def stored_removal(fiscal_period_id: object) -> dict[str, Any]:
  """The receipt as support_remove_undone_sie_import stores it in job_result."""
  plan = {
    "series": "A",
    "mode": "renumber",
    "not_renumbered_because": None,
    "removed_numbers": [{"from": 1, "to": 800}],
    "renumbered": 558,
    "renumbered_from": {"from": 801, "to": 1358},
    "renumbered_to": {"from": 1, "to": 558},
    "gap_explanations": [],
  }
  removed = {"imported_verifikat": 400, "stornos": 400, "verifikat": 800, "lines": 1600}
  signed = {"reason": "Den första importen var ofullständig.", "actor_label": "Support: Anna", "removed_at": "2027-03-02T09:00:00.000+00:00"}
  return {"support_removal": {"ok": True, "fiscal_period": {"id": str(fiscal_period_id)}, "removed": removed, "series": [plan], **signed}}


class TestSieImportsInTheReport:
  async def test_shows_an_undone_durable_import_as_undone(self, history: History) -> None:
    await history.sie(UNDONE_JOB)
    report = await history.report()
    assert codes(report, "sie_import") == ["sie_import.completed", "sie_import.undone"]
    assert report["events"][1]["occurred_at"] == "2026-02-10T08:30:00.000Z"

  async def test_reads_a_stopped_repair_from_job_result(self, history: History) -> None:
    result = {"repairOutcome": "stopped", "stoppedAt": "2026-02-09T16:00:00.000Z"}
    await history.sie(job_kind="duplicate_repair", job_phase="undo", job_state="completed", imported_at=None, job_result=result)
    assert codes(await history.report()) == ["sie_import.repair_started", "sie_import.repair_stopped"]

  async def test_shows_a_support_removal_in_the_imports_own_year_after_the_year_ended(self, history: History) -> None:
    await history.sie(UNDONE_JOB, job_result=stored_removal(history.books.period_id))
    report = await history.report()
    assert codes(report) == ["sie_import.completed", "sie_import.undone", "sie_import.removed"]
    assert "Serie A: A801-A1358 omnumrerade till A1-A558, det tidigare systemets nummer" in report["events"][2]["details"]

  async def test_leaves_out_the_removal_of_another_years_import_outside_the_window(self, history: History) -> None:
    await history.sie(UNDONE_JOB, job_result=stored_removal(uuid4()))
    assert codes(await history.report()) == ["sie_import.completed", "sie_import.undone"]


class TestDecisionsInTheReport:
  async def test_reads_decisions_in_the_window_and_those_that_booked_the_years_vouchers(self, history: History) -> None:
    voucher = await history.entry(12)
    final = {"journal_entry_id": voucher, "booking": None, "account": "5410", "vat_treatment": None, "lines": []}
    decision = {"kind": "bank_line", "transaction_id": uuid4(), "suggestions": [], "final": final, "outcome": "manual", "actor_type": "user"}
    ids = [
      await history.books.insert("suggestion_log", **decision, resolved_by=history.anna, created_at=at)
      # The second was booked in January for the year before: outside the window, inside the year.
      for at in ("2026-03-10T09:30:01+00:00", "2027-01-12T08:00:00+00:00")
    ]
    report = await history.report()
    decisions = [event for event in report["events"] if event["category"] == "beslut"]
    assert [event["id"] for event in decisions] == [f"decision:{id_}" for id_ in ids]
    assert has(decisions[0], object="A12", event="Bokfört utan förslag")
    assert decisions[0]["actor"]["label"] == "anna@example.se"
    assert report["by_category"]["beslut"] == 2

  async def staged_and_approved(self, history: History, sponsor: str) -> None:
    voucher = await history.entry(12)
    operation = await history.books.insert(
      "pending_operations",
      user_id=sponsor,
      operation_type="create_voucher",
      title="Verifikat",
      actor_type="api_key",
      actor_label="Claude (Anthropic)",
      status="committed",
      result_data={"journal_entry_id": voucher},
      created_at="2026-03-10T09:29:00+00:00",
    )
    offered = {
      "source": "pending_operation",
      "source_id": operation,
      "rank": 0,
      "proposal": {"operation_type": "create_voucher", "risk_level": "low"},
      "confidence": None,
      "model": None,
      "prompt_sha256": None,
      "matches_final": True,
    }
    await history.books.insert(
      "suggestion_log",
      kind="operation",
      pending_operation_id=operation,
      suggestions=[offered],
      acted_on=0,
      final={"journal_entry_id": voucher, "operation_type": "create_voucher", "journal_entry_ids": [voucher]},
      outcome="accepted",
      actor_type="user",
      resolved_by=history.anna,
      created_at="2026-03-10T09:30:01+00:00",
    )

  async def test_names_the_person_an_agent_proposal_was_staged_for(self, history: History) -> None:
    await self.staged_and_approved(history, await history.person("kim@example.se"))
    [decision] = [event for event in (await history.report())["events"] if event["category"] == "beslut"]
    assert decision["actor"]["label"] == "anna@example.se"
    assert "Föreslaget av: Claude åt kim@example.se" in decision["details"]

  async def test_a_failed_read_of_the_sponsors_leaves_the_proposal_named_by_its_agent(self, history: History) -> None:
    """withProposalSponsors is best-effort: the report is built all the same."""
    await self.staged_and_approved(history, history.anna)
    await history.books.session.execute(text("ALTER TABLE pending_operations RENAME COLUMN user_id TO gone"))
    [decision] = [event for event in (await history.report())["events"] if event["category"] == "beslut"]
    assert "Föreslaget av: Claude" in decision["details"]

  async def test_lists_no_decision_when_the_year_has_none(self, history: History) -> None:
    assert (await history.report())["by_category"]["beslut"] == 0


LOCKED, CLOSED = "2026-01-10T08:00:00.000+00:00", "2026-03-10T10:00:00.000+00:00"
NAMED = "RÅ 2025 (2025-01-01 to 2025-12-31)"
AT, JUST_AFTER = "2026-03-10T10:00:00.000+00:00", "2026-03-10T10:00:00.040+00:00"
KEY_FOR_ANNA = "Byråns nyckel åt anna@example.se"


def period_row(**values: Any) -> dict[str, Any]:
  """The whole period row, as write_audit_log stores it for an UPDATE."""
  return {
    "id": "fp-2025",
    "name": "RÅ 2025",
    "period_start": "2025-01-01",
    "period_end": "2025-12-31",
    "is_closed": False,
    "closed_at": None,
    "closed_externally": False,
    "locked_at": None,
    "closing_entry_id": None,
    **values,
  }


class TestAPeriodDecisionIsOneEvent:
  RECORD = "11111111-1111-4111-8111-111111111111"
  LIFTED = ({"locked_at": LOCKED}, {"locked_at": None})
  MARKED = {"is_closed": True, "closed_at": CLOSED, "closed_externally": True, "locked_at": CLOSED}
  BOKSLUT = {"is_closed": True, "closed_at": CLOSED, "locked_at": CLOSED, "closing_entry_id": "ce-1"}
  OPEN = {"is_closed": False, "closed_at": None, "locked_at": None}
  CONFIRMED = {"confirmed_name": "RÅ 2025", "annual_report_not_signed_adopted_or_filed": True}

  async def trigger(self, history: History, old: dict[str, Any], new: dict[str, Any], *, at: str = AT, action: str = "UPDATE", **values: Any) -> str:
    """The trigger's row, of a change an API key made."""
    actor = {"actor_type": "api_key", "actor_label": "Byråns nyckel", **values}
    id_ = await history.audit("fiscal_periods", action, at, period_row(**old), period_row(**new), record_id=self.RECORD, **actor)
    return f"audit:{id_}"

  async def decision(self, history: History, states: tuple[Any, Any], description: str, *, at: str = JUST_AFTER, **values: Any) -> str:
    """recordPeriodDecision's row, written about 40 ms after the trigger's."""
    return f"audit:{await history.audit('fiscal_periods', 'UPDATE', at, *states, record_id=self.RECORD, description=description, **values)}"

  async def owner_reopen(self, history: History, old: dict[str, Any], new: dict[str, Any], *, at: str = AT) -> str:
    """reopen_closed_fiscal_year writes its row in the transaction that opens the year: the trigger row's own timestamp."""
    description = f"Fiscal year reopened by the owner: {NAMED}. The owner confirmed the årsredovisning was not signed, adopted or filed."
    return await self.decision(history, (old, {**self.OPEN, **new}), description, at=at)

  @staticmethod
  async def shown(history: History) -> list[tuple[str, str]]:
    return [(event["id"], event["code"]) for event in (await history.report())["events"]]

  async def test_an_unlock_shows_once_with_the_decisions_detail_and_the_triggers_actor(self, history: History) -> None:
    await self.trigger(history, {"locked_at": LOCKED}, {})
    decision = await self.decision(history, self.LIFTED, f"Period unlocked: {NAMED}")
    [event] = (await history.report())["events"]
    assert has(event, id=decision, code="period.unlocked", event="Räkenskapsår upplåst", object="RÅ 2025")
    # The decision row says only 'user'; the trigger row names the key.
    assert event["actor"] == {"type": "api_key", "user_id": history.anna, "label": KEY_FOR_ANNA}

  async def test_klarmarkera_shows_once_as_closed_in_the_previous_system(self, history: History) -> None:
    await self.trigger(history, {}, self.MARKED, action="LOCK_PERIOD", description='Locked fiscal period "RÅ 2025"')
    states = {"is_closed": False, "closed_at": None, "locked_at": None}, self.MARKED
    decision = await self.decision(history, states, f"Period marked as closed in previous system: {NAMED}")
    [event] = (await history.report())["events"]
    assert has(event, id=decision, code="period.closed_externally", object="RÅ 2025")
    assert event["actor"]["label"] == KEY_FOR_ANNA

  async def test_undoing_klarmarkera_shows_once_as_reopened_in_swedish(self, history: History) -> None:
    await self.trigger(history, self.MARKED, {})
    states = self.MARKED, {**self.OPEN, "closed_externally": False}
    decision = await self.decision(history, states, f"Period reopened, previous-system close undone: {NAMED}")
    [event] = (await history.report())["events"]
    assert has(event, id=decision, code="period.reopened_externally", object="RÅ 2025")
    assert event["event"].startswith("Räkenskapsår öppnat igen")

  async def test_an_undo_with_only_its_trigger_row_reads_as_reopened_too(self, history: History) -> None:
    trigger = await self.trigger(history, self.MARKED, {})
    [event] = (await history.report())["events"]
    assert has(event, id=trigger, code="period.reopened_externally", object="RÅ 2025")

  async def test_a_decision_row_more_than_30_seconds_later_is_not_its_twin(self, history: History) -> None:
    trigger = await self.trigger(history, {"locked_at": LOCKED}, {})
    decision = await self.decision(history, self.LIFTED, f"Period unlocked: {NAMED}", at="2026-03-10T10:00:31+00:00")
    assert [id_ for id_, _ in await self.shown(history)] == [trigger, decision]

  async def test_the_owners_reopen_shows_once_with_what_the_owner_confirmed(self, history: History) -> None:
    await self.trigger(history, self.BOKSLUT, {"closing_entry_id": "ce-1"})
    recorded = {
      "resumed": False,
      "entries_to_reverse": [{"id": "je-1"}],
      "superseded_annual_report_version_ids": ["arv-1"],
      "voided_signature_request_ids": ["sig-1", "sig-2"],
      "confirmation": self.CONFIRMED,
      "registry": None,
    }
    reopen = await self.owner_reopen(history, self.BOKSLUT, recorded)
    [event] = (await history.report())["events"]
    assert has(event, id=reopen, code="period.reopened", object="RÅ 2025")
    assert event["event"] == "Räkenskapsår öppnat igen av ägaren (bokslutet återförs med storno)"
    assert event["details"] == [
      "Ägaren bekräftade att årsredovisningen inte är undertecknad, fastställd på stämma eller inskickad",
      "Osignerade årsredovisningsversioner som ersattes: 1",
      "Väntande underskrifter som inte längre kan göras: 2",
    ]
    assert event["actor"]["label"] == KEY_FOR_ANNA

  async def test_a_reopen_of_a_year_left_open_and_locked_again_shows_once_too(self, history: History) -> None:
    resumed = {**self.OPEN, "locked_at": LOCKED, "closing_entry_id": "ce-1"}
    await self.trigger(history, resumed, {"closing_entry_id": "ce-1"})
    reopen = await self.owner_reopen(history, resumed, {"resumed": True, "confirmation": self.CONFIRMED})
    [event] = (await history.report())["events"]
    assert has(event, id=reopen, code="period.reopened")
    assert "Året var redan öppet med bokslutsverifikatet kvar" in event["details"]

  async def test_an_owners_reopen_that_changed_nothing_shows_once_in_swedish(self, history: History) -> None:
    # Already open and unlocked: the update matches no row, so there is no trigger row.
    await self.owner_reopen(history, {**self.OPEN, "closing_entry_id": "ce-1"}, {"resumed": True})
    [event] = (await history.report())["events"]
    assert has(event, code="period.reopened", object=NAMED)

  async def test_an_owners_reopen_does_not_take_an_earlier_unlocks_trigger_row(self, history: History) -> None:
    # A plain unlock lifted another lock ten seconds before: the values differ.
    unlock = await self.trigger(history, {"locked_at": LOCKED, "closing_entry_id": "ce-1"}, {"closing_entry_id": "ce-1"})
    reopen = await self.owner_reopen(history, {**self.OPEN, "closing_entry_id": "ce-1"}, {"resumed": True}, at="2026-03-10T10:00:10+00:00")
    assert await self.shown(history) == [(unlock, "period.unlocked"), (reopen, "period.reopened")]

  async def test_a_support_scripts_row_is_not_taken_for_a_decision_row(self, history: History) -> None:
    trigger = await self.trigger(history, self.BOKSLUT, {"closing_entry_id": "ce-1"})
    # The same values as the trigger row: only the description keeps it apart.
    states = self.BOKSLUT, {**self.OPEN, "closing_entry_id": "ce-1"}
    script = await self.decision(history, states, "Administrative year-end undo: period reopened (RÅ 2025); closing entry A40 reversed.")
    assert [id_ for id_, _ in await self.shown(history)] == [trigger, script]

  @pytest.mark.parametrize("actor", [{}, {"actor_type": "user", "actor_label": None}], ids=["with a credential", "without a credential"])
  async def test_a_trigger_row_that_names_another_person_does_not_lend_its_actor(self, history: History, actor: dict[str, Any]) -> None:
    other, bo = await history.person("eva@example.se"), await history.person("bo@example.se")
    await self.trigger(history, {"locked_at": LOCKED}, {}, user_id=other, actor_id=other, **actor)
    decision = await self.decision(history, self.LIFTED, f"Period unlocked: {NAMED}", user_id=bo, actor_id=None)
    [event] = (await history.report())["events"]
    assert (event["id"], event["actor"]) == (decision, {"type": "user", "user_id": bo, "label": "bo@example.se"})

  async def test_a_trigger_row_without_its_decision_row_still_shows(self, history: History) -> None:
    trigger = await self.trigger(history, {"locked_at": LOCKED}, {})
    [event] = (await history.report())["events"]
    assert has(event, id=trigger, code="period.unlocked", object="RÅ 2025")

  async def test_two_unlocks_a_minute_apart_stay_two_events(self, history: History) -> None:
    decisions = []
    for minute in (0, 1):
      await self.trigger(history, {"locked_at": LOCKED}, {}, at=f"2026-03-10T10:0{minute}:00+00:00")
      at = f"2026-03-10T10:0{minute}:00.050+00:00"
      decisions.append(await self.decision(history, self.LIFTED, f"Period unlocked: {NAMED}", at=at))
    assert [id_ for id_, _ in await self.shown(history)] == decisions

  async def test_a_decision_row_written_late_keeps_its_own_twin(self, history: History) -> None:
    # Key A unlocks, the year is locked again, key B unlocks it; A's decision row lands after B's change.
    relocked = "2026-03-10T10:00:05.000+00:00"
    await self.trigger(history, {"locked_at": LOCKED}, {}, actor_label="Nyckel A")
    relock = await self.trigger(history, {}, {"locked_at": relocked}, at=relocked, action="LOCK_PERIOD")
    await self.trigger(history, {"locked_at": relocked}, {}, at="2026-03-10T10:00:10+00:00", actor_label="Nyckel B")
    unlocked = f"Period unlocked: {NAMED}"
    first = await self.decision(history, self.LIFTED, unlocked, at="2026-03-10T10:00:10.020+00:00")
    second = await self.decision(history, ({"locked_at": relocked}, {"locked_at": None}), unlocked, at="2026-03-10T10:00:10.050+00:00")
    assert [(event["id"], event["code"], event["actor"]["label"]) for event in (await history.report())["events"]] == [
      (relock, "period.locked", KEY_FOR_ANNA),
      (first, "period.unlocked", "Nyckel A åt anna@example.se"),
      (second, "period.unlocked", "Nyckel B åt anna@example.se"),
    ]

  async def test_a_lock_in_the_same_minute_is_not_the_unlocks_twin(self, history: History) -> None:
    lock = await self.trigger(history, {}, {"locked_at": LOCKED}, action="LOCK_PERIOD")
    await self.trigger(history, {"locked_at": LOCKED}, {}, at="2026-03-10T10:00:20+00:00")
    decision = await self.decision(history, self.LIFTED, f"Period unlocked: {NAMED}", at="2026-03-10T10:00:20.040+00:00")
    assert await self.shown(history) == [(lock, "period.locked"), (decision, "period.unlocked")]


class TestExport:
  REPORT: Any = {
    "company": {"name": "Testbolaget AB", "org_number": "556000-0001"},
    "period": {"id": "p", "name": "RÅ 2026", "start": "2026-01-01", "end": "2026-12-31"},
    "range": {"from": "2026-01-01", "to": "2026-12-31"},
    "mode": "fiscal_year",
    "generated_at": "2026-08-21T12:00:00.000Z",
    "app_version": "abc1234",
    "total_events": 1,
    "by_category": {"verifikation": 1},
    "events": [
      {
        "id": "entry:1",
        "occurred_at": "2026-03-10T09:30:00.000Z",
        "category": "verifikation",
        "code": "journal_entry.committed",
        "event": "Verifikation bokförd",
        "object": "A12",
        "actor": {"type": "user", "user_id": "u", "label": "anna@example.se"},
        "details": ["Datum: 2026-03-09", "Källa: Manuell"],
        "source": "journal_entries",
        "count": 1,
      }
    ],
  }

  async def test_csv_carries_one_bom_the_header_row_and_swedish_local_time(self) -> None:
    file = await build_behandlingshistorik_export(self.REPORT, "csv")
    assert (file.content_type, file.filename) == ("text/csv; charset=utf-8", "behandlingshistorik-testbolaget-ab-20261231.csv")
    header, row, *_ = file.buffer.decode().splitlines()
    assert header == "\ufeffTidpunkt,Kategori,Händelse,Objekt,Utförd av,Detaljer,Kod,Antal"
    assert row == ("2026-03-10 10:30:00,Verifikationer,Verifikation bokförd,A12,anna@example.se,Datum: 2026-03-09 | Källa: Manuell,journal_entry.committed,1")

  async def test_xlsx_carries_the_events_and_what_the_report_covers(self) -> None:
    file = await build_behandlingshistorik_export(self.REPORT, "xlsx")
    assert file.filename == "behandlingshistorik-testbolaget-ab-20261231.xlsx"
    assert file.content_type == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    book = openpyxl.load_workbook(io.BytesIO(file.buffer))
    assert book.sheetnames == ["Behandlingshistorik", "Rapport"]
    assert book["Behandlingshistorik"]["H2"].value == 1
    told = dict(book["Rapport"].iter_rows(values_only=True))
    assert told["Urval"] == "Hela räkenskapsåret"
    assert (told["Antal händelser"], told["Genererad"], told["Programversion"]) == ("1", "2026-08-21 14:00:00", "abc1234")
