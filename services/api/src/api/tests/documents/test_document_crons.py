"""Ports of the documents crons' tests: verify (12), reanchor (3), read (5), classify (2) and jobs (3), under
src/app/api/documents/*/cron/__tests__.

The crons are actors now (PLAN 4.5): the run functions are called with the test's session and a cron context. Each
TS file's CRON_SECRET 401 case is dropped (no HTTP endpoint, no secret), as is reanchor's missing-Supabase-config case
and verify's maxDuration declaration; a run that answered 500 raises here. The verify cron's ledger and audit rows
are real; the documents bucket (bookkeeping's downloadDocumentObject) is faked as the TS mocked the storage client.
"""

import hashlib
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from api.ai.call_limit import current_ai_deadline
from api.bookkeeping import service as bookkeeping
from api.common.cron_context import CronContext, generate_request_id
from api.documents import jobs, repository
from api.documents import service as documents_service
from api.documents.classify import classify as classify_module
from api.settings import settings
from api.tests.documents.conftest import fake_while_stubbed, insert_doc, rows, seed
from api.tests.fixtures.pg import Seeded
from api.tests.port_manifest import pending_repin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture
def ctx() -> CronContext:
  import structlog

  return CronContext(request_id=generate_request_id(), log=structlog.get_logger("test/documents-cron"))


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "DOCUMENT_VERIFY_BATCH_SIZE", "")
  monkeypatch.setattr(settings, "ARKIV_BACKFILL_PAGES_PER_DAY", "")


# ── verify ──────────────────────────────────────────────────────────────────────────────────────────────────────


class Objects:
  """The documents bucket: path -> bytes. downloadDocumentObject tries the stored pointer, then the company-scoped key
  (documents/<company>/<rest>) for a legacy uploader-scoped pointer (documents/<user>/...)."""

  def __init__(self) -> None:
    self.objects: dict[str, bytes] = {}

  def put(self, path: str, content: bytes) -> str:
    self.objects[path] = content
    return hashlib.sha256(content).hexdigest()

  async def __call__(self, storage_path: str, company_id: Any) -> bookkeeping.StoredObject:
    candidates = [storage_path]
    if storage_path.startswith("documents/") and not storage_path.startswith(f"documents/{company_id}/"):
      candidates.append(f"documents/{company_id}/{storage_path.removeprefix('documents/')}")
    for candidate in candidates:
      if candidate in self.objects:
        return bookkeeping.StoredObject(data=self.objects[candidate], resolved_path=candidate)
    return bookkeeping.StoredObject(data=None, error="Object not found")


@pytest.fixture
def objects(monkeypatch: pytest.MonkeyPatch) -> Objects:
  fake = Objects()
  monkeypatch.setattr(bookkeeping, "download_document_object", fake)
  return fake


@pytest.fixture
def batch_sizes(monkeypatch: pytest.MonkeyPatch) -> list[int]:
  seen: list[int] = []
  original = repository.next_documents_for_integrity_check

  async def spy(session: AsyncSession, limit: int = 200) -> list[dict[str, Any]]:
    seen.append(limit)
    return await original(session, limit)

  monkeypatch.setattr(repository, "next_documents_for_integrity_check", spy)
  return seen


async def ledger(session: AsyncSession, document_id: Any = None) -> list[dict[str, Any]]:
  if document_id is None:
    return await rows(session, "SELECT * FROM document_integrity_checks ORDER BY created_at")
  return await rows(session, "SELECT * FROM document_integrity_checks WHERE document_id = :d", d=document_id)


async def incidents(session: AsyncSession) -> list[dict[str, Any]]:
  return await rows(session, "SELECT * FROM audit_log WHERE action = 'INTEGRITY_FAILURE' ORDER BY created_at")


async def block(session: AsyncSession, table: str) -> None:
  """A write the database rejects, as the TS queued `{ error }` for the insert."""
  await session.execute(text("CREATE FUNCTION pg_temp.refuse() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'insert blocked'; END $$"))
  await session.execute(text(f"CREATE TRIGGER test_refuse BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse()"))


