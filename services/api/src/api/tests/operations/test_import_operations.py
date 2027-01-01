"""The import operations run their services (port of src/lib/operations/__tests__/imports-bank-undo.test.ts and
imports-opening-balance-review.test.ts, and the SIE undo case of staged-title-no-ids.test.ts). The TS mocked the services and queued the
reads; here they run on real rows."""

from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.api_keys.scope_catalog import TOOL_SCOPE_MAP
from api.common.zod import safe_parse
from api.models.user import User
from api.operations.imports import IMPORTS_BANK_UNDO, IMPORTS_OPENING_BALANCE_REVIEW_ACKNOWLEDGE, IMPORTS_SIE_RESUME, IMPORTS_SIE_UNDO
from api.operations.types import OperationStage
from api.tests.bookkeeping.sie_jobs import SieJob
from api.tests.fixtures.pg import seed_company
from api.tests.import_export.conftest import insert_import, insert_transaction
from api.tests.import_export.sie_job_kit import finish_one, started_job
from api.tests.import_export.test_opening_balance_review import TOKEN, books, set_year, year
from api.tests.operations.door import Door
from api.tests.parties.conftest import company
from api.tests.reports.conftest import Books
from api.worker._enqueue import JobQueueManager
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["books", "company"]

OPERATION_RISK_TIERS = "src/lib/pending-operations/risk-tiers.ts:OPERATION_RISK_TIERS"
SESSION_ROUTE_PARITY = "src/lib/operations/session-route-parity.ts:SESSION_ROUTE_PARITY"
IMPORT_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
TX_ID = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
YEAR = "11111111-1111-4111-8111-111111111111"
IB_ENTRY = "33333333-3333-4333-8333-333333333333"
REVIEW = IMPORTS_OPENING_BALANCE_REVIEW_ACKNOWLEDGE
PREVIEW: dict[str, Any] = {
  "fiscal_period_id": YEAR,
  "period_name": "Räkenskapsår 2026",
  "previous_period_name": "Räkenskapsår 2025",
  "review_token": TOKEN,
  "opening_balance_entry_id": IB_ENTRY,
  "ib_matches_previous_ub": True,
  "checked_accounts": 12,
  "discrepancies": [],
}


def accepts(operation: Any, body: dict[str, Any]) -> bool:
  return safe_parse(operation.input, body).error is None


def stage_of(operation: Any) -> OperationStage:
  stage: OperationStage = operation.mcp.stage
  return stage


class TestBankUndoInput:
  def test_takes_the_import_id_or_one_transaction_id_exactly_one_of_them(self) -> None:
    assert accepts(IMPORTS_BANK_UNDO, {"bank_file_import_id": IMPORT_ID})
    assert accepts(IMPORTS_BANK_UNDO, {"transaction_id": TX_ID})
    assert not accepts(IMPORTS_BANK_UNDO, {"bank_file_import_id": IMPORT_ID, "transaction_id": TX_ID})
    assert not accepts(IMPORTS_BANK_UNDO, {})
    assert not accepts(IMPORTS_BANK_UNDO, {"transaction_id": "nope"})

  def test_stages_the_undo_pinned_to_the_import_the_dry_run_resolved(self) -> None:
    pin = stage_of(IMPORTS_BANK_UNDO).pin_params
    assert pin is not None
    staged = pin({"transaction_id": TX_ID}, {"bank_file_import_id": IMPORT_ID, "would_delete_transactions": 3})
    assert staged == {"bank_file_import_id": IMPORT_ID}
    assert accepts(IMPORTS_BANK_UNDO, staged)


