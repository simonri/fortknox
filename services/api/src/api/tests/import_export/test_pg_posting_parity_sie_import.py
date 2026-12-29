"""Port of tests/pg/posting-parity-sie-import.pg.test.ts (4 cases): the posting port, step 2h. Import output does not change
when the SIE import job records its business event.

A small SIE 4 file with an IB and three verifikat in two series goes through the real doors on a freshly seeded company
(submit_sie_job, run_sie_worker), then its undo (request_sie_job_action). Every verifikat is dumped normalised with the job
as the worker leaves it, and compared with the committed fixture (tests/fixtures/posting-parity-sie-import.fixture.json),
taken before the job recorded any event. With POSTING_EVENTS=shadow the dump is the same and the job has one event, linked
to no verifikat: the projection names the job per entry. A refused event still completes the import under shadow; under
strict it holds the completion, and the retry draws no number.

The TS's PostgREST shim and in-memory Storage have no counterpart. The doors and the worker run on a session whose commits
and rollbacks end savepoints of the test's transaction. Amounts are dumped through trim_scale.
"""

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.business_event_projection import project_business_event
from api.bookkeeping.journal_rpc import detect_voucher_gaps
from api.common.dates import today_iso_stockholm
from api.settings import settings
from api.sie.import_jobs import request_sie_job_action
from api.sie.job_submission import submit_sie_job
from api.sie.job_worker import run_sie_worker
from api.tests.fixtures.pg import Seeded, scalar, seed_company
from api.tests.import_export.sie_files import mapping
from api.tests.import_export.sie_job_kit import row, rows
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-sie-import.fixture.json"

# A year of bookkeeping from another system: an IB and three verifikat in two series.
SIE_FILE = """\
#FLAGGA 0
#PROGRAM "Paritetsprogrammet" 1.0
#GEN 20261001
#SIETYP 4
#FNAMN "Paritet AB"
#RAR 0 20260101 20261231
#KONTO 1510 "Kundfordringar"
#KONTO 1930 "Företagskonto"
#KONTO 2081 "Aktiekapital"
#KONTO 2091 "Balanserad vinst eller förlust"
#KONTO 2611 "Utgående moms 25 %"
#KONTO 3001 "Försäljning tjänster 25 %"
#KONTO 6570 "Bankkostnader"
#IB 0 1930 75000.00
#IB 0 2081 -25000.00
#IB 0 2091 -50000.00
#VER A 1 20260115 "Kundfaktura 1001"
{
#TRANS 1510 {} 12500.00
#TRANS 2611 {} -2500.00
#TRANS 3001 {} -10000.00
}
#VER A 2 20260210 "Inbetalning faktura 1001"
{
#TRANS 1930 {} 12500.00
#TRANS 1510 {} -12500.00
}
#VER B 1 20260301 "Bankavgift mars"
{
#TRANS 6570 {} 150.00
#TRANS 1930 {} -150.00
}
"""
ACCOUNTS = {
  "1510": "Kundfordringar",
  "1930": "Företagskonto",
  "2081": "Aktiekapital",
  "2091": "Balanserad vinst eller förlust",
  "2611": "Utgående moms 25 %",
  "3001": "Försäljning tjänster 25 %",
  "6570": "Bankkostnader",
}
MAPPINGS = [{**mapping(account, account), "sourceName": name, "targetName": name} for account, name in ACCOUNTS.items()]
OPTIONS = {
  "filename": "paritet-2026.se",
  "createFiscalPeriod": True,
  "importOpeningBalances": True,
  "importTransactions": True,
  "updateAccountNames": True,
  "markImportedNoDocRequired": True,
  "onExistingPeriod": "block",
}

# Every verifikat of the company, normalised: no ids, no timestamps; lines in their written order.
DUMP_SQL = """
  SELECT je.voucher_series, je.voucher_number, je.entry_date::text AS entry_date, je.description,
         je.source_type, je.status, je.commit_method, je.committed_actor_type, je.committed_actor_label,
         r.voucher_series || r.voucher_number AS reverses_voucher,
         coalesce((
           SELECT jsonb_agg(jsonb_build_object(
                    'account_number', l.account_number,
                    'debit_amount', trim_scale(l.debit_amount)::text,
                    'credit_amount', trim_scale(l.credit_amount)::text,
                    'currency', l.currency,
                    'line_description', l.line_description,
                    'dimensions', l.dimensions,
                    'sort_order', l.sort_order)
                  ORDER BY l.sort_order, l.account_number, l.debit_amount, l.credit_amount)
             FROM journal_entry_lines l
            WHERE l.journal_entry_id = je.id
         ), '[]'::jsonb) AS lines
    FROM journal_entries je
    LEFT JOIN journal_entries r ON r.id = je.reverses_id
   WHERE je.company_id = :c
   ORDER BY je.voucher_series, je.voucher_number, je.entry_date, je.source_type
"""


def fixture() -> dict[str, Any]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


