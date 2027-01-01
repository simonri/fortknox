"""The journal entry operations run their services (port of src/lib/operations/__tests__/journal-entries-cancel-draft.test.ts, on real rows
where the TS queued the reads). Accounted tests the others through their v1 doors (public_api's); what each operation says of itself and
accepts is pinned to Accounted in tests/parity/agent/test_parity_agent_api08_part3.py, and the bank rows a rättelse meets in
tests/bookkeeping/test_pg_verifikat_meets_open_bank_row.py and tests/banking/test_pg_correction_meets_open_bank_row.py."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import engine
from api.bookkeeping.service import CannotCancelNonDraftError
from api.common.zod import parse, safe_parse
from api.operations import journal_entries as operations
from api.operations.types import Operation
from api.tests.bookkeeping.conftest import insert_period
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.bookkeeping.journal_fixtures import replace
from api.tests.fixtures.pg import Line, Seeded, insert_document, insert_draft_journal_entry, insert_posted_journal_entry, scalar, seed_company
from api.tests.operations.door import Door
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

CANCEL = operations.JOURNAL_ENTRIES_CANCEL_DRAFT


@pytest_asyncio.fixture
async def s(session: AsyncSession) -> Seeded:
  seeded = await seed_company(session)
  await insert_accounts(session, seeded.company_id, seeded.user_id, "1930", "3001", "5410", "5420", "6570")
  return seeded


@pytest.fixture
def door(session: AsyncSession, s: Seeded) -> Door:
  return Door(session, s.company_id, s.user_id)


async def draft(door: Door, s: Seeded) -> UUID:
  return await insert_draft_journal_entry(door.session, s, entry_date=date(2026, 5, 12), description="Bankavgift maj")


async def posted(door: Door, s: Seeded, **entry: Any) -> UUID:
  return await insert_posted_journal_entry(
    door.session, s, voucher_number=142, lines=(Line("5410", debit_amount=500), Line("1930", credit_amount=500)), **entry
  )


async def status(door: Door, entry: UUID) -> str:
  found: str = await scalar(door.session, "SELECT status FROM journal_entries WHERE id = :id", id=entry)
  return found


async def line_ids(door: Door, entry: UUID, account: str) -> list[str]:
  rows = await door.session.execute(
    text("SELECT id::text FROM journal_entry_lines WHERE journal_entry_id = :id AND account_number = :a"), {"id": entry, "a": account}
  )
  return list(rows.scalars())


async def lock_period(door: Door, s: Seeded) -> None:
  await door.session.execute(text("UPDATE fiscal_periods SET locked_at = '2026-06-01T00:00:00Z' WHERE id = :p"), {"p": s.fiscal_period_id})


async def lock_date(door: Door, s: Seeded) -> None:
  await door.session.execute(
    text("INSERT INTO company_settings (company_id, user_id, bookkeeping_locked_through) VALUES (:c, :u, '2026-06-30')"),
    {"c": s.company_id, "u": s.user_id},
  )


def of(entry: UUID | str, **body: Any) -> dict[str, Any]:
  return {"journal_entry_id": str(entry), **body}


class TestCancelDraftContract:
  def test_is_a_low_risk_bookkeeping_write_that_stages_over_mcp_as_cancel_draft_entry(self) -> None:
    assert (CANCEL.kind, CANCEL.scope, CANCEL.risk) == ("write", "bookkeeping:write", "low")
    assert CANCEL.mcp is not None
    assert CANCEL.mcp.name == "gnubok_cancel_draft_entry"
    assert CANCEL.mcp.stage is not None
    assert CANCEL.mcp.stage.pending_type == "cancel_draft_entry"
    # Search-only: reachable through gnubok_stage_tool, no tools/list cost.
    assert CANCEL.mcp.visibility == "search"

  def test_refuses_an_id_that_is_not_a_uuid(self) -> None:
    assert safe_parse(CANCEL.input, {"journal_entry_id": "not-a-uuid"}).error is not None


@pytest.mark.asyncio
class TestCancelDraftRun:
  async def test_answers_not_found_for_an_entry_outside_this_company(self, door: Door) -> None:
    elsewhere = await seed_company(door.session)
    theirs = await draft(door, elsewhere)
    outcome = await door.call(CANCEL, of(theirs), dry_run=True)
    assert (outcome.ok, outcome.code) == (False, "JOURNAL_ENTRY_NOT_FOUND")
    assert await status(door, theirs) == "draft"

  async def test_refuses_a_posted_entry_storno_is_its_only_way_out(self, door: Door, s: Seeded) -> None:
    entry = await posted(door, s)
    outcome = await door.call(CANCEL, of(entry))
    assert (outcome.ok, outcome.code, outcome.details) == (False, "CANNOT_CANCEL_NON_DRAFT", {"currentStatus": "posted"})
    assert await status(door, entry) == "posted"

  async def test_answers_period_locked_for_a_draft_in_a_locked_period_before_any_write(self, door: Door, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = await draft(door, s)
    await lock_period(door, s)
    cancel = replace(monkeypatch, engine, "cancel_draft_entry")
    outcome = await door.call(CANCEL, of(entry))
    assert (outcome.ok, outcome.code) == (False, "PERIOD_LOCKED")
    assert outcome.details == {"reason": "period_locked_at_set", "fiscal_period_id": str(s.fiscal_period_id), "entry_date": "2026-05-12"}
    assert cancel.args == []

  async def test_answers_period_locked_behind_the_company_lock_date_too(self, door: Door, s: Seeded) -> None:
    entry = await draft(door, s)
    await lock_date(door, s)
    outcome = await door.call(CANCEL, of(entry), dry_run=True)
    assert (outcome.ok, outcome.code, outcome.details["reason"]) == (False, "PERIOD_LOCKED", "company_lock_date_covers")

  async def test_previews_the_cancel_on_a_dry_run_and_writes_nothing(self, door: Door, s: Seeded) -> None:
    entry = await draft(door, s)
    outcome = await door.call(CANCEL, of(entry), dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert outcome.preview is not None
    assert {key: outcome.preview[key] for key in ("journal_entry_id", "status", "current_status", "would_release_voucher_number")} == {
      "journal_entry_id": str(entry),
      "status": "cancelled",
      "current_status": "draft",
      "would_release_voucher_number": False,
    }
    assert await status(door, entry) == "draft"

  async def test_cancels_the_draft_through_the_engine_on_commit_and_answers_the_cancelled_header(self, door: Door, s: Seeded) -> None:
    entry = await draft(door, s)
    outcome = await cancelled(door, entry)
    assert (outcome["id"], outcome["status"], outcome["voucher_number"]) == (str(entry), "cancelled", 0)
    assert await status(door, entry) == "cancelled"

  async def test_passes_the_engine_refusal_through_when_the_draft_was_committed_in_between(
    self, door: Door, s: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, engine, "cancel_draft_entry", raises=CannotCancelNonDraftError("posted"))
    outcome = await door.call(CANCEL, of(await draft(door, s)))
    assert (outcome.ok, outcome.code) == (False, "CANNOT_CANCEL_NON_DRAFT")

  @pytest.mark.parametrize("dry_run", [True, False])
  async def test_refuses_a_draft_that_holds_documents_on_the_staging_dry_run_and_on_commit(self, door: Door, s: Seeded, dry_run: bool) -> None:
    entry = await draft(door, s)
    held = {str(await insert_document(door.session, s, entry)) for _ in range(2)}
    # Only this draft's current-version documents count.
    superseded = await insert_document(door.session, s, entry)
    await door.session.execute(text("UPDATE document_attachments SET is_current_version = false WHERE id = :id"), {"id": superseded})
    await insert_document(door.session, s, await draft(door, s))

    outcome = await door.call(CANCEL, of(entry), dry_run=dry_run)

    assert (outcome.ok, outcome.code) == (False, "DRAFT_HAS_DOCUMENTS")
    assert (outcome.details["journal_entry_id"], outcome.details["document_count"]) == (str(entry), 2)
    assert {(d["document_id"], d["file_name"]) for d in outcome.details["documents"]} == {(document, "A31_underlag.pdf") for document in held}
    # The way out: delete the draft in the app, which keeps the underlag, or book it. Never "contact support".
    message = outcome.message_sv or ""
    assert message.startswith("Utkastet har 2 bilagor som inte kan flyttas om utkastet makuleras.")
    assert "Bokföring › verifikationen › Fler alternativ › Radera utkast" in message
    assert "bilagorna finns kvar och kan kopplas till en annan verifikation" in message
    assert message.endswith("Eller bokför utkastet.")
    assert "support" not in message.lower()
    assert await status(door, entry) == "draft"

  async def test_stages_nothing_for_a_draft_that_is_already_cancelled_and_commits_it_as_a_no_op(
    self, door: Door, s: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    entry = await draft(door, s)
    await cancelled(door, entry)
    cancel = replace(monkeypatch, engine, "cancel_draft_entry")

    staged = await door.call(CANCEL, of(entry), dry_run=True)
    assert (staged.ok, staged.code, staged.details) == (False, "JOURNAL_ENTRY_ALREADY_CANCELLED", of(entry))
    # An operation staged before a concurrent cancel still approves cleanly.
    again = await cancelled(door, entry)
    assert (again["id"], again["status"]) == (str(entry), "cancelled")
    assert cancel.args == []


async def cancelled(door: Door, entry: UUID) -> dict[str, Any]:
  """The header carries the verifikat links too, which the contract does not name."""
  outcome = await CANCEL.run(door.context(), of(entry), dry_run=False)
  assert outcome.ok, outcome
  parse(CANCEL.output, outcome.data)
  data: dict[str, Any] = outcome.data
  return data


@pytest.mark.asyncio
class TestInlineRattelse:
  async def test_the_text_and_the_date_are_corrected_in_the_same_verifikat_and_logged(self, door: Door, s: Seeded) -> None:
    entry = await posted(door, s, description="Hyra")
    body = of(entry, description=" Hyra lokal juni ", entry_date="2026-06-02")
    preview = await door.call(operations.JOURNAL_ENTRIES_CORRECT_METADATA, body, dry_run=True)
    assert (preview.ok, preview.dry_run) == (True, True)
    assert await scalar(door.session, "SELECT description FROM journal_entries WHERE id = :id", id=entry) == "Hyra"

    corrected = await door.call(operations.JOURNAL_ENTRIES_CORRECT_METADATA, body)
    log_id = corrected.data.pop("log_id")
    assert corrected.data == {
      "changed": True,
      "old_description": "Hyra",
      "new_description": "Hyra lokal juni",
      "old_entry_date": "2026-06-01",
      "new_entry_date": "2026-06-02",
    }
    unchanged = await door.call(operations.JOURNAL_ENTRIES_CORRECT_METADATA, body)
    assert unchanged.data == {"changed": False, "log_id": None}

    log = (await door.call(operations.JOURNAL_ENTRIES_RATTELSE_LOG, of(entry))).data
    assert log["journal_entry_id"] == str(entry)
    (row,) = log["entries"]
    assert set(row) == set(operations.RattelseLogEntry.model_fields)
    assert (row["rattelse_id"], row["rattelse_type"], row["new_description"], row["actor"]) == (log_id, "metadata", "Hyra lokal juni", str(s.user_id))

  async def test_a_line_is_struck_and_replaced(self, door: Door, s: Seeded) -> None:
    entry = await posted(door, s)
    lines = [{"account_number": "5420", "debit_amount": 500, "credit_amount": 0, "line_description": "Programvara"}]
    body = of(entry, strike_line_ids=await line_ids(door, entry, "5410"), lines=lines)
    assert (await door.call(operations.JOURNAL_ENTRIES_STRIKE_LINES, body, dry_run=True)).dry_run
    assert await line_ids(door, entry, "5420") == []

    struck = await door.call(operations.JOURNAL_ENTRIES_STRIKE_LINES, body)
    assert {key: struck.data[key] for key in ("struck_count", "added_count", "total_debit", "total_credit")} == {
      "struck_count": 1,
      "added_count": 1,
      "total_debit": 500,
      "total_credit": 500,
    }
    assert len(await line_ids(door, entry, "5420")) == 1
    (row,) = (await door.call(operations.JOURNAL_ENTRIES_RATTELSE_LOG, of(entry))).data["entries"]
    assert (row["rattelse_id"], row["rattelse_type"]) == (struck.data["log_id"], "lines")
    assert ([line["account_number"] for line in row["struck_lines"]], [line["account_number"] for line in row["added_lines"]]) == (["5410"], ["5420"])

  async def test_a_locked_period_refuses_both(self, door: Door, s: Seeded) -> None:
    entry = await posted(door, s)
    await lock_period(door, s)
    strike = of(entry, strike_line_ids=await line_ids(door, entry, "5410"), lines=[{"account_number": "5420", "debit_amount": 500}])
    for dry_run in (True, False):
      text_change = await door.call(operations.JOURNAL_ENTRIES_CORRECT_METADATA, of(entry, description="Hyra"), dry_run=dry_run)
      assert text_change.code == "JOURNAL_RATTELSE_PERIOD_LOCKED"
      assert (await door.call(operations.JOURNAL_ENTRIES_STRIKE_LINES, strike, dry_run=dry_run)).code == "JOURNAL_RATTELSE_PERIOD_LOCKED"


@pytest.mark.asyncio
async def test_a_verifikat_moves_to_another_year_by_storno_and_re_post(door: Door, s: Seeded) -> None:
  await insert_period(door.session, s.company_id, s.user_id, "2025-01-01", "2025-12-31", name="2025")
  entry = await posted(door, s)
  body = of(entry, new_entry_date="2025-07-03")
  assert (await door.call(operations.JOURNAL_ENTRIES_REDATE, body, dry_run=True)).dry_run
  assert await status(door, entry) == "posted"

  moved = (await door.call(operations.JOURNAL_ENTRIES_REDATE, body)).data
  assert (moved["original_id"], moved["new_entry_date"], moved["voucher_series"]) == (str(entry), "2025-07-03", "A")
  rows = await door.session.execute(
    text("SELECT id::text, entry_date::text, voucher_number, reverses_id::text, correction_of_id::text FROM journal_entries WHERE id = ANY(:ids)"),
    {"ids": [UUID(moved["reversal_id"]), UUID(moved["corrected_id"])]},
  )
  found = {row.id: tuple(row)[1:] for row in rows}
  assert found[moved["reversal_id"]] == ("2026-06-01", moved["reversal_voucher_number"], str(entry), None)
  assert found[moved["corrected_id"]] == ("2025-07-03", moved["corrected_voucher_number"], None, str(entry))
  assert await status(door, entry) == "reversed"


@pytest.mark.asyncio
async def test_a_draft_is_replaced_and_keeps_its_source(door: Door, s: Seeded) -> None:
  entry = await insert_draft_journal_entry(door.session, s, source_type="bank_transaction")
  lines = [{"account_number": "6570", "debit_amount": 60.5}, {"account_number": "1930", "credit_amount": 60.5}]
  body = of(entry, fiscal_period_id=str(s.fiscal_period_id), entry_date="2026-05-12", description="Bankavgift maj 2026", notes="Kolla", lines=lines)
  preview = await door.call(operations.JOURNAL_ENTRIES_UPDATE_DRAFT, body, dry_run=True)
  assert (preview.ok, preview.dry_run) == (True, True)

  updated = (await door.call(operations.JOURNAL_ENTRIES_UPDATE_DRAFT, body)).data
  assert updated == {
    "id": str(entry),
    "status": "draft",
    "fiscal_period_id": str(s.fiscal_period_id),
    "entry_date": "2026-05-12",
    "description": "Bankavgift maj 2026",
    "voucher_series": "A",
    "voucher_number": 0,
    "notes": "Kolla",
    "lines": [
      {"account_number": "6570", "debit_amount": 60.5, "credit_amount": 0, "line_description": None, "dimensions": {}},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 60.5, "line_description": None, "dimensions": {}},
    ],
  }
  assert await scalar(door.session, "SELECT source_type FROM journal_entries WHERE id = :id", id=entry) == "bank_transaction"
  refused = await door.call(operations.JOURNAL_ENTRIES_UPDATE_DRAFT, {**body, "journal_entry_id": str(await posted(door, s))})
  assert refused.code == "CANNOT_EDIT_NON_DRAFT"


@pytest.mark.asyncio
async def test_a_note_is_set_and_cleared_on_a_posted_verifikat(door: Door, s: Seeded) -> None:
  entry = await posted(door, s)
  note = operations.JOURNAL_ENTRIES_SET_NOTE
  preview = (await door.call(note, of(entry, notes="Godkänd av Anna"), dry_run=True)).preview
  assert note.mcp is not None
  assert note.mcp.stage is not None
  assert note.mcp.stage.title(of(entry), preview) == "Anteckning på verifikat A142"
  assert (await door.call(note, of(entry, notes="Godkänd av Anna"))).data == of(entry, voucher_series="A", voucher_number=142, notes="Godkänd av Anna")
  assert (await door.call(note, of(entry, notes="  "))).data["notes"] is None


@pytest.mark.asyncio
async def test_no_document_required_is_set_replaced_and_cleared(door: Door, s: Seeded) -> None:
  entry = await posted(door, s)
  mark, clear = operations.JOURNAL_ENTRIES_SET_NO_DOCUMENT_REQUIRED, operations.JOURNAL_ENTRIES_CLEAR_NO_DOCUMENT_REQUIRED
  assert (await door.call(mark, of(entry), dry_run=True)).dry_run
  assert (await door.call(mark, of(entry))).data == of(entry, exempted=True, reason=None)
  assert (await door.call(mark, of(entry, reason=" Avskrivning "))).data["reason"] == "Avskrivning"
  assert (await door.call(clear, of(entry), dry_run=True)).preview == of(entry, currently_exempt=True)
  assert (await door.call(clear, of(entry))).data == of(entry, exempted=False, removed=True)
  assert (await door.call(clear, of(entry))).data == of(entry, exempted=False, removed=False)


@pytest.mark.asyncio
async def test_the_batch_marks_posted_verifikat_and_reports_the_rest(door: Door, s: Seeded) -> None:
  batch = operations.JOURNAL_ENTRIES_BATCH_NO_DOCUMENT_REQUIRED
  entry, unposted, unknown = str(await posted(door, s)), str(await draft(door, s)), str(uuid4())
  body = {"journal_entry_ids": [entry, unposted, entry, unknown], "reason": "Bokslutspost"}
  assert (await door.call(batch, body, dry_run=True)).preview["would_exempt"] == 1  # type: ignore[index]
  assert await scalar(door.session, "SELECT count(*) FROM journal_entry_no_doc_required WHERE company_id = :c", c=s.company_id) == 0
  assert (await door.call(batch, body)).data == {"exempted": 1, "journal_entry_ids": [entry], "skipped_ids": [unposted, unknown]}
  assert await scalar(door.session, "SELECT reason FROM journal_entry_no_doc_required WHERE journal_entry_id = :id", id=UUID(entry)) == "Bokslutspost"


BODIES: dict[str, dict[str, Any]] = {
  "journal-entries.correct-metadata": {"description": "Hyra"},
  "journal-entries.strike-lines": {"lines": [{"account_number": "5420", "debit_amount": 500}, {"account_number": "1930", "credit_amount": 500}]},
  "journal-entries.redate": {"new_entry_date": "2026-07-03"},
  "journal-entries.update-draft": {
    "fiscal_period_id": str(uuid4()),
    "entry_date": "2026-05-12",
    "description": "Bankavgift",
    "lines": [{"account_number": "6570", "debit_amount": 60}, {"account_number": "1930", "credit_amount": 60}],
  },
  "journal-entries.cancel-draft": {},
  "journal-entries.set-note": {"notes": "x"},
  "journal-entries.set-no-document-required": {},
  "journal-entries.rattelse-log": {},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", [op for op in operations.JOURNAL_ENTRY_OPERATIONS if op.id in BODIES], ids=lambda operation: operation.id)
async def test_a_verifikat_that_is_not_the_companys(door: Door, operation: Operation) -> None:
  elsewhere = await seed_company(door.session)
  theirs = await posted(door, elsewhere)
  for dry_run in (True, False):
    assert (await door.call(operation, of(theirs, **BODIES[operation.id]), dry_run=dry_run)).code == "JOURNAL_ENTRY_NOT_FOUND"
