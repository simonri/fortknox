"""An SIE import job on real Postgres for the suites of src/lib/import/__tests__/sie-job*.test.ts: the job is admitted and
its undo requested by the rows start_sie_import_job and request_sie_import_undo write, so the worker's half is tested on
its own (their guards are those functions' suites)."""

import hashlib
import json
import re
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import engine
from api.bookkeeping.journal_rpc import commit_journal_entry
from api.common.file_storage import file_storage
from api.sie import job_rpc as rpc
from api.sie import job_worker, service
from api.tests.bookkeeping.sie_jobs import SieJob, job_manifest, seed_sie_job
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_fiscal_period, insert_lines, scalar
from api.tests.import_export.sie_files import parsed_file, voucher
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SOURCE_HASH = "a" * 64


async def row(session: AsyncSession, statement: str, **params: Any) -> dict[str, Any]:
  return dict((await session.execute(text(statement), params)).mappings().one())


async def rows(session: AsyncSession, statement: str, **params: Any) -> list[dict[str, Any]]:
  return [dict(found) for found in (await session.execute(text(statement), params)).mappings()]


async def admit(job: SieJob, manifest: dict[str, Any] | None = None, file_hash: str = SOURCE_HASH) -> None:
  """start_sie_import_job for an empty year."""
  given = {**(manifest or job_manifest()), "prior_activity": False}
  job.id = await scalar(
    job.session,
    """
    INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, fiscal_period_id, fiscal_year_start, fiscal_year_end,
      status, job_state, job_phase, manifest, file_storage_path, execution_actor_id)
    VALUES (:c, :u, 'synthetic.se', :hash, 4, :p, DATE '2026-01-01', DATE '2026-12-31', 'pending', 'queued', 'prepare',
      CAST(:manifest AS jsonb), :path, :u) RETURNING id
    """,
    c=job.s.company_id,
    u=job.s.user_id,
    p=job.s.fiscal_period_id,
    hash=file_hash,
    manifest=json.dumps(given),
    path=given["file_storage_path"],
  )
  await job.session.execute(text("UPDATE fiscal_periods SET import_hold = :i WHERE id = :p"), {"i": job.id, "p": job.s.fiscal_period_id})


async def started_job(session: AsyncSession, manifest: dict[str, Any] | None = None) -> SieJob:
  """A job of an aktiebolag with accounts 1930 and 3001, admitted and claimed by `job.worker`."""
  job = await seed_sie_job(session)
  await admit(job, manifest)
  await job.claimed()
  return job


async def request_undo(job: SieJob, actor_type: str | None = None, label: str | None = None) -> None:
  await job.session.execute(
    text("""
      UPDATE sie_imports SET job_state = 'undoing', job_phase = 'undo', job_attempt = job_attempt + 1, worker_id = NULL, lease_until = NULL,
        next_attempt_at = NULL, error_message = NULL, undo_actor_type = :t, undo_actor_label = :l WHERE id = :i
    """),
    {"i": job.id, "t": actor_type, "l": label},
  )
  await job.session.execute(text("UPDATE fiscal_periods SET import_hold = :i WHERE id = :p"), {"i": job.id, "p": job.s.fiscal_period_id})


def lease(job: SieJob) -> tuple[AsyncSession, UUID, UUID, UUID, int]:
  return job.session, job.s.company_id, job.id, job.worker, job.attempt


async def undo_step(job: SieJob) -> dict[str, Any]:
  return await engine.reverse_sie_import_chunk(
    job.session, {"company_id": job.s.company_id, "id": job.id, "worker_id": job.worker, "job_attempt": job.attempt, "job_kind": "import"}
  )


async def undo(job: SieJob, steps: int = 3) -> None:
  await request_undo(job)
  await job.claimed()
  for _ in range(steps):
    if (await undo_step(job))["done"]:
      return


async def complete(job: SieJob, result: dict[str, Any] | None = None) -> None:
  await rpc.complete_sie_import_job(*lease(job), {"success": True, "warnings": [], **(result or {})}, {})


async def finish_one(job: SieJob) -> dict[str, Any]:
  """One voucher imported, the job completed; the chunk's receipt."""
  await job.prepare([[job.voucher(0, "A", 1)]], await manifest_of(job))
  receipt = await job.commit_chunk(0)
  await complete(job, {"journalEntriesCreated": 1})
  return receipt


async def job_row(job: SieJob) -> dict[str, Any]:
  return await row(job.session, "SELECT * FROM sie_imports WHERE id = :i", i=job.id)


async def manifest_of(job: SieJob) -> dict[str, Any]:
  return (await job_row(job))["manifest"]


async def period_row(session: AsyncSession, period_id: UUID) -> dict[str, Any]:
  return await row(session, "SELECT * FROM fiscal_periods WHERE id = :p", p=period_id)


async def batch_count(job: SieJob) -> int:
  return await scalar(job.session, "SELECT count(*) FROM journal_entries WHERE import_batch_id = :i", i=job.id)


async def add_account(job: SieJob, number: str, name: str, account_type: str, account_class: int, balance: str) -> UUID:
  account_id = uuid4()
  await job.session.execute(
    text("""
      INSERT INTO chart_of_accounts (id, company_id, user_id, account_number, account_name, account_type, account_class, normal_balance)
      VALUES (:id, :c, :u, :number, :name, :type, :class, :balance)
    """),
    {
      "id": account_id,
      "c": job.s.company_id,
      "u": job.s.user_id,
      "number": number,
      "name": name,
      "type": account_type,
      "class": account_class,
      "balance": balance,
    },
  )
  return account_id


async def add_year(job: SieJob, year: int) -> UUID:
  return await insert_fiscal_period(job.session, job.s.user_id, job.s.company_id, name=str(year), period_start=date(year, 1, 1), period_end=date(year, 12, 31))


