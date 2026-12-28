"""The SIE job's database protocol on real Postgres (port of src/lib/import/__tests__/sie-job.pg.test.ts; its three cases
through preparation and the worker are test_pg_sie_job_run.py's): the lease, the prepared chunks, their verifikat, the
completion and the undo."""

import re
from contextlib import asynccontextmanager
from datetime import date
from typing import Any
from uuid import uuid4

import pytest
from api.bookkeeping.fiscal_year_reset_rpc import get_fiscal_year_reset_eligibility, reset_fiscal_year
from api.bookkeeping.journal_rpc import RpcError
from api.migration_providers.service import compute_prior_opening_balances
from api.reconciliation.sie_import_reconcile import reconcile_sie_import
from api.sie import job_rpc as rpc
from api.sie import job_writer as writer
from api.sie import service as sie
from api.tests.bookkeeping.sie_jobs import SieJob, job_manifest
from api.tests.fixtures.pg import as_user, insert_document, insert_transaction, refused, scalar
from api.tests.import_export.sie_job_kit import (
  SOURCE_HASH,
  add_account,
  add_year,
  batch_count,
  complete,
  finish_one,
  job_row,
  lease,
  manifest_of,
  next_opening,
  period_row,
  post_entry,
  request_undo,
  row,
  rows,
  started_job,
  undo,
  undo_step,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

START = pytest.mark.needs_stub("api.sie.service.start_sie_import_job")
ACKNOWLEDGE = pytest.mark.needs_stub("api.sie.service.acknowledge_sie_opening_balance_review")


@asynccontextmanager
async def rejects(match: str, code: str | None = None) -> Any:
  with pytest.raises(RpcError, match=match) as raised:
    yield
  if code is not None:
    assert raised.value.code == code


async def prepared(session: AsyncSession, *chunks: list[int]) -> SieJob:
  """A sealed job whose chunks hold the vouchers at the given ordinals."""
  job = await started_job(session)
  await job.prepare([[job.voucher(n, "A", n + 1) for n in chunk] for chunk in chunks], await manifest_of(job))
  return job


async def set_year(session: AsyncSession, period_id: Any, column: str) -> Any:
  return (await period_row(session, period_id))[column]


class TestNextYearsOpeningBalance:
  async def test_a_finished_import_asks_for_a_review_of_the_next_years_ib_and_an_undo_asks_again(self, session: AsyncSession) -> None:
    job = await started_job(session)
    year, entry = await next_opening(job)
    lines = "SELECT * FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY id"
    original = (await row(session, "SELECT * FROM journal_entries WHERE id = :e", e=entry), await rows(session, lines, e=entry))
    await finish_one(job)
    finished = await job_row(job)
    assert finished["job_state"] == "completed"
    receipt = finished["job_result"]["nextPeriodOpeningBalanceReview"]
    assert receipt == {**receipt, "nextPeriodId": str(year), "openingBalanceEntryId": str(entry), "importId": str(job.id), "reason": "import"}
    assert finished["manifest"]["nextPeriodOpeningBalanceReview"] == receipt
    assert "inte ändrats automatiskt" in finished["job_result"]["warnings"][0]

    await undo(job)
    renewed = await period_row(session, year)
    assert renewed["opening_balance_review_reason"] == "undo"
    assert str(renewed["opening_balance_review_token"]) != receipt["reviewToken"]
    assert renewed["opening_balance_entry_id"] == entry
    assert (await row(session, "SELECT * FROM journal_entries WHERE id = :e", e=entry), await rows(session, lines, e=entry)) == original
    assert await manifest_of(job) == finished["manifest"]

  @ACKNOWLEDGE
  async def test_only_the_named_review_of_the_named_entry_is_acknowledged(self, session: AsyncSession) -> None:
    job = await started_job(session)
    year, entry = await next_opening(job)
    await finish_one(job)
    token = (await job_row(job))["job_result"]["nextPeriodOpeningBalanceReview"]["reviewToken"]
    acknowledge = sie.acknowledge_sie_opening_balance_review
    company, user = job.s.company_id, job.s.user_id
    async with rejects("company write access"):
      await acknowledge(session, uuid4(), year, user, token, entry)
    async with rejects("not found"):
      await acknowledge(session, company, uuid4(), user, token, entry)
    for other_token, other_entry in ((uuid4(), entry), (token, uuid4())):
      async with rejects("changed"):
        await acknowledge(session, company, year, user, other_token, other_entry)
    await acknowledge(session, company, year, user, token, entry)
    assert await set_year(session, year, "opening_balance_review_token") is None
    logged = "SELECT count(*) FROM audit_log WHERE company_id = :c AND description = 'Manual review of adjacent-year opening balance confirmed'"
    assert await scalar(session, logged, c=company) == 1

  async def test_leaves_a_year_that_does_not_follow_alone(self, session: AsyncSession) -> None:
    job = await started_job(session)
    year, _ = await next_opening(job, 2028)
    await finish_one(job)
    assert await set_year(session, year, "opening_balance_review_token") is None
    assert "nextPeriodOpeningBalanceReview" not in (await job_row(job))["job_result"]

  @pytest.mark.parametrize("derived", [False, True])
  async def test_an_undo_of_an_import_that_booked_nothing_asks_for_no_review(self, session: AsyncSession, derived: bool) -> None:
    job = await started_job(session)
    year = await add_year(job, 2027) if derived else (await next_opening(job))[0]
    await undo(job)
    assert await set_year(session, year, "opening_balance_review_token") is None

  async def test_a_derived_ib_is_reviewed_when_the_year_before_is_undone_never_on_completion(self, session: AsyncSession) -> None:
    """crm#1099: the next year has no IB verifikat, its IB is derived from this year's lines."""
    job = await started_job(session)
    year = await add_year(job, 2027)
    await finish_one(job)
    assert "nextPeriodOpeningBalanceReview" not in (await job_row(job))["job_result"]
    assert await set_year(session, year, "opening_balance_review_token") is None
    await undo(job)
    flagged = await period_row(session, year)
    assert (flagged["opening_balance_review_reason"], flagged["opening_balance_review_import_id"]) == ("undo", job.id)
    assert flagged["opening_balance_review_entry_id"] is None
    assert flagged["opening_balance_review_token"] is not None
    result = (await job_row(job))["job_result"]
    receipt = result["nextPeriodOpeningBalanceReview"]
    assert (receipt["nextPeriodId"], receipt["openingBalanceEntryId"], receipt["reason"]) == (str(year), None, "undo")
    assert receipt["reviewToken"] == str(flagged["opening_balance_review_token"])
    assert "räknades fram från föregående räkenskapsår" in result["warnings"][-1]

  @pytest.mark.needs_stub("api.migration_providers.service.compute_prior_opening_balances")
  async def test_an_ib_booked_after_the_undo_carries_into_later_years_without_the_undone_year(self, session: AsyncSession) -> None:
    job = await started_job(session)
    year = await add_year(job, 2027)
    await finish_one(job)
    await add_account(job, "2091", "Equity", "equity", 2, "credit")
    await post_entry(job, year, date(2027, 3, 1), "manual", [("1930", 10, 0), ("3001", 0, 10)])
    await undo(job)
    await post_entry(job, year, date(2027, 1, 1), "opening_balance", [("1930", 500, 0), ("2091", 0, 500)])
    carried = await compute_prior_opening_balances(session, job.s.company_id, "2028-01-01")
    # 2027 earned 10 and was never closed: the derived IB carries it on 2099.
    assert sorted((line["account_number"], float(line["debit"]), float(line["credit"])) for line in carried) == [
      ("1930", 510, 0),
      ("2091", 0, 500),
      ("2099", 0, 10),
    ]


class TestImportHistory:
  async def test_a_year_with_import_history_is_never_reset(self, session: AsyncSession) -> None:
    job = await started_job(session)
    await finish_one(job)
    company, period, user = job.s.company_id, job.s.fiscal_period_id, job.s.user_id
    for undone in (False, True):
      if undone:
        await undo(job)
      result = await get_fiscal_year_reset_eligibility(session, company, period, user)
      assert result["eligible"] is False
      assert {"code": "retained_import_history"} in result["blockers"]
      reset = await reset_fiscal_year(session, company, period, "2026", user)
      assert reset["code"] == "FISCAL_YEAR_RESET_INELIGIBLE"
    assert await batch_count(job) == 1

  async def test_the_job_is_never_deleted(self, session: AsyncSession) -> None:
    job = await started_job(session)
    async with refused(session, "cannot be deleted"):
      await session.execute(text("DELETE FROM sie_imports WHERE id = :i"), {"i": job.id})


class TestAudit:
  async def test_a_chunk_audit_is_chosen_before_the_writes_and_names_every_verifikat_once(self, session: AsyncSession) -> None:
    job = await started_job(session)
    await sie.set_sie_import_audit_mode(*lease(job), "chunk")
    await job.prepare([[job.voucher(0, "A", 1), job.voucher(1, "A", 2)]], await manifest_of(job))
    receipt = await job.commit_chunk(0)
    assert await job.commit_chunk(0) == receipt
    audited = "SELECT new_state FROM audit_log WHERE company_id = :c AND table_name = :t"
    assert await rows(session, audited, c=job.s.company_id, t="journal_entries") == []
    (chunk,) = await rows(session, audited, c=job.s.company_id, t="sie_import_chunks")
    assert chunk["new_state"]["entries"] == receipt["inserted_entries"]
    assert re.fullmatch("[a-f0-9]{64}", chunk["new_state"]["payload_hash"])
    async with rejects("before journal writes", "55000"):
      await sie.set_sie_import_audit_mode(*lease(job), "full")

  async def test_every_verifikat_is_audited_by_default(self, session: AsyncSession) -> None:
    job = await prepared(session, [0])
    entry_id = (await job.commit_chunk(0))["inserted_entries"][0]["id"]
    logged = "SELECT count(*) FROM audit_log WHERE table_name = 'journal_entries' AND record_id = CAST(CAST(:e AS text) AS uuid)"
    assert await scalar(session, logged, e=entry_id) > 0


class TestAdmission:
  @START
  async def test_a_source_year_outside_the_period_is_refused(self, session: AsyncSession) -> None:
    job = await started_job(session)
    forged = job_manifest()
    forged["input"]["fiscalYear"] = {"start": "2025-01-01", "end": "2025-12-31"}
    async with rejects("source fiscal year"):
      await sie.start_sie_import_job(session, job.s.company_id, job.s.user_id, job.s.fiscal_period_id, "wrong-year.se", "b" * 64, forged)

  @START
  async def test_a_caller_cannot_supply_progress(self, session: AsyncSession) -> None:
    job = await started_job(session)
    await rpc.fail_sie_preparation(*lease(job), "Test refusal")
    forged = {**job_manifest(), "snapshotComplete": True, "preparedGroups": 9999, "preparationTotals": {"entries": 1}, "prior_activity": True}
    started = await job.start("b" * 64, forged)
    assert started["manifest"] == {**job_manifest(), "originalSource": None, "prior_activity": False}
    assert started["chunks_done"] == 0

  @START
  async def test_the_admission_holds_the_year(self, session: AsyncSession) -> None:
    job = await started_job(session)
    await finish_one(job)
    year = await add_year(job, 2027)
    manifest = job_manifest()
    manifest["input"]["fiscalYear"] = {"start": "2027-01-01", "end": "2027-12-31"}
    started = await sie.start_sie_import_job(session, job.s.company_id, job.s.user_id, year, "2027.se", "c" * 64, manifest)
    assert await set_year(session, year, "import_hold") == started["id"]

  @pytest.mark.needs_stub("api.sie.service: start_sie_import_job, request_sie_import_undo")
  async def test_an_undo_waits_for_another_years_import(self, session: AsyncSession) -> None:
    job = await started_job(session)
    await finish_one(job)
    year = await add_year(job, 2027)
    manifest = job_manifest()
    manifest["input"]["fiscalYear"] = {"start": "2027-01-01", "end": "2027-12-31"}
    await sie.start_sie_import_job(session, job.s.company_id, job.s.user_id, year, "2027.se", "b" * 64, manifest)
    async with rejects("Another SIE execution"):
      await sie.request_sie_import_undo(session, job.s.company_id, job.id, job.s.user_id)

  @pytest.mark.needs_stub("api.sie.service: replace_sie_import_job, resume_sie_import_job")
  async def test_a_replacement_waits_through_a_resume_and_takes_over_the_year(self, session: AsyncSession) -> None:
    job = await started_job(session)
    await finish_one(job)
    given = (job.s.company_id, job.s.user_id, job.s.fiscal_period_id, "synthetic.se", SOURCE_HASH, job_manifest(), job.id)
    following = await sie.replace_sie_import_job(session, *given)
    assert (await sie.replace_sie_import_job(session, *given))["id"] == following["id"]
    assert (await sie.resume_sie_import_job(session, job.s.company_id, following["id"], job.s.user_id))["job_state"] == "queued"
    assert await sie.claim_sie_import_job(session, job.worker, following["id"]) is None
    await job.claimed()
    for _ in range(2):
      await undo_step(job)
    assert await set_year(session, job.s.fiscal_period_id, "import_hold") == following["id"]
    claimed = await sie.claim_sie_import_job(session, job.worker, following["id"])
    assert claimed is not None
    assert claimed["id"] == following["id"]

  @START
  async def test_an_undone_file_is_imported_again_after_the_import_it_replaces(self, session: AsyncSession) -> None:
    job = await started_job(session)
    await finish_one(job)
    await undo(job)
    started = await sie.start_sie_import_job(
      session, job.s.company_id, job.s.user_id, job.s.fiscal_period_id, "synthetic.se", SOURCE_HASH, job_manifest(), job.id
    )
    assert started["supersedes_import_id"] == job.id
    assert started["manifest"]["prior_activity"] is False

  @pytest.mark.needs_stub("api.sie.service: start_sie_import_job, acquire_sie_period_read, finish_sie_period_read")
  async def test_a_download_and_an_import_exclude_each_other(self, session: AsyncSession) -> None:
    job = await started_job(session)
    company = job.s.company_id
    async with rejects("SIE_IMPORT_HOLD"):
      await sie.acquire_sie_period_read(session, company, "report_export")
    await rpc.fail_sie_preparation(*lease(job), "Synthetic refusal")
    token = await sie.acquire_sie_period_read(session, company, "report_export")
    async with rejects("(?i)export|submission"):
      await sie.start_sie_import_job(session, company, job.s.user_id, job.s.fiscal_period_id, "synthetic.se", "c" * 64, job_manifest())
    await sie.finish_sie_period_read(session, company, token, True)
    async with rejects("expired"):
      await sie.finish_sie_period_read(session, company, token, True)


class TestChunks:
  async def test_a_written_chunk_answers_its_receipt_again(self, session: AsyncSession) -> None:
    job = await prepared(session, [0], [1])
    first = await job.commit_chunk(0)
    assert await job.commit_chunk(0) == first
    assert await batch_count(job) == 1
    assert await scalar(session, "SELECT last_number FROM voucher_sequences WHERE company_id = :c", c=job.s.company_id) == 1
    await job.commit_chunk(1)
    after = await job_row(job)
    assert (after["job_state"], after["chunks_done"], after["transactions_count"]) == ("finalizing", 2, 2)

  async def test_a_reconciled_job_goes_on_and_the_old_attempt_is_stale(self, session: AsyncSession) -> None:
    job = await prepared(session, [0], [1])
    await job.commit_chunk(0)
    after = await reconcile_sie_import(session, job.s.company_id, job.id, job.s.user_id)
    assert (after["job_state"], after["chunks_done"]) == ("running", 1)
    async with rejects("stale", "55000"):
      await job.commit_chunk(1)

  async def test_a_lease_that_lapsed_or_is_anothers_writes_nothing(self, session: AsyncSession) -> None:
    job = await prepared(session, [0])
    async with rejects("stale", "55000"):
      await writer.import_sie_chunk(session, job.s.company_id, job.id, uuid4(), job.attempt, "vouchers", 0)
    await session.execute(text("UPDATE sie_imports SET lease_until = clock_timestamp() - interval '1 second' WHERE id = :i"), {"i": job.id})
    async with rejects("stale", "55000"):
      await job.commit_chunk(0)

  async def test_an_actor_who_may_no_longer_write_stops_the_job(self, session: AsyncSession) -> None:
    job = await prepared(session, [0])
    await session.execute(text("UPDATE company_members SET role = 'viewer' WHERE company_id = :c"), {"c": job.s.company_id})
    async with rejects("company write access", "42501"):
      await job.commit_chunk(0)

  async def test_chunks_are_written_in_order_and_the_year_stays_open_meanwhile(self, session: AsyncSession) -> None:
    job = await prepared(session, [0], [1])
    async with rejects("out of order", "55000"):
      await job.commit_chunk(1)
    async with refused(session, "unfinished"):
      await session.execute(text("UPDATE fiscal_periods SET is_closed = true WHERE id = :p"), {"p": job.s.fiscal_period_id})

  async def test_an_unbalanced_chunk_leaves_nothing(self, session: AsyncSession) -> None:
    job = await started_job(session)
    voucher = job.voucher(0, "A", 1)
    voucher["lines"][1]["credit_amount"] = 90
    await job.prepare([[voucher]], await manifest_of(job))
    async with rejects("A1 is unbalanced"):
      await writer.import_sie_chunk(*lease(job), "vouchers", 0)
    assert await batch_count(job) == 0
    assert (await job_row(job))["chunks_done"] == 0
    assert await rows(session, "SELECT 1 FROM voucher_sequences WHERE company_id = :c", c=job.s.company_id) == []

  async def test_a_voucher_dated_outside_the_year_is_refused(self, session: AsyncSession) -> None:
    job = await started_job(session)
    await job.prepare([[{**job.voucher(0, "A", 1), "date": "2025-02-01"}]], await manifest_of(job))
    async with rejects("outside the target fiscal period", "22023"):
      await writer.import_sie_chunk(*lease(job), "vouchers", 0)
    assert await batch_count(job) == 0

  async def test_another_companys_account_is_refused(self, session: AsyncSession) -> None:
    job = await started_job(session)
    voucher = job.voucher(0, "A", 1)
    voucher["lines"][0]["account_id"] = str(uuid4())
    await job.prepare([[voucher]], await manifest_of(job))
    async with rejects("does not belong to company", "42501"):
      await writer.import_sie_chunk(*lease(job), "vouchers", 0)

  async def test_a_number_the_year_already_holds_is_refused_by_its_voucher(self, session: AsyncSession) -> None:
    job = await started_job(session)
    await job.prepare([[job.voucher(0, "A", 1)], [job.voucher(1, "A", 1)]], await manifest_of(job))
    await job.commit_chunk(0)
    async with rejects("SIE conflicting voucher A1", "23505"):
      await writer.import_sie_chunk(*lease(job), "vouchers", 1)

  async def test_a_saved_chunk_keeps_its_payload(self, session: AsyncSession) -> None:
    job = await started_job(session)
    voucher = job.voucher(0, "A", 1)
    await sie.save_sie_import_chunk(*lease(job), "vouchers", 0, [voucher])
    await sie.save_sie_import_chunk(*lease(job), "vouchers", 0, [voucher])
    async with rejects("changed payload", "23505"):
      await sie.save_sie_import_chunk(*lease(job), "vouchers", 0, [{**voucher, "description": "Another text"}])
    async with rejects("not found", "P0002"):
      await writer.import_sie_chunk(session, uuid4(), job.id, job.worker, job.attempt, "vouchers", 0)

  @pytest.mark.parametrize("changed", [{"sieImportId": str(uuid4())}, {"sourceOrdinal": -1}, {"sourceType": "manual"}, {"lines": None}])
  async def test_a_chunk_without_its_provenance_is_not_saved(self, session: AsyncSession, changed: dict[str, Any]) -> None:
    job = await started_job(session)
    async with rejects("invalid provenance", "22023"):
      await sie.save_sie_import_chunk(*lease(job), "vouchers", 0, [{**job.voucher(0, "A", 1), **changed}])

  async def test_a_preparation_is_sealed_only_whole_and_with_the_approved_input(self, session: AsyncSession) -> None:
    job = await started_job(session)
    await sie.save_sie_import_chunk(*lease(job), "vouchers", 1, [job.voucher(0, "A", 1)])
    async with rejects("incomplete", "55000"):
      await sie.seal_sie_import_preparation(*lease(job), await manifest_of(job), 1)
    await sie.save_sie_import_chunk(*lease(job), "vouchers", 0, [job.voucher(1, "A", 2)])
    async with rejects("approved input changed", "23514"):
      await sie.seal_sie_import_preparation(*lease(job), {"input": {}}, 2)
    async with rejects("Invalid SIE preparation progress"):
      await rpc.checkpoint_sie_preparation(*lease(job), {**await manifest_of(job), "prior_activity": True}, 1)
    await rpc.checkpoint_sie_preparation(*lease(job), {**await manifest_of(job), "preparedGroups": 2}, 2)
    async with rejects("Invalid SIE preparation progress"):
      await rpc.checkpoint_sie_preparation(*lease(job), await manifest_of(job), 1)
    await sie.seal_sie_import_preparation(*lease(job), await manifest_of(job), 2)
    assert (await job_row(job))["job_phase"] == "vouchers"


class TestFinalOrdinals:
  """The job's IB and migration adjustment follow its vouchers (sie_final_ordinals)."""

  async def _completed(self, job: SieJob, ordinals: list[int], adjustment_at: int, sealed: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    vouchers = [job.voucher(ordinal, "A", n + 1) for n, ordinal in enumerate(ordinals)]
    adjustment = {**job.voucher(adjustment_at, "A", 1), "sourceId": "MIGRATION_ADJUSTMENT", "sourceSeries": None, "sourceNumber": None}
    await sie.save_sie_import_chunk(*lease(job), "finalize", 0, [adjustment])
    await job.prepare([vouchers], {**await manifest_of(job), **sealed})
    await job.commit_chunk(0)
    await writer.import_sie_chunk(*lease(job), "finalize", 0)
    await complete(job)
    written = await rows(job.session, "SELECT id, source_ordinal FROM journal_entries WHERE import_batch_id = :i ORDER BY source_ordinal", i=job.id)
    return written, await job_row(job)

  async def test_the_adjustment_is_found_where_the_job_sealed_it(self, session: AsyncSession) -> None:
    job = await started_job(session)
    sealed = {"finalOrdinals": {"openingBalance": 1_000_000, "adjustment": 1_000_001}}
    written, completed = await self._completed(job, [50_000, 50_001], 1_000_001, sealed)
    assert [entry["source_ordinal"] for entry in written] == [50_000, 50_001, 1_000_001]
    assert completed["job_state"] == "completed"
    assert completed["manifest"]["adjustmentEntryId"] == str(written[2]["id"])

  async def test_a_job_sealed_without_the_ordinals_used_50_001(self, session: AsyncSession) -> None:
    written, completed = await self._completed(await started_job(session), [0], 50_001, {})
    assert completed["manifest"]["adjustmentEntryId"] == str(written[1]["id"])


class TestUndo:
  async def test_reverses_its_verifikat_once_as_the_one_who_asked(self, session: AsyncSession) -> None:
    job = await prepared(session, [0], [1])
    await job.commit_chunk(0)
    await request_undo(job, "api_key", "SIE undo: key")
    await job.claimed()
    assert await undo_step(job) == {"reversed": 1, "done": False}
    assert await undo_step(job) == {"reversed": 0, "done": True}
    (original, storno) = await rows(
      session,
      """SELECT status, commit_method, committed_actor_type, committed_actor_label FROM journal_entries
          WHERE company_id = :c ORDER BY voucher_number""",
      c=job.s.company_id,
    )
    assert original["status"] == "reversed"
    assert (storno["status"], storno["commit_method"]) == ("posted", "migration")
    assert (storno["committed_actor_type"], storno["committed_actor_label"]) == ("api_key", "SIE undo: key")
    assert await set_year(session, job.s.fiscal_period_id, "import_hold") is None

  async def test_the_completed_operation_stays_completed(self, session: AsyncSession) -> None:
    job = await started_job(session)
    await finish_one(job)
    await undo(job)
    assert (await job_row(job))["job_state"] == "undone"
    assert await scalar(session, "SELECT status FROM operations WHERE id = :i", i=job.id) == "succeeded"

  async def test_keeps_documents_and_dimensions_and_releases_bank_matches(self, session: AsyncSession) -> None:
    job = await started_job(session)
    company = job.s.company_id
    dimension = await scalar(
      session,
      """INSERT INTO dimensions (company_id, sie_dim_no, name, resets_annually, is_system, created_by_import_id)
         VALUES (:c, 20, 'Imported dimension', true, false, :i) RETURNING id""",
      c=company,
      i=job.id,
    )
    value = await scalar(
      session,
      "INSERT INTO dimension_values (company_id, dimension_id, code, name, created_by_import_id) VALUES (:c, :d, 'X', 'Imported value', :i) RETURNING id",
      c=company,
      d=dimension,
      i=job.id,
    )
    voucher = job.voucher(0, "A", 1)
    voucher["lines"][0]["dimensions"] = {"20": "X"}
    await job.prepare([[voucher]], await manifest_of(job))
    entry_id = (await job.commit_chunk(0))["inserted_entries"][0]["id"]
    await complete(job)
    entry = await scalar(session, "SELECT id FROM journal_entries WHERE id = CAST(CAST(:e AS text) AS uuid)", e=entry_id)
    document = await insert_document(session, job.s, entry)
    bank = await insert_transaction(session, job.s.company_id, job.s.user_id, amount=100, journal_entry_id=entry)
    await undo(job)
    assert await scalar(session, "SELECT journal_entry_id FROM document_attachments WHERE id = :d", d=document) == entry
    assert await scalar(session, "SELECT journal_entry_id FROM transactions WHERE id = :t", t=bank) is None
    assert await scalar(session, "SELECT created_by_import_id FROM dimension_values WHERE id = :v", v=value) == job.id
    tagged = (
      "SELECT count(*) FROM journal_entry_lines l JOIN journal_entries j ON j.id = l.journal_entry_id WHERE j.company_id = :c AND l.dimensions->>'20' = 'X'"
    )
    assert await scalar(session, tagged, c=company) == 2


class TestMetadata:
  async def _enabled(self, job: SieJob) -> bool:
    return await scalar(job.session, "SELECT dimensions_enabled FROM company_settings WHERE company_id = :c", c=job.s.company_id)

  async def _with_settings(self, session: AsyncSession) -> SieJob:
    job = await started_job(session)
    await session.execute(text("INSERT INTO company_settings (company_id, user_id) VALUES (:c, :u)"), {"c": job.s.company_id, "u": job.s.user_id})
    return job

  async def test_only_values_turn_dimensions_on(self, session: AsyncSession) -> None:
    job = await self._with_settings(session)
    declared = [
      {"sie_dim_no": 1, "name": "Kostnadsställe", "parent_sie_dim_no": None},
      {"sie_dim_no": 20, "name": "Avdelning", "parent_sie_dim_no": None},
    ]
    await rpc.apply_sie_import_metadata(*lease(job), 1_000_000, "dimensions", declared)
    assert [d["sie_dim_no"] for d in await rows(session, "SELECT sie_dim_no FROM dimensions WHERE company_id = :c ORDER BY 1", c=job.s.company_id)] == [
      1,
      6,
      20,
    ]
    assert not await self._enabled(job)
    await rpc.apply_sie_import_metadata(*lease(job), 1_010_000, "dimension_values", [])
    assert not await self._enabled(job)
    await rpc.apply_sie_import_metadata(*lease(job), 1_010_001, "dimension_values", [{"sie_dim_no": 20, "code": "A1", "name": "Avdelning ett"}])
    assert await self._enabled(job)

  async def test_values_the_register_already_holds_turn_dimensions_on(self, session: AsyncSession) -> None:
    job = await self._with_settings(session)
    await rpc.apply_sie_import_metadata(*lease(job), 1_000_000, "dimensions", [])
    held = """INSERT INTO dimension_values (company_id, dimension_id, code, name)
              SELECT :c, d.id, 'P1', 'Projekt ett' FROM dimensions d WHERE d.company_id = :c AND d.sie_dim_no = 6"""
    await session.execute(text(held), {"c": job.s.company_id})
    given = [{"sie_dim_no": 6, "code": "P1", "name": "Projekt ett"}]
    assert await rpc.apply_sie_import_metadata(*lease(job), 1_010_000, "dimension_values", given) == {"created": 0}
    assert await self._enabled(job)

  async def test_renamed_accounts_get_their_names_back_on_undo(self, session: AsyncSession) -> None:
    job = await prepared(session, [0])
    await job.commit_chunk(0)
    names = [{"account_number": "1930", "name": "Renamed bank"}, {"account_number": "3001", "name": "Renamed sales"}]
    first = await rpc.apply_sie_import_metadata(*lease(job), 50_000, "account_names", names)
    assert first["renamed"][0] == {"accountNumber": "1930", "from": "Synthetic account", "to": "Renamed bank"}
    assert await rpc.apply_sie_import_metadata(*lease(job), 50_000, "account_names", names) == first
    async with rejects("retry changed payload", "23505"):
      await rpc.apply_sie_import_metadata(*lease(job), 50_000, "account_names", names[:1])
    vat = [{"account_number": "3001", "treatment": "standard_25", "rate": 0.25}]
    await rpc.apply_sie_import_metadata(*lease(job), 70_000, "vat_defaults", vat)
    # A name the user has changed since stays.
    await session.execute(text("UPDATE chart_of_accounts SET account_name = 'Mine' WHERE id = :a"), {"a": job.accounts[1]})
    await undo(job, steps=5)
    accounts = await rows(
      session,
      "SELECT account_name, default_vat_treatment FROM chart_of_accounts WHERE company_id = :c ORDER BY account_number",
      c=job.s.company_id,
    )
    assert accounts == [
      {"account_name": "Synthetic account", "default_vat_treatment": None},
      {"account_name": "Mine", "default_vat_treatment": None},
    ]
    assert (await job_row(job))["job_state"] == "undone"

  async def test_a_step_belongs_to_its_phase(self, session: AsyncSession) -> None:
    job = await started_job(session)
    async with rejects("wrong phase", "55000"):
      await rpc.apply_sie_import_metadata(*lease(job), 50_000, "account_names", [])
    async with rejects("Invalid SIE metadata checkpoint", "22023"):
      await rpc.apply_sie_import_metadata(*lease(job), 50_000, "journal_entries", [])

  async def test_only_a_written_import_is_completed_and_only_a_requested_undo_reverses(self, session: AsyncSession) -> None:
    job = await prepared(session, [0], [1])
    await job.commit_chunk(0)
    async with rejects("unfinished work", "55000"):
      await complete(job)
    async with rejects("not undoing"):
      await sie.undo_sie_import_chunk(*lease(job))
    assert await batch_count(job) == 1


class TestActingUser:
  async def test_a_signed_in_user_runs_only_their_own_job(self, session: AsyncSession) -> None:
    job = await prepared(session, [0])
    async with as_user(session, uuid4(), job.s.company_id):
      async with rejects("company write access", "42501"):
        await writer.import_sie_chunk(*lease(job), "vouchers", 0)
