"""Undo and resume of an SIE import as an operation (api.sie.job_actions): who may, what a refusal answers, and what a dry
run tells (sie-job-action-service.ts, with the action cases of src/lib/import/__tests__/sie-live-corrections.test.ts).
request_sie_import_undo, resume_sie_import_job and the lock refusal are replaced: their own suites test them."""

from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from api.bookkeeping.journal_rpc import RpcError
from api.sie import import_jobs, service
from api.sie.job_actions import request_sie_import_action
from api.sie.live_corrections import LiveCorrection, live_correction_sentence
from api.tests.bookkeeping.sie_jobs import SieJob
from api.tests.fixtures.pg import insert_company_member, insert_user
from api.tests.import_export.sie_job_kit import add_year, finish_one, job_row, request_undo, started_job
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LIVE = "SIE undo requires review: an imported voucher has a live correction"


@pytest.fixture(autouse=True)
def lock(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  mock = AsyncMock(return_value=None)
  monkeypatch.setattr(service, "read_sie_undo_lock_refusal", mock)
  return mock


@pytest.fixture
def rpcs(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncMock]:
  mocks = {"undo": AsyncMock(), "resume": AsyncMock()}
  monkeypatch.setattr(service, "request_sie_import_undo", mocks["undo"])
  monkeypatch.setattr(service, "resume_sie_import_job", mocks["resume"])
  return mocks


async def completed(session: AsyncSession) -> SieJob:
  job = await started_job(session)
  await finish_one(job)
  return job


async def act(job: SieJob, action: Any = "undo", *, by: Any = None, dry_run: bool = False) -> Any:
  return await request_sie_import_action(job.session, job.s.company_id, by or job.s.user_id, str(job.id), action, dry_run=dry_run)


class TestRequest:
  async def test_an_accepted_undo_answers_the_jobs_new_state(self, session: AsyncSession, rpcs: dict[str, AsyncMock]) -> None:
    job = await completed(session)
    rpcs["undo"].return_value = {"id": job.id, "job_state": "undoing", "job_phase": "undo"}
    outcome = await act(job)
    assert outcome.data == {"import_id": str(job.id), "action": "undo", "state": "undoing", "phase": "undo", "accepted": True}

  async def test_an_unknown_and_a_legacy_import(self, session: AsyncSession, rpcs: dict[str, AsyncMock]) -> None:
    job = await completed(session)
    outcome = await request_sie_import_action(session, job.s.company_id, job.s.user_id, str(uuid4()), "undo")
    assert (outcome.code, outcome.details) == ("NOT_FOUND", {"resource": "sie_import"})
    legacy = "INSERT INTO sie_imports (id, company_id, user_id, filename, file_hash, sie_type, status) VALUES (:i, :c, :u, 'old.se', 'h', 4, 'completed')"
    legacy_id = uuid4()
    await session.execute(text(legacy), {"i": legacy_id, "c": job.s.company_id, "u": job.s.user_id})
    outcome = await request_sie_import_action(session, job.s.company_id, job.s.user_id, str(legacy_id), "undo")
    assert outcome.code == "SIE_IMPORT_LEGACY_REVIEW_REQUIRED"
    rpcs["undo"].assert_not_awaited()

  async def test_an_undo_takes_an_admin_and_a_resume_also_whoever_ran_it(self, session: AsyncSession, rpcs: dict[str, AsyncMock]) -> None:
    job = await completed(session)
    member = await insert_user(session)
    await insert_company_member(session, job.s.company_id, member, "member")
    for action, message in (("undo", "kan ångra en SIE-import"), ("resume", "kan återuppta den")):
      outcome = await act(job, action, by=member)
      assert (outcome.code, outcome.details) == ("FORBIDDEN", {"required_roles": ["owner", "admin"]})
      assert message in outcome.message_sv
    await session.execute(text("UPDATE sie_imports SET execution_actor_id = :m WHERE id = :i"), {"m": member, "i": job.id})
    rpcs["resume"].return_value = await job_row(job)
    assert (await act(job, "resume", by=member)).ok
    assert (await act(job, by=member)).code == "FORBIDDEN"
    rpcs["undo"].assert_not_awaited()

  @pytest.mark.parametrize(
    ("refused", "code", "message_sv", "details"),
    [
      (RpcError("SIE import not found", "P0002"), "NOT_FOUND", None, {"resource": "sie_import"}),
      (
        RpcError("denied", "42501"),
        "FORBIDDEN",
        "Endast ägare eller administratörer kan ångra en SIE-import.",
        {"required_roles": ["owner", "admin"]},
      ),
      (RpcError("SIE_IMPORT_PERIOD_LOCKED: Lås upp 2026.", "55000"), "SIE_IMPORT_PERIOD_LOCKED", "Lås upp 2026.", None),
      (RpcError("Another run", "55000"), "SIE_IMPORT_ACTION_CONFLICT", None, {"reason": "Another run"}),
      (RpcError("busy", "55P03"), "TRANSIENT_ERROR", None, None),
    ],
  )
  async def test_each_refusal_has_its_answer(
    self, session: AsyncSession, rpcs: dict[str, AsyncMock], refused: RpcError, code: str, message_sv: str | None, details: Any
  ) -> None:
    job = await completed(session)
    rpcs["undo"].side_effect = refused
    outcome = await act(job)
    assert (outcome.ok, outcome.code, outcome.message_sv, outcome.details) == (False, code, message_sv, details)

  async def test_an_unexpected_failure_is_passed_on(self, session: AsyncSession, rpcs: dict[str, AsyncMock]) -> None:
    job = await completed(session)
    rpcs["undo"].side_effect = RpcError("boom", "XX000")
    outcome = await act(job)
    assert (outcome.code, str(outcome.error)) == ("UNKNOWN_ERROR", "boom")

  @pytest.mark.parametrize("named", [True, False])
  async def test_a_live_correction_keeps_the_documented_code_and_names_the_verifikat(
    self, session: AsyncSession, rpcs: dict[str, AsyncMock], monkeypatch: pytest.MonkeyPatch, *, named: bool
  ) -> None:
    corrections = [LiveCorrection(original="D980", correction="D1471")] if named else []
    monkeypatch.setattr(import_jobs, "find_live_corrections", AsyncMock(return_value=corrections))
    job = await completed(session)
    rpcs["undo"].side_effect = RpcError(LIVE, "55000")
    outcome = await act(job)
    assert (outcome.code, outcome.details) == ("SIE_IMPORT_ACTION_CONFLICT", {"reason": LIVE})
    assert outcome.message_sv == (live_correction_sentence(corrections, "undo") if named else None)


class TestDryRun:
  async def test_an_undo_tells_what_it_would_reverse_and_changes_nothing(self, session: AsyncSession, rpcs: dict[str, AsyncMock]) -> None:
    job = await completed(session)
    before = await job_row(job)
    outcome = await act(job, dry_run=True)
    assert outcome.dry_run
    told = ("would_change", "method", "posted_entries_to_reverse", "posted_entries_deleted", "filename", "fiscal_year_start", "current_state")
    assert [outcome.preview[key] for key in told] == [True, "batch_storno", 1, 0, "synthetic.se", "2026-01-01", "completed"]
    assert await job_row(job) == before
    rpcs["undo"].assert_not_awaited()

  async def test_a_lock_refuses_an_undo_and_the_resume_of_one(self, session: AsyncSession, lock: AsyncMock) -> None:
    job = await completed(session)
    lock.return_value = "Räkenskapsåret är låst."
    outcome = await act(job, dry_run=True)
    assert (outcome.code, outcome.message_sv) == ("SIE_IMPORT_PERIOD_LOCKED", "Räkenskapsåret är låst.")
    assert (await act(job, "resume", dry_run=True)).preview["would_change"] is False
    await request_undo(job)
    assert (await act(job, "resume", dry_run=True)).code == "SIE_IMPORT_PERIOD_LOCKED"
    lock.return_value = None
    assert (await act(job, "resume", dry_run=True)).preview["would_change"] is True

  async def test_another_run_must_finish_first_unless_it_replaces_this_import(self, session: AsyncSession) -> None:
    job = await completed(session)
    year = await add_year(job, 2027)
    other = uuid4()
    await session.execute(
      text("""INSERT INTO sie_imports (id, company_id, user_id, filename, file_hash, sie_type, status, fiscal_period_id, job_state, job_phase)
              VALUES (:i, :c, :u, 'other.se', 'other', 4, 'pending', :p, 'queued', 'prepare')"""),
      {"i": other, "c": job.s.company_id, "u": job.s.user_id, "p": year},
    )
    outcome = await act(job, dry_run=True)
    assert (outcome.code, outcome.details) == ("SIE_IMPORT_ACTION_CONFLICT", {"reason": "Another SIE execution must finish before undo."})
    # The exception holds for an undo under way: the other run was not there yet when this one was asked for.
    await session.execute(text("UPDATE sie_imports SET job_state = 'failed' WHERE id = :o"), {"o": other})
    await request_undo(job)
    await session.execute(text("UPDATE sie_imports SET job_state = 'queued', supersedes_import_id = :i WHERE id = :o"), {"i": job.id, "o": other})
    assert (await act(job, dry_run=True)).preview["would_change"] is True

  async def test_an_import_already_undone_changes_nothing(self, session: AsyncSession) -> None:
    job = await completed(session)
    await session.execute(text("UPDATE sie_imports SET job_state = 'undone', job_phase = 'undo' WHERE id = :i"), {"i": job.id})
    preview = (await act(job, dry_run=True)).preview
    assert (preview["would_change"], preview["current_state"]) == (False, "undone")