@pytest.mark.asyncio
class TestBankUndoByTransactionId:
  @pytest_asyncio.fixture
  async def door(self, session: AsyncSession, company: UUID, user: User) -> Door:
    return Door(session, company, user.id)

  async def left(self, door: Door) -> set[str]:
    rows = await door.session.execute(text("SELECT id FROM transactions WHERE company_id = :c"), {"c": door.company_id})
    return {str(row) for row in rows.scalars()}

  async def test_resolves_the_import_from_the_transaction_and_previews_its_undo(self, door: Door) -> None:
    import_id = await insert_import(door.session, door.company_id, door.user_id)
    row = str(await insert_transaction(door.session, door.company_id, door.user_id, bank_file_import_id=import_id))
    outcome = await door.call(IMPORTS_BANK_UNDO, {"transaction_id": row}, dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert outcome.preview is not None
    assert {key: outcome.preview[key] for key in ("bank_file_import_id", "would_delete_transactions", "skipped_booked")} == {
      "bank_file_import_id": str(import_id),
      "would_delete_transactions": 1,
      "skipped_booked": 0,
    }
    assert await self.left(door) == {row}

  async def test_runs_the_undo_on_the_resolved_import(self, door: Door) -> None:
    import_id = await insert_import(door.session, door.company_id, door.user_id)
    row = await insert_transaction(door.session, door.company_id, door.user_id, bank_file_import_id=import_id)
    await insert_transaction(door.session, door.company_id, door.user_id, bank_file_import_id=import_id)
    other = await insert_transaction(door.session, door.company_id, door.user_id)
    outcome = await door.call(IMPORTS_BANK_UNDO, {"transaction_id": str(row)})
    assert outcome.data == {"bank_file_import_id": str(import_id), "deleted_transactions": 2, "skipped_booked": 0, "skipped_match_history": 0}
    assert await self.left(door) == {str(other)}

  async def test_404s_a_transaction_that_did_not_come_from_a_bank_file_import_deleting_nothing(self, door: Door) -> None:
    row = str(await insert_transaction(door.session, door.company_id, door.user_id))
    outcome = await door.call(IMPORTS_BANK_UNDO, {"transaction_id": row})
    assert (outcome.ok, outcome.code) == (False, "BANK_FILE_UNDO_NOT_FOUND")
    assert outcome.details == {"transaction_id": row, "reason": "The transaction did not come from a bank file import."}
    assert await self.left(door) == {row}

  async def test_404s_a_transaction_id_outside_the_company(self, door: Door) -> None:
    other = await seed_company(door.session)
    theirs = Door(door.session, other.company_id, other.user_id)
    import_id = await insert_import(theirs.session, theirs.company_id, theirs.user_id)
    row = str(await insert_transaction(theirs.session, theirs.company_id, theirs.user_id, bank_file_import_id=import_id))
    outcome = await door.call(IMPORTS_BANK_UNDO, {"transaction_id": row})
    assert (outcome.ok, outcome.code) == (False, "BANK_FILE_UNDO_NOT_FOUND")
    assert await self.left(theirs) == {row}


class TestOpeningBalanceReviewContract:
  def test_is_a_staged_low_risk_bookkeeping_write_tool_covering_the_review_dialogs_route(self) -> None:
    assert (REVIEW.kind, REVIEW.scope, REVIEW.risk, REVIEW.http) == ("write", "bookkeeping:write", "low", None)
    assert REVIEW.mcp is not None
    assert (REVIEW.mcp.name, stage_of(REVIEW).pending_type) == ("gnubok_acknowledge_opening_balance_review", "acknowledge_opening_balance_review")
    assert TOOL_SCOPE_MAP["gnubok_acknowledge_opening_balance_review"] == "bookkeeping:write"
    description = REVIEW.mcp.description or ""
    assert description.startswith("Stage ")
    assert len(description) <= 280

  @pytest.mark.needs_stub(OPERATION_RISK_TIERS)
  def test_the_approval_is_tiered_low_like_the_operation(self) -> None:
    """Part of the contract case above: the tier table is agent.api.13's."""
    from api.agent.service import OPERATION_RISK_TIERS as tiers  # type: ignore[attr-defined]

    assert tiers["acknowledge_opening_balance_review"] == "low"

  @pytest.mark.needs_stub(SESSION_ROUTE_PARITY)
  def test_the_dashboards_route_is_covered_by_the_tool(self) -> None:
    """Part of the contract case above: the parity table is agent.api.10's."""
    from api.agent.service import SESSION_ROUTE_PARITY as parity  # type: ignore[attr-defined]

    entry = parity["POST /api/bookkeeping/fiscal-periods/:id/opening-balance-review"]
    assert (entry["status"], list(entry["by"])) == ("covered", ["gnubok_acknowledge_opening_balance_review"])

  def test_takes_the_year_and_optionally_the_review_and_ib_verifikat_it_pins(self) -> None:
    assert accepts(REVIEW, {"fiscal_period_id": YEAR})
    assert accepts(REVIEW, {"fiscal_period_id": YEAR, "review_token": TOKEN, "opening_balance_entry_id": None})
    assert not accepts(REVIEW, {"fiscal_period_id": "Räkenskapsår 2026"})
    assert not accepts(REVIEW, {"fiscal_period_id": YEAR, "review_token": "abc"})
    assert not accepts(REVIEW, {})

  def test_declares_the_refusals_its_door_can_answer(self) -> None:
    assert {"OB_PERIOD_NOT_FOUND", "OB_REVIEW_NOT_PENDING", "OB_REVIEW_CHANGED", "OB_REVIEW_IMPORT_RUNNING", "FORBIDDEN"} <= set(REVIEW.error_codes)

  def test_titles_the_staged_confirmation_with_the_year_never_an_id(self) -> None:
    title = stage_of(REVIEW).title
    assert title({"fiscal_period_id": YEAR}, PREVIEW) == "Bekräfta granskningen av ingående balanser för Räkenskapsår 2026"
    assert YEAR not in title({"fiscal_period_id": YEAR}, {})

  def test_pins_the_approval_to_the_review_token_and_ib_verifikat_the_preview_compared(self) -> None:
    pin = stage_of(REVIEW).pin_params
    assert pin is not None
    pinned = pin({"fiscal_period_id": YEAR}, PREVIEW)
    assert pinned == {"fiscal_period_id": YEAR, "review_token": TOKEN, "opening_balance_entry_id": IB_ENTRY}
    assert accepts(REVIEW, pinned)
    # A year without an IB verifikat pins null, so one booked before the approval is refused.
    without = pin({"fiscal_period_id": YEAR}, {**PREVIEW, "opening_balance_entry_id": None})
    assert without == {"fiscal_period_id": YEAR, "review_token": TOKEN, "opening_balance_entry_id": None}
    assert accepts(REVIEW, without)

  def test_shows_the_approver_the_year_and_that_the_ib_equals_the_previous_ub(self) -> None:
    show = stage_of(REVIEW).preview
    assert show is not None
    shown = show({"fiscal_period_id": YEAR}, PREVIEW)
    assert (shown["fiscal_year"], shown["previous_fiscal_year"]) == ("Räkenskapsår 2026", "Räkenskapsår 2025")
    assert (shown["ib_matches_previous_ub"], shown["compared_accounts"], shown["opening_balance_differences"]) == (True, 12, [])

  def test_shows_every_differing_account_with_its_difference_and_keeps_the_full_rows_for_the_agent(self) -> None:
    rows = [
      {"account_number": "1930", "account_name": "Företagskonto", "previous_ub_net": 10500, "current_ib_net": 10000, "difference": 500},
      {"account_number": "2099", "account_name": "Årets resultat", "previous_ub_net": -10500, "current_ib_net": -10000, "difference": -500},
    ]
    show = stage_of(REVIEW).preview
    assert show is not None
    shown = show({"fiscal_period_id": YEAR}, {**PREVIEW, "ib_matches_previous_ub": False, "discrepancies": rows})
    assert [line.replace("\u00a0", " ") for line in shown["opening_balance_differences"]] == ["1930: 500,00 kr", "2099: \u2212500,00 kr"]
    assert shown["discrepancies"] == rows
    assert "although the IB differs" in shown["will"]


@pytest.mark.asyncio
class TestOpeningBalanceReviewRun:
  async def test_previews_and_commits_through_the_review_dialogs_service(self, books: Books) -> None:
    door = Door(books.session, books.company_id, books.user_id)
    asked = {"fiscal_period_id": str(books.period_id)}
    dry = await door.call(REVIEW, asked, dry_run=True)
    assert (dry.ok, dry.dry_run) == (True, True)
    assert dry.preview is not None
    assert (dry.preview["period_name"], dry.preview["ib_matches_previous_ub"]) == ("Räkenskapsår 2026", True)
    assert (await year(books))["opening_balance_review_token"] == UUID(TOKEN)

    pin = stage_of(REVIEW).pin_params
    assert pin is not None
    committed = await door.call(REVIEW, pin(asked, dry.preview))
    assert committed.ok, committed
    assert (await year(books))["opening_balance_review_token"] is None

  async def test_passes_a_refusal_through_as_its_code(self, books: Books) -> None:
    await set_year(
      books,
      opening_balance_review_token=None,
      opening_balance_review_reason=None,
      opening_balance_review_import_id=None,
      opening_balance_review_entry_id=None,
    )
    outcome = await Door(books.session, books.company_id, books.user_id).call(REVIEW, {"fiscal_period_id": str(books.period_id)}, dry_run=True)
    assert (outcome.ok, outcome.code) == (False, "OB_REVIEW_NOT_PENDING")


class TestSieUndoTitle:
  def test_an_sie_import_undo_is_titled_with_the_file_name_and_with_nothing_when_there_is_none(self) -> None:
    title = stage_of(IMPORTS_SIE_UNDO).title
    assert title({"import_id": IMPORT_ID}, {"import_id": IMPORT_ID, "filename": "bokslut-2025.se"}) == "Ångra SIE-import: bokslut-2025.se"
    assert title({"import_id": IMPORT_ID}, {"import_id": IMPORT_ID}) == "Ångra SIE-import"


@pytest.mark.asyncio
class TestSieActions:
  """Python-only: the undo and the resume wake the import worker, and only when something was asked for."""

  async def state(self, job: SieJob) -> str:
    return str((await job.session.execute(text("SELECT job_state FROM sie_imports WHERE id = :i"), {"i": job.id})).scalar_one())

  async def test_an_undo_asks_for_the_reversal_and_wakes_the_worker(self, session: AsyncSession, job_queue_manager: JobQueueManager) -> None:
    job = await started_job(session)
    await finish_one(job)
    job_queue_manager._enqueued_jobs.clear()
    door, body = Door(session, job.s.company_id, job.s.user_id), {"import_id": str(job.id)}
    dry = await door.call(IMPORTS_SIE_UNDO, body, dry_run=True)
    assert (dry.ok, dry.dry_run, await self.state(job), job_queue_manager._enqueued_jobs) == (True, True, "completed", [])

    outcome = await door.call(IMPORTS_SIE_UNDO, body)
    assert (outcome.ok, outcome.data["accepted"], await self.state(job)) == (True, True, "undoing")
    assert [args for _, args, _, _ in job_queue_manager._enqueued_jobs] == [(str(job.id),)]

  async def test_an_unknown_import_is_refused_without_waking_the_worker(
    self, session: AsyncSession, company: UUID, user: User, job_queue_manager: JobQueueManager
  ) -> None:
    for operation in (IMPORTS_SIE_UNDO, IMPORTS_SIE_RESUME):
      outcome = await Door(session, company, user.id).call(operation, {"import_id": str(uuid4())})
      assert (outcome.ok, outcome.code) == (False, "NOT_FOUND")
    assert job_queue_manager._enqueued_jobs == []
