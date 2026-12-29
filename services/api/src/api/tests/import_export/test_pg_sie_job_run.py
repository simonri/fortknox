"""An SIE import job from its archived file to the ledger, through the worker (the run cases of
src/lib/import/__tests__/sie-job.pg.test.ts)."""

from datetime import date
from typing import Any
from unittest.mock import AsyncMock

import pytest
from api.dimensions.ensure import ensure_company_dimensions
from api.sie import continuity, import_learning, job_contract, job_preparation, job_rpc, job_worker, service
from api.tests.fixtures.pg import scalar
from api.tests.import_export.sie_files import mapping
from api.tests.import_export.sie_job_kit import SieJob, job_row, manifest_of, prepared_job, request_undo, rows, run, submitted_job
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

HEAD = ["#FLAGGA 0", '#PROGRAM "Synthetic" 1', "#SIETYP 4", '#FNAMN "Synthetic AB"', "#RAR 0 20260101 20261231"]
CHART = ['#KONTO 1470 "WIP"', '#KONTO 2081 "Share capital"', '#KONTO 3001 "Sales"', '#DIM 6 "Projekt"']
OPENING = ["#IB 0 1470 5000.00", "#IB 0 2081 -5000.00"]


@pytest.fixture(autouse=True)
def sweep(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  """The bank sweep after an import, which test_sie_post_import_sweep.py covers."""
  mock = AsyncMock(return_value=None)
  monkeypatch.setattr(service, "sweep_bank_rows_after_sie_import", mock)
  return mock


@pytest.fixture(autouse=True)
def learn(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  mock = AsyncMock(return_value={"templates": 0, "parties": None})
  monkeypatch.setattr(import_learning, "learn_from_completed_sie_import", mock)
  return mock


def sales_file(vouchers: int) -> str:
  chart = ['#KONTO 1930 "Bank"', '#KONTO 1930 "Bank"', '#KONTO 3001 "Sales"']
  booked = [f'#VER A {n} 20260201 "Test"\n{{\n#TRANS 1930 {{}} 100\n#TRANS 3001 {{}} -100\n}}' for n in range(1, vouchers + 1)]
  return "\n".join([*HEAD, *chart, *booked])


def same_account(*accounts: str) -> list[dict[str, Any]]:
  return [mapping(account, account) for account in accounts]


async def opening_lines(job: SieJob) -> list[tuple[str, float, float, dict[str, str]]]:
  found = await rows(
    job.session,
    """SELECT l.account_number, l.debit_amount, l.credit_amount, l.dimensions FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id
        WHERE e.company_id = :c AND e.source_type = 'opening_balance' AND e.status = 'posted' ORDER BY l.account_number, l.dimensions::text""",
    c=job.s.company_id,
  )
  return [(line["account_number"], line["debit_amount"], line["credit_amount"], line["dimensions"]) for line in found]


async def sales_job(session: AsyncSession, vouchers: int = 205) -> SieJob:
  mappings = same_account("1930", "3001")
  options = {"importOpeningBalances": False, "updateAccountNames": True, "markImportedNoDocRequired": True}
  return await submitted_job(session, sales_file(vouchers), [*mappings, mappings[0]], **options)


class TestRun:
  async def test_a_file_with_repeated_accounts_is_prepared_resumed_completed_and_undone(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, learn: AsyncMock, sweep: AsyncMock
  ) -> None:
    job = await sales_job(session)
    await prepared_job(job)
    finished = await run(job)
    assert (finished["error_message"], finished["job_state"], finished["transactions_count"]) == (None, "completed", 205)
    result = finished["job_result"]
    assert (result["journalEntriesCreated"], len(result["journalEntryIds"]), result["journalEntryIdsTruncated"]) == (205, 200, True)
    # At most 50 000 vouchers: the IB and adjustment keep the ordinals every earlier job used.
    assert finished["manifest"]["finalOrdinals"] == {"openingBalance": 50_000, "adjustment": 50_001}
    assert await scalar(session, "SELECT count(*) FROM journal_entry_no_doc_required WHERE company_id = :c", c=job.s.company_id) == 205
    kept = "SELECT count(*) FROM sie_import_chunks WHERE import_id = :i AND payload IS NOT NULL"
    assert await scalar(session, f"{kept} AND phase = 'vouchers'", i=job.id) == 0
    # The mapping is remembered and the source's account name taken over.
    assert {
      (row["source_account"], row["target_account"])
      for row in await rows(session, "SELECT * FROM sie_account_mappings WHERE company_id = :c", c=job.s.company_id)
    } == {
      ("1930", "1930"),
      ("3001", "3001"),
    }
    name = "SELECT account_name FROM chart_of_accounts WHERE company_id = :c AND account_number = '1930'"
    assert await scalar(session, name, c=job.s.company_id) == "Konto 1930"

    # The completing run teaches the company once, from the vouchers read before the completion deleted them.
    learn.assert_awaited_once()
    _, learned_job, learned_vouchers, _ = learn.await_args.args
    assert (learned_job["id"], learned_job["job_state"], len(learned_vouchers)) == (str(job.id), "completed", 205)
    assert learned_vouchers[0]["date"] == date(2026, 2, 1)
    assert [line["account"] for line in learned_vouchers[0]["lines"]] == ["1930", "3001"]
    sweep.assert_awaited_once()
    assert await scalar(session, f"{kept} AND phase = 'prepare' AND chunk_no > 100000 AND chunk_no < 200000", i=job.id) == 0

    # An undo through the worker never learns.
    await request_undo(job)
    assert (await run(job))["job_state"] == "undone"
    learn.assert_awaited_once()
    assert await scalar(session, name, c=job.s.company_id) == "Synthetic account"

  async def test_an_import_records_one_business_event_naming_its_submitter(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = AsyncMock(return_value=None)
    monkeypatch.setattr(job_worker, "record_event", recorded)
    job = await sales_job(session, 2)
    sealed = """UPDATE sie_imports SET manifest = manifest || '{"commit_actor": {"type": "api_key", "label": "SIE import: Nyckel"}}' WHERE id = :i"""
    await session.execute(text(sealed), {"i": job.id})
    assert (await run(job))["job_state"] == "completed"
    recorded.assert_awaited_once()
    actor, event = recorded.await_args.kwargs["actor"], recorded.await_args.kwargs["event"]
    assert (actor.type, actor.label, actor.user_id) == ("api_key", "SIE import: Nyckel", str(job.s.user_id))
    assert event["idempotencyKey"] == f"ledger.history_import:sie_import:{job.id}"
    assert event["evidence"]["voucher_count"] == 2

  async def test_a_preparation_out_of_time_goes_on_where_it_stopped(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    job = await sales_job(session)
    clock = {"now": 0.0}

    def tick() -> float:
      clock["now"] += 1
      return clock["now"]

    monkeypatch.setattr(job_contract, "now_ms", tick)
    monkeypatch.setattr(job_preparation, "now_ms", tick)
    claimed = await job.claim()
    assert claimed is not None
    parses = 0
    small = service.parse_sie_file

    def counted(content: str) -> Any:
      nonlocal parses
      parses += 1
      return small(content)

    monkeypatch.setattr(service, "parse_sie_file", counted)
    runs = 1
    while not await service.prepare_sie_job(session, claimed, clock["now"] + 2):
      runs += 1
      assert runs < 50
      claimed = await job_row(job)
    assert runs > 3
    assert parses < runs
    await job_rpc.yield_sie_import_job(session, job.s.company_id, job.id, job.worker, claimed["job_attempt"])
    assert (await run(job, 240_000))["transactions_count"] == 205

  async def test_a_file_no_job_can_be_prepared_from_fails_the_job(self, session: AsyncSession) -> None:
    job = await sales_job(session, 1)
    await session.execute(text("UPDATE sie_imports SET file_storage_path = 'elsewhere.se' WHERE id = :i"), {"i": job.id})
    failed = await run(job)
    assert (failed["job_state"], failed["error_message"]) == ("failed", "Importens arkivlänk är ogiltig.")
    assert await scalar(session, "SELECT import_hold FROM fiscal_periods WHERE id = :p", p=job.s.fiscal_period_id) is None

  async def test_an_opening_balance_difference_is_booked_and_told(self, session: AsyncSession) -> None:
    content = "\n".join([*HEAD, '#KONTO 1930 "Bank"', '#KONTO 2081 "Share capital"', "#IB 0 1930 5000", "#IB 0 2081 -4000"])
    job = await submitted_job(session, content, same_account("1930", "2081"), updateAccountNames=False)
    manifest = await prepared_job(job)
    assert (manifest["openingBalanceRounding"], manifest["openingBalanceDifferenceAccount"]) == (1000, "2099")
    finished = await run(job)
    assert (finished["job_state"], finished["error_message"]) == ("completed", None)
    assert await opening_lines(job) == [("1930", 5000, 0, {}), ("2081", 0, 4000, {}), ("2099", 0, 1000, {})]
    assert "Ingående balanser justerades med 1000 SEK på konto 2099." in finished["job_result"]["warnings"]


async def _fails_in_the_database(session: AsyncSession, *_args: Any) -> Any:
  await session.execute(text("SELECT 1 / 0"))


class TestAReadTheImportCanDoWithout:
  """A read whose loss is only logged runs in a savepoint: the database error must not take the step's transaction."""

  async def test_unreadable_source_vouchers_cost_the_templates_not_the_import(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, learn: AsyncMock
  ) -> None:
    job = await sales_job(session, 2)
    monkeypatch.setattr(job_preparation, "read_sie_source_vouchers", _fails_in_the_database)
    with capture_logs() as logs:
      finished = await run(job)
    assert (finished["job_state"], finished["error_message"], finished["transactions_count"]) == ("completed", None, 2)
    assert "SIE source vouchers unreadable; no templates are learned from this import" in [entry["event"] for entry in logs]
    learn.assert_awaited_once()
    assert learn.await_args.args[2] == []

  async def test_unreadable_closing_balances_leave_the_session_usable(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    differences = [{"account": "1470", "file": 700, "books": 200, "difference": -500}]
    monkeypatch.setattr(continuity, "diagnose_carried_forward_differences", AsyncMock(return_value=differences))
    monkeypatch.setattr(job_preparation, "read_sie_closing_balances", _fails_in_the_database)
    manifest = {"prior_activity": True, "effectiveOpeningBalances": [{"account": "1470", "amount": 700, "yearIndex": 0}]}
    job = {"id": "i", "company_id": "c", "fiscal_period_id": "p", "fiscal_year_start": "2026-01-01", "manifest": manifest}
    assert await job_worker.carried_forward_continuity(session, job, same_account("1470")) == (differences, False)  # type: ignore[arg-type]
    assert await scalar(session, "SELECT 1") == 1


class TestOpeningBalancePerProject:
  """Issue #3313."""

  async def test_the_ib_is_split_per_project(self, session: AsyncSession) -> None:
    sale = ['#VER A 1 20260201 "Arbete"', "{", '#TRANS 1470 {6 "P1"} 100', '#TRANS 3001 {6 "P1"} -100', "}"]
    content = "\n".join([*HEAD, *CHART, *OPENING, '#OIB 0 1470 {6 "P1"} 1200.00', '#OIB 0 1470 {1 "K1"} 99.00', *sale])
    job = await submitted_job(session, content, same_account("1470", "2081", "3001"), updateAccountNames=False)
    await prepared_job(job)
    finished = await run(job)
    assert (finished["error_message"], finished["job_state"]) == (None, "completed")
    # #OIB on dimension 1 (kostnadsställe) resets annually: not carried.
    assert await opening_lines(job) == [("1470", 3800, 0, {}), ("1470", 1200, 0, {"6": "P1"}), ("2081", 0, 5000, {})]

  async def test_the_ib_is_booked_per_account_with_a_notice_when_the_registry_refuses_a_project(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    sale = ['#VER A 1 20260201 "Arbete"', "{", "#TRANS 1470 {} 100", "#TRANS 3001 {} -100", "}"]
    content = "\n".join([*HEAD, *CHART, *OPENING, '#OIB 0 1470 {6 "P1"} 1200.00', *sale])
    job = await submitted_job(session, content, same_account("1470", "2081", "3001"), updateAccountNames=False)
    # Dimensions on, and P1 archived before the import, which leaves it so.
    who = {"c": job.s.company_id, "u": job.s.user_id}
    await session.execute(text("INSERT INTO company_settings (company_id, user_id, dimensions_enabled) VALUES (:c, :u, true)"), who)
    await ensure_company_dimensions(session, job.s.company_id)
    await session.execute(
      text("""INSERT INTO dimension_values (company_id, dimension_id, code, name, is_active)
              SELECT :c, d.id, 'P1', 'Avslutat projekt', false FROM dimensions d WHERE d.company_id = :c AND d.sie_dim_no = 6"""),
      {"c": who["c"]},
    )
    await prepared_job(job)
    finished = await run(job)
    assert (finished["error_message"], finished["job_state"]) == (None, "completed")
    assert await opening_lines(job) == [("1470", 5000, 0, {}), ("2081", 0, 5000, {})]
    result = finished["job_result"]
    assert [notice["severity"] for notice in result["notices"] if notice["code"] == "sie_ib_project_split_refused"] == ["notice"]
    assert "utan fördelning per projekt" in " ".join(result["warnings"])
    assert (await manifest_of(job))["openingBalanceSplitRefused"]["reason"] == "registry"
