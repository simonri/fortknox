"""A replacement SIE import and the post-import bank sweep receipt (issue #2835): port of the second half of
tests/pg/relink-bank-rows-after-sie-import.pg.test.ts. Its first half, relink_stranded_transactions, is
tests/banking/test_pg_relink_stranded_transactions.py. Dropped: the EXECUTE grants of the two receipt functions and the
service_role refusal of a direct write (PLAN 4.1 step 4: Fortknox has one app role, api.sie.job_rpc is the only writer)."""

from datetime import date
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.journal_rpc import RpcError
from api.reconciliation.bank_reconciliation import fetch_unlinked_gl_lines, try_reconcile_transaction
from api.sie import job_rpc as rpc
from api.sie import service as sie
from api.tests.bookkeeping.sie_jobs import SieJob, job_manifest
from api.tests.fixtures.pg import insert_transaction, refused, scalar
from api.tests.import_export.sie_job_kit import SOURCE_HASH, complete, finish_one, job_row, manifest_of, row, rows, started_job, undo_step
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SUMMARY = {
  "auto_linked": 2,
  "suggested": 1,
  "unmatched": 0,
  "errors": 0,
  "date_from": "2026-01-01",
  "date_to": "2026-12-31",
  "ran_at": "2026-09-21T00:00:00.000Z",
}


async def post_voucher(job: SieJob) -> UUID:
  """The claimed job's one voucher, 100 kr into 1930 on 2026-02-01, posted; its verifikat."""
  await job.prepare([[job.voucher(0, "A", 1)]], await manifest_of(job))
  await job.commit_chunk(0)
  return cast(UUID, await scalar(job.session, "SELECT id FROM journal_entries WHERE import_batch_id = :i AND source_type = 'import'", i=job.id))


async def claim_sweep(job: SieJob, import_id: UUID | None = None) -> bool:
  return await rpc.claim_sie_import_bank_sweep(job.session, job.s.company_id, import_id or job.id)


async def record_sweep(job: SieJob, summary: Any) -> bool:
  return await rpc.record_sie_import_bank_sweep(job.session, job.s.company_id, job.id, summary)


async def bank_sweep(job: SieJob) -> dict[str, Any]:
  return cast(dict[str, Any], (await job_row(job))["bank_sweep"])


async def stale_claim(job: SieJob, attempt: int) -> None:
  """A claim whose worker died eleven minutes ago."""
  await job.session.execute(
    text("""UPDATE sie_imports SET bank_sweep = jsonb_build_object('state', 'running', 'attempt', CAST(:a AS integer),
              'started_at', clock_timestamp() - interval '11 minutes') WHERE id = :i"""),
    {"i": job.id, "a": attempt},
  )


async def test_offers_the_reimported_verifikat_to_the_matcher_again_and_refuses_the_link_until_completion(session: AsyncSession) -> None:
  first = await started_job(session)
  company, user = first.s.company_id, first.s.user_id
  old_entry = await post_voucher(first)
  await complete(first, {"journalEntriesCreated": 1})

  # A bank row matched to the first import's verifikat.
  tx = await insert_transaction(session, company, user, amount=100, transaction_date=date(2026, 2, 1), journal_entry_id=old_entry)
  await session.execute(
    text("UPDATE transactions SET category = 'income_other', is_business = true, reconciliation_method = 'auto_exact' WHERE id = :t"), {"t": tx}
  )

  # Replace: the old batch is stornoed and its bank row released.
  following = await sie.replace_sie_import_job(session, company, user, first.s.fiscal_period_id, "synthetic.se", SOURCE_HASH, job_manifest(), first.id)
  await first.claimed()
  for _ in range(2):
    await undo_step(first)
  released = await row(session, "SELECT journal_entry_id, is_business, category, reconciliation_method, is_ignored FROM transactions WHERE id = :t", t=tx)
  assert released == {"journal_entry_id": None, "is_business": None, "category": None, "reconciliation_method": None, "is_ignored": False}

  # The replacement posts the same bank event on a new verifikat.
  second = SieJob(session, first.s, first.accounts, worker=first.worker, id=following["id"])
  await second.claimed()
  new_entry = await post_voucher(second)
  assert new_entry != old_entry

  # While the batch holds the period a bank link to it is refused, so the matcher cannot be a phase of the job, and no
  # sweep can be claimed yet.
  async with refused(session, "SIE_IMPORT_HOLD"):
    await session.execute(text("UPDATE transactions SET journal_entry_id = :e WHERE id = :t"), {"e": new_entry, "t": tx})
  assert await claim_sweep(second) is False

  await complete(second, {"journalEntriesCreated": 1})

  # Exactly the matcher's inputs: the unlinked lines and the open row.
  lines = await fetch_unlinked_gl_lines(session, company, "1930", "2026-01-01", "2026-12-31")
  assert [str(line["journal_entry_id"]) for line in lines] == [str(new_entry)]
  open_rows = await rows(
    session,
    """SELECT id, amount, date::text AS date, currency, reference FROM transactions
        WHERE company_id = :c AND journal_entry_id IS NULL AND is_ignored = false""",
    c=company,
  )
  assert [found["id"] for found in open_rows] == [tx]
  match = try_reconcile_transaction(open_rows[0], lines)
  assert match is not None
  assert (match.method, match.confidence) == ("auto_exact", 0.95)
  assert str(match.gl_line["journal_entry_id"]) == str(new_entry)

  # What the sweep then writes is accepted now that the hold is gone.
  await session.execute(
    text("""UPDATE transactions SET journal_entry_id = :e, reconciliation_method = 'auto_exact', is_business = true
             WHERE id = :t AND journal_entry_id IS NULL"""),
    {"e": new_entry, "t": tx},
  )
  assert await scalar(session, "SELECT public.is_transaction_booked(:t)", t=tx) is True


async def test_the_sweep_is_single_flight_recorded_once_and_taken_over_a_bounded_number_of_times(session: AsyncSession) -> None:
  job = await started_job(session)
  await post_voucher(job)
  assert await claim_sweep(job) is False
  await complete(job, {"journalEntriesCreated": 1})

  assert await claim_sweep(job, uuid4()) is False
  assert await claim_sweep(job) is True
  claimed = await bank_sweep(job)
  assert (claimed["state"], claimed["attempt"]) == ("running", 1)
  assert await claim_sweep(job) is False

  assert await record_sweep(job, SUMMARY) is True
  assert await bank_sweep(job) == {**SUMMARY, "state": "done", "attempt": 1}
  assert await record_sweep(job, SUMMARY) is False
  assert await claim_sweep(job) is False

  # The import itself is exactly as complete_sie_import_job left it.
  stored = await job_row(job)
  assert (stored["job_state"], stored["status"], stored["error_message"]) == ("completed", "completed", None)

  await stale_claim(job, 1)
  assert await claim_sweep(job) is True
  taken_over = await bank_sweep(job)
  assert (taken_over["state"], taken_over["attempt"]) == ("running", 2)
  await stale_claim(job, 5)
  assert await claim_sweep(job) is False


async def test_the_receipt_is_a_json_object(session: AsyncSession) -> None:
  job = await started_job(session)
  await finish_one(job)
  assert await claim_sweep(job) is True
  with pytest.raises(RpcError, match="must be a JSON object") as raised:
    await record_sweep(job, [])
  assert raised.value.code == "22023"
  assert (await bank_sweep(job))["state"] == "running"