async def post_entry(job: SieJob, period_id: UUID, day: date, source_type: str, lines: list[tuple[str, int, int]]) -> UUID:
  year = Seeded(job.s.user_id, job.s.company_id, period_id)
  entry_id = await insert_draft_journal_entry(job.session, year, entry_date=day, source_type=source_type)
  await insert_lines(job.session, entry_id, [Line(account, debit_amount=debit, credit_amount=credit) for account, debit, credit in lines])
  await commit_journal_entry(job.session, job.s.company_id, entry_id)
  return entry_id


async def next_opening(job: SieJob, year: int = 2027) -> tuple[UUID, UUID]:
  """A later year with a posted IB: (year, entry)."""
  period_id = await add_year(job, year)
  await add_account(job, "2091", "Equity", "equity", 2, "credit")
  entry_id = await post_entry(job, period_id, date(year, 1, 1), "opening_balance", [("1930", 100, 0), ("2091", 0, 100)])
  await job.session.execute(
    text("UPDATE fiscal_periods SET opening_balance_entry_id = :e, opening_balances_set = true WHERE id = :p"), {"e": entry_id, "p": period_id}
  )
  return period_id, entry_id


# ── A whole run ──────────────────────────────────────────────────────


def _objects(raw: str) -> dict[str, str]:
  return dict(re.findall(r'(\d+) "([^"]*)"', raw))


def parse_small_sie(content: str) -> dict[str, Any]:
  """The records these suites' files use, as parse_sie_file gives them, until its port lands (import_export.api.11)."""
  file = parsed_file(accounts=[], openingBalances=[], vouchers=[])
  file |= {"objectOpeningBalances": [], "objectClosingBalances": []}
  file["header"] |= {"program": "Synthetic", "programVersion": "1", "companyName": "Synthetic AB", "generatedDate": None, "fiscalYears": []}
  years: list[dict[str, Any]] = file["header"]["fiscalYears"]
  for line in content.split("\n"):
    tag, _, rest = line.partition(" ")
    if tag == "#RAR":
      index, start, end = rest.split()
      days = [date.fromisoformat(day).isoformat() for day in (start, end)]
      years.append({"yearIndex": int(index), "start": days[0], "end": days[1]})
    elif tag == "#KONTO":
      number, name = rest.split(" ", 1)
      file["accounts"].append({"number": number, "name": name.strip('"')})
    elif tag == "#DIM":
      number, name = rest.split(" ", 1)
      file["dimensions"].append({"sieDimNo": int(number), "name": name.strip('"')})
    elif tag == "#IB":
      index, account, amount = rest.split()
      file["openingBalances"].append({"yearIndex": int(index), "account": account, "amount": float(amount)})
    elif tag == "#OIB":
      head, objects, amount = re.split(r"\s*[{}]\s*", rest)
      index, account = head.split()
      [(dim_no, code)] = _objects(objects).items()
      file["objectOpeningBalances"].append({"yearIndex": int(index), "account": account, "dimNo": dim_no, "code": code, "amount": float(amount)})
    elif tag == "#VER":
      series, number, day, description = rest.split(" ", 3)
      file["vouchers"].append(voucher(series, int(number), day=date.fromisoformat(day), description=description.strip('"'), lines=[]))
    elif tag == "#TRANS":
      account, objects, amount = re.split(r"\s*[{}]\s*", rest)
      tagged = _objects(objects)
      file["vouchers"][-1]["lines"].append({"account": account, "amount": float(amount), **({"dimensions": tagged} if tagged else {})})
  file["stats"] = {
    "totalAccounts": len(file["accounts"]),
    "totalVouchers": len(file["vouchers"]),
    "totalTransactionLines": sum(len(entry["lines"]) for entry in file["vouchers"]),
    "fiscalYearStart": years[0]["start"],
    "fiscalYearEnd": years[0]["end"],
  }
  return file


async def submitted_job(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, content: str, mappings: list[dict[str, Any]], **options: Any) -> SieJob:
  """A queued job for the archived file `content`, as submitSIEJob leaves it."""
  monkeypatch.setattr(service, "parse_sie_file", parse_small_sie)
  monkeypatch.setattr(service, "validate_sie_job_input", lambda *_: None)
  digest = hashlib.sha256(content.encode()).hexdigest()
  job = await seed_sie_job(session)
  path = f"{job.s.company_id}/sie-jobs/{digest}.se"
  await file_storage().put(f"sie-files/{path}", content.encode(), "text/plain")
  given = {"filename": "synthetic.se", "createFiscalPeriod": True, "importOpeningBalances": True, "importTransactions": True, **options}
  manifest = {"input": {"version": 1, "sourceHash": digest, "mappings": mappings, "options": given}, "file_storage_path": path}
  await admit(job, manifest, digest)
  await session.commit()
  return job


async def prepared_job(job: SieJob) -> dict[str, Any]:
  """The job prepared by one worker, which then yields it; its manifest."""
  claimed = await job.claim()
  assert claimed is not None
  assert await service.prepare_sie_job(job.session, claimed, float("inf")) is True
  await rpc.yield_sie_import_job(job.session, job.s.company_id, job.id, job.worker, claimed["job_attempt"])
  return await manifest_of(job)


async def run(job: SieJob, budget_ms: float = 60_000) -> dict[str, Any]:
  """runSIEWorker for this job; the job after it."""
  await job_worker.run_sie_worker(job.session, import_id=str(job.id), budget_ms=budget_ms)
  return await job_row(job)


async def store_checkpoint(job: SieJob, number: int, value: Any) -> None:
  """One prepare step's receipt, as the preparation stores it."""
  await rpc.save_sie_import_chunk(*lease(job), "prepare", number, [value])