class TestVerifyCron:
  async def test_draws_the_batch_from_the_ledger_queue_200_by_default_env_override_honored(
    self, session: AsyncSession, ctx: CronContext, objects: Objects, batch_sizes: list[int], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await jobs.run_verify(session, ctx)
    monkeypatch.setattr(settings, "DOCUMENT_VERIFY_BATCH_SIZE", "50")
    await jobs.run_verify(session, ctx)
    assert batch_sizes == [200, 50]

  async def test_appends_a_passed_ledger_row_on_a_successful_verification(
    self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects
  ) -> None:
    path = f"{seeded.user_id}/{seeded.company_id}/inbox/file.pdf"
    digest = objects.put(path, b"%PDF-1.4 demo content")
    doc = await insert_doc(session, seeded, storage_path=path, sha256_hash=digest)
    out = await jobs.run_verify(session, ctx)
    assert out == {"processed": 1, "verified": 1, "failures": 0, "missingObjects": 0, "writeFailures": 0, "errors": 0}
    [row] = await ledger(session, doc)
    assert (row["company_id"], row["result"], row["expected_sha256"], row["computed_sha256"], row["storage_path"], row["detail"]) == (
      seeded.company_id,
      "passed",
      digest,
      digest,
      path,
      None,
    )
    assert row["checked_at"] is not None
    assert await incidents(session) == []

  async def test_writes_an_integrity_failure_audit_row_and_a_hash_mismatch_ledger_row_on_mismatch(
    self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects
  ) -> None:
    path = "user-1/company-1/inbox/file.pdf"
    objects.put(path, b"tampered content")
    doc = await insert_doc(session, seeded, storage_path=path, sha256_hash="not-the-real-hash")
    out = await jobs.run_verify(session, ctx)
    assert (out["failures"], out["missingObjects"], out["writeFailures"]) == (1, 0, 0)
    [incident] = await incidents(session)
    assert "DOCUMENT_OBJECT_MISSING" not in incident["description"]
    [row] = await ledger(session, doc)
    assert (row["result"], row["expected_sha256"]) == ("hash_mismatch", "not-the-real-hash")

  async def test_verifies_via_the_company_scoped_fallback_key_when_a_concurrent_backfill_re_homed_the_object(
    self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects
  ) -> None:
    digest = objects.put(f"documents/{seeded.company_id}/user-1/1_receipt.pdf", b"healthy bytes")
    doc = await insert_doc(session, seeded, storage_path="documents/user-1/1_receipt.pdf", sha256_hash=digest)
    out = await jobs.run_verify(session, ctx)
    assert await incidents(session) == []
    assert [r["document_id"] for r in await ledger(session)] == [doc]
    assert out == {"processed": 1, "verified": 1, "failures": 0, "missingObjects": 0, "writeFailures": 0, "errors": 0}

  async def test_surfaces_a_missing_storage_object_as_an_audit_incident_and_an_object_missing_ledger_row(
    self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects
  ) -> None:
    missing = await insert_doc(session, seeded, storage_path="user-1/company-1/gone.pdf", created_at="2026-01-01T00:00:00Z")
    healthy_hash = objects.put("user-1/company-1/ok.pdf", b"healthy content")
    healthy = await insert_doc(session, seeded, storage_path="user-1/company-1/ok.pdf", sha256_hash=healthy_hash, created_at="2026-01-02T00:00:00Z")
    out = await jobs.run_verify(session, ctx)
    [incident] = await incidents(session)
    assert incident["record_id"] == missing
    assert "DOCUMENT_OBJECT_MISSING" in incident["description"]
    assert incident["new_state"]["reason"] == "DOCUMENT_OBJECT_MISSING"
    assert sorted(str(r["document_id"]) for r in await ledger(session)) == sorted([str(missing), str(healthy)])
    [missing_row] = await ledger(session, missing)
    assert (missing_row["result"], missing_row["computed_sha256"]) == ("object_missing", None)
    assert out == {"processed": 2, "verified": 1, "failures": 0, "missingObjects": 1, "writeFailures": 0, "errors": 1}

  async def test_does_not_write_a_ledger_row_when_the_audit_insert_fails_so_it_retries_next_run(
    self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects
  ) -> None:
    await insert_doc(session, seeded, storage_path="user-1/company-1/gone.pdf")
    await block(session, "audit_log")
    out = await jobs.run_verify(session, ctx)
    assert await ledger(session) == []
    assert (out["missingObjects"], out["writeFailures"], out["errors"]) == (0, 1, 1)

  async def test_reports_a_rejected_ledger_write_instead_of_swallowing_it(
    self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects
  ) -> None:
    digest = objects.put("p.pdf", b"healthy content")
    await insert_doc(session, seeded, storage_path="p.pdf", sha256_hash=digest)
    await block(session, "document_integrity_checks")
    out = await jobs.run_verify(session, ctx)
    assert out == {"processed": 1, "verified": 0, "failures": 0, "missingObjects": 0, "writeFailures": 1, "errors": 1}

  async def test_counts_a_rejected_audit_write_on_a_hash_mismatch_as_a_write_failure(
    self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects
  ) -> None:
    objects.put("p.pdf", b"tampered content")
    await insert_doc(session, seeded, storage_path="p.pdf", sha256_hash="not-the-real-hash")
    await block(session, "audit_log")
    out = await jobs.run_verify(session, ctx)
    assert await ledger(session) == []
    assert (out["failures"], out["writeFailures"], out["errors"]) == (0, 1, 1)

  async def test_raises_when_the_queue_fetch_fails(self, session: AsyncSession, ctx: CronContext, monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(*_: Any) -> list[dict[str, Any]]:
      raise RuntimeError("db down")

    monkeypatch.setattr(repository, "next_documents_for_integrity_check", down)
    with pytest.raises(RuntimeError, match="db down"):
      await jobs.run_verify(session, ctx)

  async def test_reports_zero_processed_when_there_is_nothing_to_verify(self, session: AsyncSession, ctx: CronContext, objects: Objects) -> None:
    assert await jobs.run_verify(session, ctx) == {"message": "No documents to verify", "processed": 0}

  async def test_never_writes_document_attachments(self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects) -> None:
    # The fix the TS pinned: every write here would run through enforce_period_lock_documents.
    digest = objects.put("p.pdf", b"content")
    doc = await insert_doc(session, seeded, storage_path="p.pdf", sha256_hash=digest)
    before = (await rows(session, "SELECT updated_at, last_integrity_check_at FROM document_attachments WHERE id = :d", d=doc))[0]
    await jobs.run_verify(session, ctx)
    after = (await rows(session, "SELECT updated_at, last_integrity_check_at FROM document_attachments WHERE id = :d", d=doc))[0]
    assert before == after

  async def test_commits_after_each_document_whatever_its_outcome(self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects) -> None:
    """Port case (DECISIONS documents gate): each audit and ledger row is durable on its own, as each PostgREST write
    was; the commit runs once per document, after that document's writes, also when the check raised."""
    good = objects.put("good.pdf", b"content")
    await insert_doc(session, seeded, storage_path="good.pdf", sha256_hash=good)
    await insert_doc(session, seeded, storage_path="gone.pdf", sha256_hash="0" * 64)
    seen: list[int] = []

    async def commit() -> None:
      seen.append(len(await ledger(session)))

    out = await jobs.run_verify(session, ctx, commit=commit)
    assert (out["processed"], out["verified"], out["missingObjects"], out["errors"]) == (2, 1, 1, 1)
    assert sorted(seen) == [1, 2]


# ── reanchor ────────────────────────────────────────────────────────────────────────────────────────────────────


class TestReanchorCron:
  async def test_runs_the_sweep_and_reports_the_summary(self, session: AsyncSession, ctx: CronContext, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []

    async def sweep(s: AsyncSession, *, limit: int = 200) -> dict[str, Any]:
      calls.append(s)
      return {"candidates": 3, "anchored": 2}

    monkeypatch.setattr(bookkeeping, "sweep_floating_supplier_invoice_documents", sweep)
    assert await jobs.run_reanchor(session, ctx) == {"data": {"candidates": 3, "anchored": 2}}
    assert calls == [session]

  @pytest.mark.xfail(
    condition="src/lib/core/documents/supplier-invoice-underlag.ts" in pending_repin("files"),
    reason="the sweep raising on a failed candidate scan is supplier-invoice-underlag.ts at the pin (bookkeeping.delta.28)",
    strict=False,
  )
  async def test_fails_the_run_when_the_candidate_scan_fails_the_real_sweep_a_failing_read(self, session: AsyncSession, ctx: CronContext) -> None:
    # Before: the sweep answered zero candidates and the run succeeded, a broken scan looked like a clean night.
    await session.execute(text("CREATE ROLE test_no_supplier_invoices"))
    await session.execute(text("GRANT SELECT ON document_attachments TO test_no_supplier_invoices"))
    await session.execute(text("SET LOCAL ROLE test_no_supplier_invoices"))
    with pytest.raises(Exception):  # noqa: B017 (the TS asserted only a 5xx)
      await jobs.run_reanchor(session, ctx)


# ── read ────────────────────────────────────────────────────────────────────────────────────────────────────────


class ReadBackfill:
  def __init__(self) -> None:
    self.calls: list[tuple[int, dict[str, Any]]] = []
    self.docs: list[dict[str, Any]] = []
    self.counts = {"processed": 3, "read": 2, "skipped": 1, "errors": 0}

  async def __call__(self, session: Any, limit: int, *, deadline_at: float, budget_pages_per_day: int, on_read: Any, commit: Any = None) -> dict[str, Any]:
    self.calls.append((limit, {"deadline_at": deadline_at, "budget_pages_per_day": budget_pages_per_day, "model_stop": current_ai_deadline()}))
    for doc in self.docs:
      await on_read(doc)
    return self.counts


@pytest.fixture
def backfill(monkeypatch: pytest.MonkeyPatch) -> ReadBackfill:
  fake = ReadBackfill()
  monkeypatch.setattr(documents_service, "read_unread_documents", fake)
  # lanes.ts isBooked / readLaneFor (documents.api.03) while they are stubs: the TS bodies.
  fake_while_stubbed(monkeypatch, documents_service, "is_booked", lambda doc: bool(doc.get("journal_entry_id") or doc.get("journal_entry_line_id")))

  def lane(doc: dict[str, Any]) -> str:
    created = doc.get("created_at")
    if not created:
      return "live"
    age = datetime.now(UTC) - datetime.fromisoformat(created.replace("Z", "+00:00"))
    if not age > timedelta(days=30):
      return "live"
    return "history_tied" if doc.get("journal_entry_id") or doc.get("journal_entry_line_id") else "history_loose"

  fake_while_stubbed(monkeypatch, documents_service, "read_lane_for", lane)
  return fake


@pytest.fixture
def enqueued(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
  calls: list[tuple[str, str, str]] = []

  async def enqueue(_session: Any, company_id: str, document_id: str, kind: str) -> bool:
    calls.append((company_id, document_id, kind))
    return True

  monkeypatch.setattr(documents_service, "enqueue_document_job", enqueue)
  return calls


class TestReadCron:
  async def test_reads_one_bounded_batch_of_unread_documents_and_reports_the_counts(
    self, session: AsyncSession, ctx: CronContext, backfill: ReadBackfill
  ) -> None:
    out = await jobs.run_read(session, ctx)
    assert out == {"ok": True, "processed": 3, "read": 2, "skipped": 1, "errors": 0}
    assert backfill.calls[0][0] == 40
    assert backfill.calls[0][1]["budget_pages_per_day"] == 0

  async def test_counts_its_time_from_when_the_run_started_no_document_after_180_s_no_model_call_after_280_s(
    self, session: AsyncSession, ctx: CronContext, backfill: ReadBackfill
  ) -> None:
    await jobs.run_read(session, replace(ctx, started_at=1_000_000))
    assert (backfill.calls[0][1]["deadline_at"], backfill.calls[0][1]["model_stop"]) == (1_180_000, 1_280_000)

  async def test_passes_the_daily_page_budget_for_voucher_tied_history_from_the_environment(
    self, session: AsyncSession, ctx: CronContext, backfill: ReadBackfill, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "ARKIV_BACKFILL_PAGES_PER_DAY", "250")
    await jobs.run_read(session, ctx)
    assert backfill.calls[0][1]["budget_pages_per_day"] == 250

  async def test_queues_the_classification_of_every_untyped_document_it_read_whichever_company(
    self, session: AsyncSession, ctx: CronContext, backfill: ReadBackfill, enqueued: list[tuple[str, str, str]]
  ) -> None:
    backfill.docs = [
      {"id": "d1", "company_id": "co-1", "doc_type": None},
      {"id": "d2", "company_id": "co-1", "doc_type": "receipt"},
      {"id": "d3", "company_id": "co-2", "doc_type": None},
    ]
    await jobs.run_read(session, ctx)
    assert enqueued == [("co-1", "d1", "classify"), ("co-2", "d3", "classify")]

  async def test_leaves_history_it_read_untyped_without_a_budget_and_types_it_under_one(
    self, session: AsyncSession, ctx: CronContext, backfill: ReadBackfill, enqueued: list[tuple[str, str, str]], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    old = (datetime.now(UTC) - timedelta(days=90)).isoformat()
    backfill.docs = [
      {"id": "old", "company_id": "co-1", "doc_type": None, "created_at": old},
      {"id": "new", "company_id": "co-1", "doc_type": None, "created_at": datetime.now(UTC).isoformat()},
    ]
    await jobs.run_read(session, ctx)
    assert enqueued == [("co-1", "new", "classify")]
    enqueued.clear()
    monkeypatch.setattr(settings, "ARKIV_BACKFILL_PAGES_PER_DAY", "50")
    await jobs.run_read(session, ctx)
    assert len(enqueued) == 2


# ── classify ────────────────────────────────────────────────────────────────────────────────────────────────────


class TestClassifyCron:
  async def test_finds_the_companies_from_the_newest_untyped_rows(self, session: AsyncSession, ctx: CronContext, monkeypatch: pytest.MonkeyPatch) -> None:
    first = await seed(session, name="Nio AB")
    second = await seed(session, name="Tre AB")
    read = {"pages_read_at": "2026-09-21T00:00:00Z", "page_count": 1}
    await insert_doc(session, second, created_at="2026-09-01T00:00:00Z", **read)
    await insert_doc(session, first, created_at="2026-09-03T00:00:00Z", **read)
    await insert_doc(session, first, created_at="2026-09-02T00:00:00Z", **read)
    await insert_doc(session, first, created_at="2026-09-04T00:00:00Z")  # unread: no pages to classify
    calls: list[tuple[str, int]] = []

    async def classify(_session: Any, company_id: str, limit: int, **_: Any) -> Any:
      calls.append((company_id, limit))
      return classify_module.BackfillCounts(processed=2, classified=2, held=1)

    monkeypatch.setattr(jobs, "classify_unclassified_documents", classify)
    ctx = replace(ctx, started_at=round(time.time() * 1000))
    out = await jobs.run_classify(session, ctx)
    assert calls == [(str(first.company_id), 10), (str(second.company_id), 10)]
    assert (out["companies"], out["processed"], out["classified"], out["held"]) == (2, 4, 4, 2)
    assert out["stale"] == {"candidates": 0, "queued": 0, "skipped": 0}

  async def test_hands_every_batch_the_run_deadline_counted_from_when_the_run_started(
    self, session: AsyncSession, ctx: CronContext, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """So the check sits in front of each document."""
    for name in ("Ett AB", "Två AB"):
      await insert_doc(session, await seed(session, name=name), pages_read_at="2026-09-21T00:00:00Z", page_count=1)
    monkeypatch.setattr(jobs, "time", _Clock(1_000_000))
    deadlines: list[Any] = []

    async def classify(_session: Any, company_id: str, limit: int, *, deadline_at: Any = None) -> Any:
      deadlines.append(deadline_at)
      return classify_module.BackfillCounts()

    monkeypatch.setattr(jobs, "classify_unclassified_documents", classify)
    ctx = replace(ctx, started_at=1_000_000)
    await jobs.run_classify(session, ctx)
    assert deadlines == [1_200_000, 1_200_000]

  async def test_stops_starting_companies_at_its_time_budget_and_counts_what_it_left_to_the_next_run(
    self, session: AsyncSession, ctx: CronContext, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """Each company's batch takes a minute (a provider outage: ~15 s a document); the fourth is cut short by its own
    deadline check."""
    for n in range(6):
      await insert_doc(session, await seed(session, name=f"Bolag {n} AB"), pages_read_at="2026-09-21T00:00:00Z", page_count=1)
    clock = _Clock(1_000_000)
    monkeypatch.setattr(jobs, "time", clock)
    calls: list[str] = []

    async def classify(_session: Any, company_id: str, limit: int, **_: Any) -> Any:
      calls.append(company_id)
      clock.now += 60_000
      return classify_module.BackfillCounts(processed=4, errors=4, deferred=6 if clock.now > 1_200_000 else 0)

    monkeypatch.setattr(jobs, "classify_unclassified_documents", classify)
    ctx = replace(ctx, started_at=1_000_000)
    out = await jobs.run_classify(session, ctx)
    # 200 s: batches start at 0, 60, 120 and 180 s; at 240 s nothing more is started.
    assert len(calls) == 4
    assert (out["deferredCompanies"], out["deferred"], out["processed"]) == (2, 6, 16)

  async def test_ends_every_model_call_of_the_run_before_the_run_is_killed(
    self, session: AsyncSession, ctx: CronContext, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """A call cannot outlive the run: 270 s into a 300 s run."""
    await insert_doc(session, await seed(session, name="Ett AB"), pages_read_at="2026-09-21T00:00:00Z", page_count=1)
    monkeypatch.setattr(jobs, "time", _Clock(1_000_000))
    stops: list[Any] = []

    async def classify(_session: Any, company_id: str, limit: int, **_: Any) -> Any:
      stops.append(current_ai_deadline())
      return classify_module.BackfillCounts(processed=1, classified=1)

    monkeypatch.setattr(jobs, "classify_unclassified_documents", classify)
    ctx = replace(ctx, started_at=1_000_000)
    await jobs.run_classify(session, ctx)
    assert stops == [1_270_000]


class _Clock:
  """`time` as the cron reads it, at a fixed epoch-ms instant the case moves (the TS spied on Date.now)."""

  def __init__(self, now_ms: float) -> None:
    self.now = now_ms

  def time(self) -> float:
    return self.now / 1000


# ── jobs ────────────────────────────────────────────────────────────────────────────────────────────────────────


class TestJobsCron:
  async def test_tops_up_extraction_jobs_runs_the_due_jobs_within_the_time_budget_and_reports_it(
    self, session: AsyncSession, ctx: CronContext, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls: dict[str, Any] = {}

    async def missing(_session: Any, limit: int) -> int:
      calls["missing"] = limit
      return 2

    async def run(_session: Any, **kwargs: Any) -> dict[str, int]:
      calls["run"] = {**kwargs, "model_stop": current_ai_deadline()}
      return {"claimed": 3, "done": 2, "failed": 1}

    monkeypatch.setattr(documents_service, "enqueue_missing_extractions", missing)
    monkeypatch.setattr(documents_service, "run_document_jobs", run)
    out = await jobs.run_jobs(session, replace(ctx, started_at=1_000_000))
    assert out == {"ok": True, "backfilled": 2, "claimed": 3, "done": 2, "failed": 1}
    assert calls["missing"] == 20
    # Counted from when the run started: no job is claimed after 180 s, no model call is open after 280 s.
    assert (calls["run"]["deadline_at"], calls["run"]["model_stop"]) == (1_180_000, 1_280_000)
    # The time is the only stop: a cap of 8 a run held every company's documents behind one import (crm#2166).
    assert "limit" not in calls["run"]
    assert calls["run"]["worker"].startswith("cron:")
    assert calls["run"]["commit"] is not None

  async def test_the_deadline_becomes_the_previous_pins_time_budget_until_documents_delta_02(self, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.documents import job_queue
    from api.documents.read import store

    seen: dict[str, Any] = {}

    async def run(_session: Any, **kwargs: Any) -> dict[str, int]:
      seen["jobs"] = kwargs["budget_ms"]
      return {"claimed": 0, "done": 0, "failed": 0, "returned": 0}

    async def read(_session: Any, _limit: int, **kwargs: Any) -> dict[str, int]:
      seen["read"] = kwargs["budget_ms"]
      return {"processed": 0}

    monkeypatch.setattr(job_queue, "run_document_jobs", run)
    monkeypatch.setattr(store, "read_unread_documents", read)
    monkeypatch.setattr(time, "time", lambda: 1_000.0)
    await documents_service.run_document_jobs(None, worker="cron:local", deadline_at=1_180_000)  # type: ignore[arg-type]
    await documents_service.read_unread_documents(None, 40, deadline_at=999_000, budget_pages_per_day=0, on_read=None)  # type: ignore[arg-type]
    assert seen == {"jobs": 180_000, "read": 0}

  async def test_runs_the_queue_when_the_extraction_top_up_fails(self, session: AsyncSession, ctx: CronContext, monkeypatch: pytest.MonkeyPatch) -> None:
    # One failing RPC used to stop every claim.
    async def missing(_session: Any, limit: int) -> int:
      raise RuntimeError("extraction backfill failed: boom")

    runs: list[int] = []

    async def run(_session: Any, **_: Any) -> dict[str, int]:
      runs.append(1)
      return {"claimed": 2, "done": 2, "failed": 0}

    monkeypatch.setattr(documents_service, "enqueue_missing_extractions", missing)
    monkeypatch.setattr(documents_service, "run_document_jobs", run)
    # The jobs ran and are reported; the run still fails, since it did not do all of its work.
    with pytest.raises(jobs.DocumentJobsIncomplete) as raised:
      await jobs.run_jobs(session, ctx)
    assert runs == [1]
    assert {k: raised.value.body[k] for k in ("ok", "backfilled", "claimed", "done", "failed")} == {
      "ok": False,
      "backfilled": None,
      "claimed": 2,
      "done": 2,
      "failed": 0,
    }

  async def test_raises_when_the_queue_cannot_be_claimed(self, session: AsyncSession, ctx: CronContext, monkeypatch: pytest.MonkeyPatch) -> None:
    async def missing(_session: Any, limit: int) -> int:
      return 0

    async def run(_session: Any, **_: Any) -> dict[str, int]:
      raise RuntimeError("claim failed: boom")

    monkeypatch.setattr(documents_service, "enqueue_missing_extractions", missing)
    monkeypatch.setattr(documents_service, "run_document_jobs", run)
    with pytest.raises(RuntimeError, match="claim failed: boom"):
      await jobs.run_jobs(session, ctx)