@dataclass
class Import:
  """A company and the import submitted for it."""

  session: AsyncSession
  s: Seeded
  id: str = ""

  async def work(self) -> None:
    await run_sie_worker(self.session, import_id=self.id, budget_ms=120_000)

  async def run(self) -> None:
    """Queue the import as the doors do, then let the worker run it to its end."""
    actor = CommitActor(type="user")
    job = await run_with_actor(actor, lambda: submit_sie_job(self.session, self.s.company_id, self.s.user_id, SIE_FILE, MAPPINGS, OPTIONS))
    await self.session.commit()
    self.id = str(job["id"])
    await self.work()

  async def undo(self) -> None:
    actor = CommitActor(type="user")
    await run_with_actor(actor, lambda: request_sie_job_action(self.session, self.s.company_id, self.s.user_id, self.id, "undo"))
    await self.session.commit()
    await self.work()

  async def retry(self) -> None:
    """A failed job is retried after a backoff; the test does not wait for it."""
    due = "UPDATE sie_imports SET next_attempt_at = clock_timestamp() - interval '1 second' WHERE id = :i AND isfinite(next_attempt_at)"
    await self.session.execute(text(due), {"i": self.id})
    await self.session.commit()
    await self.work()

  async def job(self) -> dict[str, Any]:
    return await row(
      self.session,
      "SELECT job_state, job_phase, error_message, transactions_count, chunks_total, chunks_done, job_result FROM sie_imports WHERE id = :i",
      i=self.id,
    )

  async def dump(self) -> dict[str, Any]:
    """The job as the worker leaves it, without ids and timestamps, and every verifikat."""
    job = await self.job()
    result = job.pop("job_result") or {}
    kept = ("success", "journalEntriesCreated", "accountsCreated", "accountsRenamed", "warnings")
    job["result"] = {**{key: result.get(key) for key in kept}, "opening_balance_entry": isinstance(result.get("openingBalanceEntryId"), str)}
    return {"job": job, "entries": await rows(self.session, DUMP_SQL, c=self.s.company_id)}

  async def events(self) -> list[dict[str, Any]]:
    return await rows(
      self.session,
      """SELECT e.kind, e.category, e.occurred_on::text AS occurred_on, e.subject_type, e.subject_id::text AS subject_id, e.party_type, e.currency,
                e.amount, e.amount_sek, e.tax_amounts, e.evidence, e.receipt_id, e.pending_operation_id, e.actor_type, e.actor_label,
                e.mapping_version, e.jurisdiction, e.idempotency_key
           FROM business_events e WHERE e.company_id = :c ORDER BY e.created_at""",
      c=self.s.company_id,
    )

  async def links(self) -> int:
    return await scalar(self.session, "SELECT count(*) FROM business_event_entries WHERE company_id = :c", c=self.s.company_id)

  async def numbers_drawn(self) -> int:
    """How many voucher numbers the company has drawn, over every series."""
    return await scalar(self.session, "SELECT coalesce(sum(last_number), 0)::int FROM voucher_sequences WHERE company_id = :c", c=self.s.company_id)

  async def gaps(self) -> list[Any]:
    return [gap for series in "ABM" for gap in await detect_voucher_gaps(self.session, self.s.company_id, self.s.fiscal_period_id, series)]

  async def expect_one_event(self) -> None:
    assert [(event["kind"], event["subject_id"]) for event in await self.events()] == [("ledger.history_import", self.id)]
    assert await self.links() == 0


async def seeded(session: AsyncSession) -> Import:
  company = await seed_company(session)
  await session.commit()
  return Import(session, company)


async def run_flow(session: AsyncSession) -> tuple[Import, dict[str, Any]]:
  flow = await seeded(session)
  await flow.run()
  imported = await flow.dump()
  await flow.undo()
  return flow, {"imported": imported, "undone": await flow.dump()}


@asynccontextmanager
async def refusing(session: AsyncSession, name: str, on: str, table: str, body: str) -> AsyncIterator[None]:
  """A trigger on `table` for the block."""
  await session.execute(text(f"CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN {body} RETURN NEW; END; $$"))
  await session.execute(text(f"CREATE TRIGGER {name} BEFORE {on} ON {table} FOR EACH ROW EXECUTE FUNCTION {name}()"))
  await session.commit()
  yield
  await session.execute(text(f"DROP TRIGGER {name} ON {table}"))
  await session.execute(text(f"DROP FUNCTION {name}()"))
  await session.commit()


def refused_events(session: AsyncSession) -> Any:
  return refusing(session, "pg_test_sie_fail_business_events", "INSERT", "business_events", "RAISE EXCEPTION 'pg-test: % refused', TG_TABLE_NAME;")


def interrupted_completion(session: AsyncSession) -> Any:
  body = """IF NEW.job_state = 'completed' AND OLD.job_state IS DISTINCT FROM 'completed' THEN RAISE EXCEPTION 'pg-test: completion refused'; END IF;"""
  return refusing(session, "pg_test_sie_fail_completion", "UPDATE", "sie_imports", body)


