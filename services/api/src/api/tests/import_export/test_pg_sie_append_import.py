"""Port of tests/pg/sie-append-import.pg.test.ts (11 cases; migration 20261030131447, issue #108): topping up an imported
fiscal year with only the file's new vouchers, as a batch of its own, driven through the job RPCs themselves.

The database's service role is a call without a signed-in user, a signed-in stranger is company_scope. test_sie_append.py
covers the planner over whole files.
"""

from collections.abc import Sequence
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.journal_rpc import RpcError
from api.companies.scoping import company_scope
from api.sie import job_rpc, service
from api.sie.append import sie_append_plan
from api.sie.job_admission import start_sie_append_job
from api.tests.bookkeeping.sie_jobs import FISCAL_YEAR, SieJob, seed_sie_job
from api.tests.fixtures.pg import insert_user, scalar
from api.tests.import_export.sie_job_kit import lease, request_undo, rows, undo_step
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

APPENDED, OTHER_FILE, CORRECTED = "b" * 64, "c" * 64, "e" * 64
A3 = {"number": 3, "date": "2026-03-07", "amount": 400}


def manifest(kind: str = "append", *, program: str | None = "Fortnox", **options: Any) -> dict[str, Any]:
  appending = kind == "append"
  given = {"onExistingPeriod": "append", **options} if appending else {}
  return {
    "input": {"filename": f"{kind}.se", "options": given, "mappings": [], "fiscalYear": FISCAL_YEAR},
    "file_storage_path": f"{kind}.se",
    **({"source_program": program} if appending else {}),
  }


def voucher(job: SieJob, ordinal: int, source_series: str | None, *, number: int | None = None, amount: int = 100, **changed: Any) -> dict[str, Any]:
  """A sale of `amount` on 2026-03-04 as the preparation writes it, from source voucher `source_series` + `number`."""
  bank, sales = job.voucher(ordinal, "A", 1)["lines"]
  return {
    "sourceId": f"{source_series or ''}{number or ''}",
    "sourceOrdinal": ordinal,
    "sieImportId": str(job.id),
    "series": source_series or "B",
    "date": "2026-03-04",
    "description": "Synthetic voucher",
    "sourceSeries": source_series,
    "sourceNumber": number,
    "sourceType": "import",
    "lines": [{**bank, "debit_amount": amount, "sort_order": 0}, {**sales, "credit_amount": amount, "sort_order": 1}],
    **changed,
  }


async def run(job: SieJob, vouchers: list[dict[str, Any]], sealed: dict[str, Any]) -> list[dict[str, Any]]:
  """Prepare, write and complete a started job with one chunk; the entries it wrote."""
  await job.claimed()
  await job.prepare([vouchers], sealed)
  written = await job.commit_chunk(0)
  await job_rpc.complete_sie_import_job(*lease(job), {"success": True, "warnings": []}, {"sourceSystem": "Fortnox"})
  return written["inserted_entries"]


@pytest_asyncio.fixture
async def base(session: AsyncSession) -> SieJob:
  """The year's import (Fortnox): A1, A2, and source K1 booked in series A."""
  job = await seed_sie_job(session)
  await job.start("a" * 64, manifest("import"))
  vouchers = [
    voucher(job, 0, "A", number=1),
    voucher(job, 1, "A", number=2, date="2026-03-05", amount=200),
    voucher(job, 2, "K", number=1, date="2026-03-06", amount=300, series="A"),
  ]
  await run(job, vouchers, manifest("import"))
  return job


async def verdicts(base: SieJob, program: str, vouchers: Sequence[dict[str, Any]]) -> list[tuple[int, str, str | None]]:
  plan = await sie_append_plan(base.session, base.s.company_id, base.s.fiscal_period_id, program, list(vouchers))
  return [(row["sourceOrdinal"], row["verdict"], row["voucher"]) for row in plan]


async def start_append(base: SieJob, file_hash: str = APPENDED, *, base_id: UUID | None = None, **options: Any) -> dict[str, Any]:
  s = base.s
  return await start_sie_append_job(
    base.session, s.company_id, s.user_id, s.fiscal_period_id, "append.se", file_hash, manifest(**options), base_id or base.id
  )


async def append_job(base: SieJob) -> SieJob:
  """An admitted append, for a worker of its own."""
  return SieJob(base.session, base.s, base.accounts, worker=uuid4(), id=(await start_append(base))["id"])


async def appended_a3(base: SieJob) -> SieJob:
  job = await append_job(base)
  await run(job, [voucher(job, 3, "A", **A3)], manifest())
  return job


