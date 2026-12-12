"""Ports of the documents crons' tests: verify (27), reanchor (4), read (5), classify (2) and jobs (3), under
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
from uuid import uuid4

import pytest
from api.ai.call_limit import current_ai_deadline
from api.bookkeeping import document_service
from api.bookkeeping import service as bookkeeping
from api.bookkeeping.documents_bucket import NOT_FOUND_MESSAGE, StoredBlob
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
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio


@pytest.fixture
def ctx() -> CronContext:
  import structlog

  # started_at as with_cron_context sets it: the run started now.
  return CronContext(request_id=generate_request_id(), log=structlog.get_logger("test/documents-cron"), started_at=round(time.time() * 1000))


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "DOCUMENT_VERIFY_BATCH_SIZE", "")
  monkeypatch.setattr(settings, "ARKIV_BACKFILL_PAGES_PER_DAY", "")


# ── verify ──────────────────────────────────────────────────────────────────────────────────────────────────────


class Objects:
  """The documents bucket bookkeeping's downloadDocumentObject (storage-key.ts) reads: path -> bytes, or the error
  message the bucket reports for a path (as Fortknox's S3 bucket words it), with a queue of one-off answers. The
  storage-js error shapes the TS queued are what bookkeeping.storage_error_shape makes of these messages."""

  def __init__(self) -> None:
    self.objects: dict[str, bytes] = {}
    self.errors: dict[str, str] = {}
    self.queue: dict[str, list[str]] = {}
    self.calls: list[str] = []
    self.on_download: Any = None

  def put(self, path: str, content: bytes) -> str:
    self.objects[path] = content
    return hashlib.sha256(content).hexdigest()

  async def download(self, path: str) -> tuple[Any, str | None]:
    self.calls.append(path)
    if self.on_download is not None:
      self.on_download()
    queued = self.queue.get(path)
    if queued:
      return None, queued.pop(0)
    if path in self.errors:
      return None, self.errors[path]
    if path in self.objects:
      return StoredBlob(self.objects[path], "application/pdf"), None
    return None, NOT_FOUND_MESSAGE


@pytest.fixture
def objects(monkeypatch: pytest.MonkeyPatch) -> Objects:
  fake = Objects()
  monkeypatch.setattr(document_service, "bucket", lambda: fake)
  # The 0.5 s pause before the one retry of a failed download.
  monkeypatch.setattr(jobs, "DOWNLOAD_RETRY_PAUSE_MS", 0)
  return fake


def s3_error(code: str, message: str) -> str:
  """How the documents bucket reports an S3 error answer (botocore's ClientError text)."""
  return f"An error occurred ({code}) when calling the GetObject operation: {message}"


NO_ANSWER = "Could not connect to the endpoint URL"
FORBIDDEN = s3_error("AccessDenied", "Access Denied")
UNAVAILABLE = s3_error("ServiceUnavailable", "Service Unavailable")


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
    return await rows(session, "SELECT * FROM document_integrity_checks ORDER BY checked_at")
  return await rows(session, "SELECT * FROM document_integrity_checks WHERE document_id = :d", d=document_id)


async def incidents(session: AsyncSession) -> list[dict[str, Any]]:
  return await rows(session, "SELECT * FROM audit_log WHERE action = 'INTEGRITY_FAILURE' ORDER BY created_at")


async def block(session: AsyncSession, table: str) -> None:
  """A write the database rejects, as the TS queued `{ error }` for the insert."""
  await session.execute(text("CREATE FUNCTION pg_temp.refuse() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'insert blocked'; END $$"))
  await session.execute(text(f"CREATE TRIGGER test_refuse BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse()"))


def key(seeded: Seeded, name: str) -> str:
  """A key in the company's own folder of the documents bucket."""
  return f"documents/{seeded.company_id}/{seeded.user_id}/{name}"


def legacy(seeded: Seeded) -> tuple[str, str]:
  """A legacy uploader-scoped pointer and the company-scoped key downloadDocumentObject tries after it."""
  return f"documents/{seeded.user_id}/1_receipt.pdf", f"documents/{seeded.company_id}/{seeded.user_id}/1_receipt.pdf"


async def docs_in_order(session: AsyncSession, seeded: Seeded, paths: list[str], **columns: Any) -> list[Any]:
  """Documents the queue hands out in this order (never-checked first, then created_at)."""
  return [await insert_doc(session, seeded, storage_path=path, created_at=f"2026-01-01T00:{i:02d}:00Z", **columns) for i, path in enumerate(paths)]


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
    path = key(seeded, "inbox/file.pdf")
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
    path = key(seeded, "inbox/file.pdf")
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
    stored, scoped = legacy(seeded)
    digest = objects.put(scoped, b"healthy bytes")
    doc = await insert_doc(session, seeded, storage_path=stored, sha256_hash=digest)
    out = await jobs.run_verify(session, ctx)
    assert await incidents(session) == []
    assert [r["document_id"] for r in await ledger(session)] == [doc]
    assert out == {"processed": 1, "verified": 1, "failures": 0, "missingObjects": 0, "writeFailures": 0, "errors": 0}

  async def test_surfaces_a_missing_storage_object_as_an_audit_incident_and_an_object_missing_ledger_row(
    self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects
  ) -> None:
    healthy_hash = objects.put(key(seeded, "ok.pdf"), b"healthy content")
    missing, healthy = await docs_in_order(session, seeded, [key(seeded, "gone.pdf"), key(seeded, "ok.pdf")])
    await session.execute(text("UPDATE document_attachments SET sha256_hash = :h WHERE id = :d"), {"h": healthy_hash, "d": healthy})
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
    await insert_doc(session, seeded, storage_path=key(seeded, "gone.pdf"))
    await block(session, "audit_log")
    out = await jobs.run_verify(session, ctx)
    assert await ledger(session) == []
    assert (out["missingObjects"], out["writeFailures"], out["errors"]) == (0, 1, 1)

  async def test_reports_a_rejected_ledger_write_instead_of_swallowing_it(
    self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects
  ) -> None:
    digest = objects.put(key(seeded, "p.pdf"), b"healthy content")
    await insert_doc(session, seeded, storage_path=key(seeded, "p.pdf"), sha256_hash=digest)
    await block(session, "document_integrity_checks")
    out = await jobs.run_verify(session, ctx)
    assert out == {"processed": 1, "verified": 0, "failures": 0, "missingObjects": 0, "writeFailures": 1, "errors": 1}

  async def test_counts_a_rejected_audit_write_on_a_hash_mismatch_as_a_write_failure(
    self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects
  ) -> None:
    objects.put(key(seeded, "p.pdf"), b"tampered content")
    await insert_doc(session, seeded, storage_path=key(seeded, "p.pdf"), sha256_hash="not-the-real-hash")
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
    digest = objects.put(key(seeded, "p.pdf"), b"content")
    doc = await insert_doc(session, seeded, storage_path=key(seeded, "p.pdf"), sha256_hash=digest)
    before = (await rows(session, "SELECT updated_at, last_integrity_check_at FROM document_attachments WHERE id = :d", d=doc))[0]
    await jobs.run_verify(session, ctx)
    after = (await rows(session, "SELECT updated_at, last_integrity_check_at FROM document_attachments WHERE id = :d", d=doc))[0]
    assert before == after

  async def test_commits_after_each_document_whatever_its_outcome(self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects) -> None:
    """Port case (DECISIONS documents gate): each audit and ledger row is durable on its own, as each PostgREST write
    was; the commit runs once per document, after that document's writes, also when the check raised."""
    good = objects.put(key(seeded, "good.pdf"), b"content")
    await insert_doc(session, seeded, storage_path=key(seeded, "good.pdf"), sha256_hash=good)
    await insert_doc(session, seeded, storage_path=key(seeded, "gone.pdf"), sha256_hash="0" * 64)
    seen: list[int] = []

    async def commit() -> None:
      seen.append(len(await ledger(session)))

    out = await jobs.run_verify(session, ctx, commit=commit)
    assert (out["processed"], out["verified"], out["missingObjects"], out["errors"]) == (2, 1, 1, 1)
    assert sorted(seen) == [1, 2]

  async def test_retries_a_failed_download_once_before_anything_is_written_a_hiccup_is_not_a_missing_object(
    self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects
  ) -> None:
    path = key(seeded, "inbox/file.pdf")
    doc = await insert_doc(session, seeded, storage_path=path, sha256_hash=objects.put(path, b"healthy content"))
    objects.queue[path] = [NO_ANSWER]
    out = await jobs.run_verify(session, ctx)
    assert out == {"processed": 1, "verified": 1, "failures": 0, "missingObjects": 0, "writeFailures": 0, "errors": 0}
    assert await incidents(session) == []
    assert [(r["document_id"], r["result"]) for r in await ledger(session)] == [(doc, "passed")]

  async def test_writes_nothing_permanent_when_storage_itself_fails_twice_the_document_stays_in_the_queue(
    self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects
  ) -> None:
    path = key(seeded, "outage.pdf")
    doc = await insert_doc(session, seeded, storage_path=path)
    objects.errors[path] = s3_error("502", "Bad Gateway")
    with capture_logs() as logs:
      out = await jobs.run_verify(session, ctx)
    assert (await incidents(session), await ledger(session)) == ([], [])
    assert out == {"processed": 1, "verified": 0, "failures": 0, "missingObjects": 0, "writeFailures": 0, "errors": 0, "storageOutages": 1}
    assert objects.calls == [path, path]
    errors = [log for log in logs if log["log_level"] == "error"]
    assert [(e["event"], e.get("storageOutages"), e.get("documentIds")) for e in errors] == [
      ("documents left for the next run: storage could not serve them", 1, [str(doc)])
    ]

  @pytest.mark.parametrize(
    "other_key",
    [s3_error("InternalError", "Internal Server Error"), s3_error("429", "Too Many Requests"), s3_error("InvalidAccessKeyId", "Unauthorized"), NO_ANSWER],
    ids=["a 5xx", "a 429", "a 401", "no answer"],
  )
  async def test_never_writes_missing_when_the_stored_key_answered_not_found_and_the_other_key_failed(
    self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects, other_key: str
  ) -> None:
    stored, scoped = legacy(seeded)
    await insert_doc(session, seeded, storage_path=stored)
    objects.errors[scoped] = other_key
    out = await jobs.run_verify(session, ctx)
    assert (await incidents(session), await ledger(session)) == ([], [])
    assert (out["processed"], out["missingObjects"], out["errors"], out["storageOutages"]) == (1, 0, 0, 1)
    assert objects.calls == [stored, scoped, stored, scoped]

  async def test_records_a_document_storage_refuses_at_every_key_as_unreadable_never_missing_so_it_moves_behind_the_others(
    self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects
  ) -> None:
    stored, scoped = legacy(seeded)
    objects.errors[stored] = objects.errors[scoped] = FORBIDDEN
    refused, following = await docs_in_order(session, seeded, [stored, key(seeded, "next.pdf")])
    await session.execute(
      text("UPDATE document_attachments SET sha256_hash = :h WHERE id = :d"), {"h": objects.put(key(seeded, "next.pdf"), b"served"), "d": following}
    )
    with capture_logs() as logs:
      out = await jobs.run_verify(session, ctx)
    assert await incidents(session) == []
    [refused_row] = await ledger(session, refused)
    assert (refused_row["result"], refused_row["computed_sha256"]) == ("unreadable", None)
    assert "Access Denied" in refused_row["detail"]
    assert [r["result"] for r in await ledger(session, following)] == ["passed"]
    assert (out["processed"], out["verified"], out["missingObjects"], out["errors"], out["unreadable"]) == (2, 1, 0, 0, 1)
    errors = [log for log in logs if log["log_level"] == "error"]
    assert [(e["event"], e.get("unreadable"), e.get("documentIds")) for e in errors] == [
      ("documents storage refuses to serve: recorded unreadable, behind the others in the queue", 1, [str(refused)])
    ]

  async def test_counts_a_400_invalid_key_as_not_found_no_object_can_be_at_a_key_storage_rejects(
    self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects
  ) -> None:
    stored, scoped = legacy(seeded)
    doc = await insert_doc(session, seeded, storage_path=stored)
    objects.errors[scoped] = s3_error("InvalidKey", f"Invalid key: {scoped}")
    out = await jobs.run_verify(session, ctx)
    assert (out["processed"], out["missingObjects"]) == (1, 1)
    assert [(r["document_id"], r["result"]) for r in await ledger(session)] == [(doc, "object_missing")]

  async def test_records_nothing_when_one_key_answered_not_found_and_storage_refuses_the_other_left_for_the_next_run(
    self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects
  ) -> None:
    stored, scoped = legacy(seeded)
    await insert_doc(session, seeded, storage_path=stored)
    objects.errors[scoped] = FORBIDDEN
    out = await jobs.run_verify(session, ctx)
    assert (await incidents(session), await ledger(session)) == ([], [])
    assert (out["processed"], out["missingObjects"], out["storageOutages"]) == (1, 0, 1)

  async def test_never_stops_for_documents_storage_refuses_however_many_in_a_row(
    self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects
  ) -> None:
    # Only a failure of storage itself stops the run.
    paths = [key(seeded, f"r{i}.pdf") for i in range(7)] + [key(seeded, "served.pdf")]
    for path in paths[:7]:
      objects.errors[path] = FORBIDDEN
    *_, served = await docs_in_order(session, seeded, paths)
    await session.execute(text("UPDATE document_attachments SET sha256_hash = :h WHERE id = :d"), {"h": objects.put(paths[7], b"served"), "d": served})
    out = await jobs.run_verify(session, ctx)
    assert (out["processed"], out["verified"], out["unreadable"]) == (8, 1, 7)
    assert [r["result"] for r in await ledger(session)] == ["unreadable"] * 7 + ["passed"]

  async def test_reports_an_unreadable_document_once_when_its_turn_comes_again_and_storage_still_refuses_a_warning(
    self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects
  ) -> None:
    stored, scoped = legacy(seeded)
    objects.errors[stored] = objects.errors[scoped] = FORBIDDEN
    doc = await insert_doc(session, seeded, storage_path=stored)
    await session.execute(
      text("""
        INSERT INTO document_integrity_checks (company_id, document_id, checked_at, expected_sha256, storage_path, result, detail)
        VALUES (:c, :d, now() - interval '2 days', 'x', :p, 'unreadable', 'UNREADABLE: earlier')
      """),
      {"c": seeded.company_id, "d": doc, "p": stored},
    )
    with capture_logs() as logs:
      out = await jobs.run_verify(session, ctx)
    assert out["unreadable"] == 1
    assert [r["result"] for r in await ledger(session, doc)] == ["unreadable", "unreadable"]
    assert [log for log in logs if log["log_level"] == "error"] == []

  async def test_leaves_an_unreadable_document_in_the_queue_while_the_ledger_does_not_take_the_result_yet(
    self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects
  ) -> None:
    # The migration that adds 'unreadable' not applied: the ledger's CHECK refuses it.
    stored, scoped = legacy(seeded)
    objects.errors[stored] = objects.errors[scoped] = FORBIDDEN
    await insert_doc(session, seeded, storage_path=stored)
    await session.execute(
      text("""
        CREATE FUNCTION pg_temp.no_unreadable() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.result = 'unreadable' THEN
            RAISE check_violation USING MESSAGE = 'new row violates check constraint "document_integrity_checks_result_check"';
          END IF;
          RETURN NEW;
        END $$
      """)
    )
    await session.execute(
      text("CREATE TRIGGER test_no_unreadable BEFORE INSERT ON document_integrity_checks FOR EACH ROW EXECUTE FUNCTION pg_temp.no_unreadable()")
    )
    out = await jobs.run_verify(session, ctx)
    assert (out["processed"], out["writeFailures"], out["errors"], out["storageOutages"]) == (1, 0, 0, 1)

  async def test_records_a_document_whose_key_is_not_inside_its_company_as_unreadable_without_reading_it(
    self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects
  ) -> None:
    # And without writing it missing.
    doc = await insert_doc(session, seeded, storage_path=f"documents/{uuid4()}/user-9/1_faktura.pdf")
    out = await jobs.run_verify(session, ctx)
    assert (out["processed"], out["unreadable"], out["missingObjects"]) == (1, 1, 0)
    assert objects.calls == []
    assert await incidents(session) == []
    assert [(r["document_id"], r["result"]) for r in await ledger(session)] == [(doc, "unreadable")]

  async def test_writes_missing_when_every_key_answered_not_found(self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects) -> None:
    stored, _ = legacy(seeded)
    doc = await insert_doc(session, seeded, storage_path=stored)
    out = await jobs.run_verify(session, ctx)
    assert (out["processed"], out["missingObjects"]) == (1, 1)
    assert [(i["action"], i["record_id"]) for i in await incidents(session)] == [("INTEGRITY_FAILURE", doc)]
    assert [(r["document_id"], r["result"]) for r in await ledger(session)] == [(doc, "object_missing")]

  async def test_never_takes_a_missing_bucket_for_a_missing_document(self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects) -> None:
    path = key(seeded, "inbox/file.pdf")
    await insert_doc(session, seeded, storage_path=path)
    objects.errors[path] = s3_error("NoSuchBucket", "The specified bucket does not exist")
    await jobs.run_verify(session, ctx)
    assert (await incidents(session), await ledger(session)) == ([], [])

  async def test_stops_after_five_documents_in_a_row_storage_could_not_serve_and_fails_once(
    self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects
  ) -> None:
    paths = [key(seeded, f"{i}.pdf") for i in range(8)]
    for path in paths:
      objects.errors[path] = UNAVAILABLE
    await docs_in_order(session, seeded, paths)
    with pytest.raises(jobs.DocumentVerifyStopped, match="storage could not serve 5 documents in a row; 3 left for the next run") as stopped:
      await jobs.run_verify(session, ctx)
    assert stopped.value.details == {
      "processed": 5,
      "verified": 0,
      "failures": 0,
      "missingObjects": 0,
      "writeFailures": 0,
      "errors": 0,
      "storageOutages": 5,
      "deferred": 3,
    }
    assert len(objects.calls) == 10
    assert await incidents(session) == []

  async def test_goes_on_when_storage_serves_a_document_between_failures(
    self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects
  ) -> None:
    paths = [key(seeded, f"{i}.pdf") for i in range(9)]
    for i, path in enumerate(paths):
      if i != 4:
        objects.errors[path] = UNAVAILABLE
    docs = await docs_in_order(session, seeded, paths)
    await session.execute(text("UPDATE document_attachments SET sha256_hash = :h WHERE id = :d"), {"h": objects.put(paths[4], b"served"), "d": docs[4]})
    out = await jobs.run_verify(session, ctx)
    assert (out["processed"], out["verified"], out["storageOutages"]) == (9, 1, 8)

  async def test_starts_no_document_after_240_s_and_leaves_the_rest_first_in_the_queue(
    self, session: AsyncSession, seeded: Seeded, ctx: CronContext, objects: Objects, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    paths = [key(seeded, f"{name}.pdf") for name in ("a", "b", "c")]
    docs = await docs_in_order(session, seeded, paths)
    for doc, path in zip(docs, paths, strict=True):
      await session.execute(
        text("UPDATE document_attachments SET sha256_hash = :h WHERE id = :d"), {"h": objects.put(path, f"content {doc}".encode()), "d": doc}
      )
    clock = {"now": 1_000_000.0}
    monkeypatch.setattr(jobs.time, "time", lambda: clock["now"] / 1000)

    def advance() -> None:
      clock["now"] += 130_000

    objects.on_download = advance
    out = await jobs.run_verify(session, replace(ctx, started_at=1_000_000))
    assert out == {"processed": 2, "verified": 2, "failures": 0, "missingObjects": 0, "writeFailures": 0, "errors": 0, "deferred": 1}
    assert [r["document_id"] for r in await ledger(session)] == docs[:2]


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

  async def test_the_queue_runs_to_the_deadline_and_the_read_backfill_gets_it_as_the_previous_pins_time_budget(self, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.documents import job_queue
    from api.documents.read import store

    seen: dict[str, Any] = {}

    async def run(_session: Any, **kwargs: Any) -> dict[str, int]:
      seen["jobs"] = kwargs["deadline_at"]
      return {"claimed": 0, "done": 0, "failed": 0}

    async def read(_session: Any, _limit: int, **kwargs: Any) -> dict[str, int]:
      seen["read"] = kwargs["budget_ms"]
      return {"processed": 0}

    monkeypatch.setattr(job_queue, "run_document_jobs", run)
    monkeypatch.setattr(store, "read_unread_documents", read)
    monkeypatch.setattr(time, "time", lambda: 1_000.0)
    await documents_service.run_document_jobs(None, worker="cron:local", deadline_at=1_180_000)  # type: ignore[arg-type]
    await documents_service.read_unread_documents(None, 40, deadline_at=999_000, budget_pages_per_day=0, on_read=None)  # type: ignore[arg-type]
    assert seen == {"jobs": 1_180_000, "read": 0}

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