@pytest.fixture
def posting_events(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
  """vi.stubEnv('POSTING_EVENTS', mode), with SIE imports admitted."""
  monkeypatch.setattr(settings, "SIE_IMPORT_JOBS", "true")
  return lambda mode: monkeypatch.setattr(settings, "POSTING_EVENTS", mode)


class TestPostingParitySieImport:
  async def test_imports_and_undoes_the_file_exactly_as_before_with_posting_events_off(
    self, worker_session: AsyncSession, posting_events: Callable[[str], None]
  ) -> None:
    posting_events("off")
    flow, recorded = await run_flow(worker_session)
    assert recorded == fixture()
    # And off writes no business event.
    assert await flow.events() == []
    assert await flow.links() == 0

  async def test_imports_the_same_verifikat_with_shadow_and_records_one_event_for_the_job_linked_to_none_of_them(
    self, worker_session: AsyncSession, posting_events: Callable[[str], None]
  ) -> None:
    posting_events("shadow")
    flow = await seeded(worker_session)
    await flow.run()
    assert await flow.dump() == fixture()["imported"]

    event = {
      "kind": "ledger.history_import",
      "category": None,
      "occurred_on": today_iso_stockholm(),
      "subject_type": "sie_import",
      "subject_id": flow.id,
      "party_type": None,
      "currency": None,
      "amount": None,
      "amount_sek": None,
      "tax_amounts": [],
      "evidence": {
        "link_basis": "import_carried_over",
        "file_hash": await scalar(worker_session, "SELECT file_hash FROM sie_imports WHERE id = :i", i=flow.id),
        "voucher_count": 4,
      },
      "receipt_id": None,
      "pending_operation_id": None,
      "actor_type": "user",
      "actor_label": "SIE import",
      "mapping_version": None,
      "jurisdiction": "SE",
      "idempotency_key": f"ledger.history_import:sie_import:{flow.id}",
    }
    assert await flow.events() == [event]
    # Not one link per imported verifikat: the projection answers per entry.
    assert await flow.links() == 0
    entries = await rows(
      worker_session, "SELECT id, source_type, source_id, entry_date, import_batch_id FROM journal_entries WHERE company_id = :c", c=flow.s.company_id
    )
    assert len(entries) == 4
    for entry in entries:
      projected = project_business_event(entry)
      opening = entry["source_type"] == "opening_balance"
      assert projected["kind"] == ("ledger.opening_balance" if opening else "ledger.history_import")
      assert projected["role"] == "produced"
      assert projected["subject"] is not None
      assert (projected["subject"]["type"], str(projected["subject"]["id"])) == ("sie_import", flow.id)

    # The undo records nothing new: still one event, still no link.
    await flow.undo()
    assert await flow.dump() == fixture()["undone"]
    assert await flow.events() == [event]
    assert await flow.links() == 0
    assert await flow.gaps() == []

  async def test_shadow_completes_the_import_through_a_refused_event_write(self, worker_session: AsyncSession, posting_events: Callable[[str], None]) -> None:
    posting_events("shadow")
    flow = await seeded(worker_session)
    async with refused_events(worker_session):
      await flow.run()
    assert await flow.dump() == fixture()["imported"]
    assert await flow.events() == []
    assert await flow.gaps() == []

  async def test_strict_holds_the_completion_draws_no_number_and_completes_once_the_event_is_written(
    self, worker_session: AsyncSession, posting_events: Callable[[str], None]
  ) -> None:
    # Every verifikat is posted before the event is written; a refused write leaves the job reconciling, with the error.
    posting_events("strict")
    flow = await seeded(worker_session)
    async with refused_events(worker_session):
      await flow.run()
    held = await flow.job()
    assert (held["job_state"], held["job_phase"]) == ("reconciling", "finalize")
    assert "refused" in held["error_message"]
    posted = "SELECT count(*) FROM journal_entries WHERE company_id = :c AND status = 'posted'"
    assert await scalar(worker_session, posted, c=flow.s.company_id) == 4
    assert await flow.numbers_drawn() == 4
    assert await flow.events() == []

    await flow.retry()
    assert await flow.dump() == fixture()["imported"]
    assert await flow.numbers_drawn() == 4
    await flow.expect_one_event()
    assert await flow.gaps() == []

  async def test_a_completion_interrupted_after_its_event_records_no_second_one(
    self, worker_session: AsyncSession, posting_events: Callable[[str], None]
  ) -> None:
    posting_events("strict")
    flow = await seeded(worker_session)
    async with interrupted_completion(worker_session):
      await flow.run()
    held = await flow.job()
    assert (held["job_state"], held["job_phase"]) == ("reconciling", "finalize")
    await flow.expect_one_event()

    # The retry finds the event by the job's key.
    await flow.retry()
    assert await flow.dump() == fixture()["imported"]
    await flow.expect_one_event()
    assert await flow.gaps() == []
