"""Port of tests/pg/sie-import-number-gap.pg.test.ts (crm#1599): a source voucher the import skips (cancelled in the source
system) keeps its number. The next booked voucher of its series carries numberGap; the writer holds that many numbers before
it, records the held range in voucher_gap_explanations, and leaves numberGap out of source_content_hash."""

import json
from typing import Any

import pytest
from api.bookkeeping.journal_rpc import RpcError, detect_voucher_gaps
from api.sie.append import sie_append_plan
from api.tests.bookkeeping.sie_jobs import SieJob
from api.tests.fixtures.pg import scalar
from api.tests.import_export.sie_job_kit import manifest_of, rows, started_job
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CANCELLED_A10 = (
  "SIE-import: källsystemets verifikation A10 (makulerat i källsystemet) bokfördes inte. Numret hålls tomt så att serien följer källsystemets numrering."
)
HELD = {"count": 1, "explanation": CANCELLED_A10}


def voucher(job: SieJob, ordinal: int, number: int, gap: dict[str, Any] | None = None) -> dict[str, Any]:
  """Source voucher A<number> at file position `ordinal`, optionally holding numbers before it."""
  return {**job.voucher(ordinal, "A", number), "description": f"Synthetic A{number}", **({"numberGap": gap} if gap else {})}


async def import_chunks(job: SieJob, *chunks: list[dict[str, Any]]) -> None:
  await job.prepare(chunks, await manifest_of(job))
  for number in range(len(chunks)):
    await job.commit_chunk(number)


async def booked(job: SieJob) -> list[tuple[int, int]]:
  """(number in the source, number here)"""
  found = await rows(
    job.session,
    """SELECT source_voucher_number AS source, voucher_number AS target
         FROM journal_entries WHERE company_id = :c AND voucher_series = 'A' ORDER BY voucher_number""",
    c=job.s.company_id,
  )
  return [(entry["source"], entry["target"]) for entry in found]


async def explanations(job: SieJob) -> list[dict[str, Any]]:
  return await rows(
    job.session,
    """SELECT voucher_series, gap_start, gap_end, explanation, user_id = :u AS by_actor
         FROM voucher_gap_explanations WHERE company_id = :c ORDER BY gap_start""",
    c=job.s.company_id,
    u=job.s.user_id,
  )


async def test_books_a11_as_a11_when_a10_was_cancelled_and_documents_a10_as_an_explained_gap(session: AsyncSession) -> None:
  job = await started_job(session)
  await import_chunks(job, [voucher(job, 8, 9), voucher(job, 10, 11, HELD), voucher(job, 11, 12)])
  assert await booked(job) == [(9, 1), (11, 3), (12, 4)]
  assert await explanations(job) == [{"voucher_series": "A", "gap_start": 2, "gap_end": 2, "explanation": CANCELLED_A10, "by_actor": True}]
  assert await detect_voucher_gaps(session, job.s.company_id, job.s.fiscal_period_id, "A") == [{"gap_start": 2, "gap_end": 2}]


async def test_holds_a_run_of_numbers_on_the_first_entry_of_a_later_chunk(session: AsyncSession) -> None:
  job = await started_job(session)
  gap = {"count": 3, "explanation": "SIE-import: A3, A4, A5 bokfördes inte."}
  await import_chunks(job, [voucher(job, 0, 1), voucher(job, 1, 2)], [voucher(job, 5, 6, gap), voucher(job, 6, 7)])
  assert [target for _, target in await booked(job)] == [1, 2, 6, 7]
  assert [(gap["gap_start"], gap["gap_end"]) for gap in await explanations(job)] == [(3, 5)]
  last = "SELECT last_number FROM voucher_sequences WHERE company_id = :c AND fiscal_period_id = :p AND voucher_series = 'A'"
  assert await scalar(session, last, c=job.s.company_id, p=job.s.fiscal_period_id) == 7


async def test_leaves_the_number_gap_out_of_the_content_hash(session: AsyncSession) -> None:
  job = await started_job(session)
  await import_chunks(job, [voucher(job, 10, 11, HELD)])
  same = await rows(
    session,
    """SELECT source_content_hash = encode(extensions.digest((CAST(:content AS jsonb) - 'sieImportId' - 'sourceOrdinal')::text, 'sha256'), 'hex') AS same
         FROM journal_entries WHERE company_id = :c""",
    c=job.s.company_id,
    content=json.dumps(voucher(job, 10, 11)),
  )
  assert same == [{"same": True}]


async def test_an_append_plan_reads_a_booked_voucher_as_present_whether_its_hash_left_the_gap_out_or_kept_it(session: AsyncSession) -> None:
  job = await started_job(session)
  # A11 through this writer: the gap left out of the stored hash.
  await import_chunks(job, [voucher(job, 10, 11, HELD)])
  # A12 as the writer before it stored it: every key hashed, the gap included.
  previous = voucher(job, 11, 12, HELD)
  entry_id = await scalar(
    session,
    """INSERT INTO journal_entries (user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type,
                                    source_voucher_series, source_voucher_number, status, import_batch_id, source_ordinal, source_content_hash)
       VALUES (:u, :c, :p, 10, 'A', '2026-02-01', 'Synthetic A12', 'import', 'A', 12, 'draft', :batch, 11,
               encode(extensions.digest((CAST(:content AS jsonb) - 'sieImportId' - 'sourceOrdinal')::text, 'sha256'), 'hex')) RETURNING id""",
    u=job.s.user_id,
    c=job.s.company_id,
    p=job.s.fiscal_period_id,
    batch=job.id,
    content=json.dumps(previous),
  )
  for order, line in enumerate(previous["lines"]):
    await session.execute(
      text("""INSERT INTO journal_entry_lines (journal_entry_id, account_number, account_id, debit_amount, credit_amount, currency, sort_order, dimensions)
              VALUES (:e, :account_number, CAST(CAST(:account_id AS text) AS uuid), :debit_amount, :credit_amount, 'SEK', :order, '{}'::jsonb)"""),
      {"e": entry_id, "order": order, **{key: value for key, value in line.items() if key != "dimensions"}},
    )
  await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :e"), {"e": entry_id})

  plan = await sie_append_plan(session, job.s.company_id, job.s.fiscal_period_id, None, [voucher(job, 10, 11, HELD), previous])
  assert [entry["verdict"] for entry in plan] == ["present", "present"]


async def test_refuses_a_malformed_gap_before_any_number_is_reserved(session: AsyncSession) -> None:
  job = await started_job(session)
  with pytest.raises(RpcError, match="invalid numberGap"):
    async with session.begin_nested():
      await import_chunks(job, [voucher(job, 0, 2, {"count": 0, "explanation": "x"})])
  assert await booked(job) == []
  assert await scalar(session, "SELECT count(*) FROM voucher_sequences WHERE company_id = :c", c=job.s.company_id) == 0