class TestSieAppendPlan:
  async def test_skips_identical_vouchers_refuses_a_changed_one_adds_a_new_one_and_flags_possible_duplicates(self, base: SieJob) -> None:
    given = [
      voucher(base, 0, "A", number=1),
      voucher(base, 1, "A", number=2, date="2026-03-05", amount=250),
      # Booked in A by the base, planned in its own series K: still the same voucher.
      voucher(base, 2, "K", number=1, date="2026-03-06", amount=300),
      voucher(base, 3, "A", **A3),
      # A 4I voucher without a number, same date and lines as A1.
      voucher(base, 4, None, sourceId="B#5"),
    ]
    assert await verdicts(base, "Fortnox", given) == [
      (0, "present", "A1"),
      (1, "conflict", "A2"),
      (2, "present", "A3"),
      (3, "new", None),
      (4, "possible_duplicate", "A1"),
    ]

  async def test_matches_a_source_number_only_within_the_same_program(self, base: SieJob) -> None:
    assert await verdicts(base, "Pleo", [voucher(base, 0, "A", number=2, date="2026-03-20", amount=999)]) == [(0, "new", None)]

  async def test_refuses_a_caller_that_is_not_a_member_of_the_company(self, base: SieJob) -> None:
    stranger = await insert_user(base.session)
    async with company_scope(base.session, stranger, base.s.company_id):
      with pytest.raises(RpcError, match="not a member"):
        await verdicts(base, "Fortnox", [])


class TestStartSieAppendJob:
  async def test_continues_each_series_after_the_base_import_and_records_its_base(self, base: SieJob) -> None:
    started = await start_append(base)
    assert (started["base_import_id"], started["job_state"], started["supersedes_import_id"]) == (base.id, "queued", None)
    assert (started["manifest"]["source_program"], started["manifest"]["prior_activity"]) == ("Fortnox", True)
    job = SieJob(base.session, base.s, base.accounts, worker=uuid4(), id=started["id"])
    written = await run(job, [voucher(job, 3, "A", **A3), voucher(job, 4, "C", number=1, date="2026-03-08", amount=50)], manifest())
    assert [(entry["sourceId"], entry["series"], entry["voucherNumber"]) for entry in written] == [("A3", "A", 4), ("C1", "C", 1)]

  async def test_returns_the_same_job_for_an_identical_retry_and_refuses_other_input_for_the_same_file(self, base: SieJob) -> None:
    first = await start_append(base)
    assert (await start_append(base))["id"] == first["id"]
    with pytest.raises(RpcError, match="different mapping or options"):
      await start_append(base, includePossibleDuplicates=True)
    assert await scalar(base.session, "SELECT count(*) FROM sie_imports WHERE base_import_id = :b", b=base.id) == 1

  async def test_refuses_a_second_file_while_an_append_is_running(self, base: SieJob) -> None:
    await start_append(base)
    with pytest.raises(RpcError, match="unfinished"):
      await start_append(base, OTHER_FILE)

  async def test_refuses_a_locked_or_closed_year(self, base: SieJob) -> None:
    await base.session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p"), {"p": base.s.fiscal_period_id})
    with pytest.raises(RpcError, match="locked or closed"):
      await start_append(base)

  async def test_refuses_an_append_whose_base_is_itself_an_append_or_is_not_the_years(self, base: SieJob) -> None:
    for base_id in (uuid4(), (await appended_a3(base)).id):
      with pytest.raises(RpcError, match="completed base import"):
        await start_append(base, OTHER_FILE, base_id=base_id)

  async def test_the_writer_refuses_a_same_program_collision_with_a_booked_source_number(self, base: SieJob) -> None:
    job = await append_job(base)
    await job.claimed()
    await job.prepare([[voucher(job, 0, "A", number=1)]], manifest())
    with pytest.raises(RpcError, match="conflicting voucher A1"):
      await job.commit_chunk(0)


class TestUndo:
  async def test_refuses_to_undo_or_replace_the_base_while_an_append_is_live(self, base: SieJob) -> None:
    await appended_a3(base)
    with pytest.raises(RpcError, match="an append batch is live"):
      await request_undo(base)
    s = base.s
    with pytest.raises(RpcError, match="an append batch is live"):
      await service.replace_sie_import_job(
        base.session, s.company_id, s.user_id, s.fiscal_period_id, "corrected.se", CORRECTED, manifest("import"), base.id
      )

  async def test_reverses_only_the_append_batch_then_lets_the_base_be_undone(self, base: SieJob) -> None:
    job = await appended_a3(base)
    await request_undo(job)
    await job.claimed()
    for _ in range(5):
      if done := (await undo_step(job))["done"]:
        break
    assert done
    left = await rows(
      base.session,
      """SELECT import_batch_id = :b AS base, status, count(*) AS n FROM journal_entries
          WHERE import_batch_id IN (:b, :a) GROUP BY 1, 2 ORDER BY 1, 2""",
      b=base.id,
      a=job.id,
    )
    assert left == [{"base": False, "status": "reversed", "n": 1}, {"base": True, "status": "posted", "n": 3}]
    await request_undo(base)
    assert await scalar(base.session, "SELECT job_state FROM sie_imports WHERE id = :i", i=base.id) == "undoing"
