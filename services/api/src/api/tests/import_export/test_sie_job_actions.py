"""Undo and resume of an SIE import, and the wording of the database's refusals (port of
src/lib/import/__tests__/sie-job-actions.test.ts).

Dropped: "retries once without the actor against a database that predates it (PGRST202)": there is no PostgREST and the
function ships with the code."""

import json
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import structlog
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.journal_rpc import RpcError
from api.common.errors import error_response, get_structured_error
from api.common.user_facing import user_facing_code
from api.sie import service
from api.sie.import_jobs import SIEImportNotFoundError, job_database_error, request_sie_job_action, sie_undo_commit_actor
from api.tests.bookkeeping.sie_jobs import SieJob
from api.tests.import_export.sie_job_kit import finish_one, job_row, started_job
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

LOCKED = (
  "Bokföringen är låst t.o.m. 2025-12-31, och ångringen bokför storno med de importerade verifikationernas datum, "
  + "2024-03-04 till 2024-12-31. Lås upp till och med 2024-03-04 först: sätt Bokföring låst t.o.m. till 2024-03-03 "
  + "eller tidigare, eller töm fältet, under Inställningar > Bokföring och försök igen. Lås bokföringen igen när ångringen är klar."
)
UNFINISHED = (
  "En annan SIE-import för företaget är inte klar än. Vänta tills den är klar, eller öppna den under "
  + "Bokföring > Importera/Exportera > Importhistorik och tryck Fortsätt eller Ångra import. Starta sedan den här importen igen."
)
ACTIONS = pytest.mark.parametrize("action", ["undo", "resume"])

type Rpcs = dict[str, AsyncMock]


def answered(error: BaseException) -> tuple[int, dict[str, Any]]:
  response = error_response(error, structlog.get_logger(), request_id="req-1")
  return response.status_code, json.loads(bytes(response.body))["error"]


@pytest.mark.asyncio
class TestAction:
  @pytest.fixture
  def rpcs(self, monkeypatch: pytest.MonkeyPatch) -> Rpcs:
    """The two RPCs, watched: they still run."""
    names = {"undo": "request_sie_import_undo", "resume": "resume_sie_import_job"}
    mocks = {action: AsyncMock(wraps=getattr(service, name)) for action, name in names.items()}
    for action, name in names.items():
      monkeypatch.setattr(service, name, mocks[action])
    return mocks

  @staticmethod
  async def act(job: SieJob, action: Any, import_id: Any = None) -> dict[str, Any]:
    return await request_sie_job_action(job.session, job.s.company_id, job.s.user_id, str(import_id or job.id), action)

  @ACTIONS
  async def test_a_legacy_import_is_refused_before_any_change(self, session: AsyncSession, rpcs: Rpcs, action: str) -> None:
    job = await started_job(session)
    legacy = uuid4()
    await session.execute(
      text("INSERT INTO sie_imports (id, company_id, user_id, filename, file_hash, sie_type, status) VALUES (:i, :c, :u, 'old.se', 'h', 4, 'completed')"),
      {"i": legacy, "c": job.s.company_id, "u": job.s.user_id},
    )
    with pytest.raises(Exception) as refused:
      await self.act(job, action, legacy)
    told = get_structured_error(refused.value)
    assert (told.code, told.retryable, told.remediation["tool"]) == ("SIE_IMPORT_LEGACY_REVIEW_REQUIRED", False, "gnubok_sie_import_status")
    rpcs[action].assert_not_awaited()

  @ACTIONS
  async def test_a_tracked_import_goes_to_its_rpc(self, session: AsyncSession, rpcs: Rpcs, action: str) -> None:
    job = await started_job(session)
    await finish_one(job)
    assert (await self.act(job, action))["job_state"] == {"undo": "undoing", "resume": "completed"}[action]
    rpcs[action].assert_awaited_once()

  async def test_a_missing_import_is_not_found(self, session: AsyncSession, rpcs: Rpcs) -> None:
    job = await started_job(session)
    with pytest.raises(SIEImportNotFoundError) as refused:
      await self.act(job, "undo", uuid4())
    assert refused.value.code == "NOT_FOUND"
    rpcs["undo"].assert_not_awaited()

  async def test_a_failed_lookup_is_not_taken_for_a_missing_import(self, session: AsyncSession, rpcs: Rpcs) -> None:
    job = await started_job(session)
    await session.execute(text("ALTER TABLE sie_imports RENAME TO sie_imports_hidden"))
    with pytest.raises(DBAPIError, match="does not exist"):
      await self.act(job, "undo")
    rpcs["undo"].assert_not_awaited()

  @ACTIONS
  async def test_a_locked_period_answers_409_with_the_databases_own_sentence(self, session: AsyncSession, rpcs: Rpcs, action: str) -> None:
    """crm#1022: the sentence has to reach the reader whole, not as "En konflikt uppstod"."""
    job = await started_job(session)
    rpcs[action].side_effect = RpcError(f"SIE_IMPORT_PERIOD_LOCKED: {LOCKED}", "55000")
    with pytest.raises(Exception) as refused:
      await self.act(job, action)
    status, body = answered(refused.value)
    assert (status, body["code"], body["message"]) == (409, "SIE_IMPORT_PERIOD_LOCKED", LOCKED)
    told = get_structured_error(refused.value)
    assert (told.message_sv, told.retryable, told.remediation["tool"]) == (LOCKED, False, "gnubok_update_bookkeeping_lock")

  async def test_another_refusal_keeps_its_message(self, session: AsyncSession, rpcs: Rpcs) -> None:
    job = await started_job(session)
    rpcs["undo"].side_effect = RpcError("period is locked", "P0001")
    with pytest.raises(Exception, match="period is locked"):
      await self.act(job, "undo")
    rpcs["undo"].assert_awaited_once()

  async def test_an_undo_records_who_asked_and_a_resume_nothing(self, session: AsyncSession, rpcs: Rpcs) -> None:
    job = await started_job(session)
    await finish_one(job)

    def acting(action: str) -> Callable[[], Awaitable[Any]]:
      return lambda: self.act(job, action)

    await run_with_actor(CommitActor("mcp_oauth", "Claude"), acting("undo"))
    row = await job_row(job)
    assert (row["undo_actor_type"], row["undo_actor_label"]) == ("mcp_oauth", "SIE undo: Claude")
    await run_with_actor(CommitActor("api_key", "Byrånyckel"), acting("resume"))
    assert len(rpcs["resume"].await_args_list[0].args) == 4
    row = await job_row(job)
    assert (row["undo_actor_type"], row["undo_actor_label"]) == ("mcp_oauth", "SIE undo: Claude")


def test_the_undo_actor_keeps_its_credentials_name() -> None:
  assert sie_undo_commit_actor(CommitActor("api_key", "Byrånyckel")) == ("api_key", "SIE undo: Byrånyckel")
  assert sie_undo_commit_actor(CommitActor("user")) == ("user", "SIE undo")
  assert sie_undo_commit_actor(None) == (None, None)


class TestRefusals:
  @pytest.mark.parametrize(
    ("code", "sentence"),
    [
      ("SIE_IMPORT_PERIOD_LOCKED", LOCKED),
      # crm#1272: a hand-booked IB in the target year.
      ("SIE_IMPORT_PERIOD_HAS_OPENING_BALANCE", "Räkenskapsåret 2026-01-01 till 2026-12-31 har redan en bokförd ingående balans."),
    ],
  )
  def test_a_sentence_the_database_wrote_loses_its_prefix(self, code: str, sentence: str) -> None:
    error = job_database_error(f"{code}: {sentence}", "55000")
    assert (error.code, error.pg_code, str(error), user_facing_code(error)) == (code, "55000", sentence, code)

  def test_an_existing_import_keeps_its_own_code(self) -> None:
    error = job_database_error("Existing SIE import requires reviewed replacement or reconciliation", "55000")
    assert (error.code, user_facing_code(error)) == ("SIE_IMPORT_PERIOD_ALREADY_IMPORTED", None)

  # replace_sie_import_job says "first": the import to replace is the unfinished one.
  @pytest.mark.parametrize("message", ["SIE import is unfinished: resume or undo it", "SIE import is unfinished: resume or undo it first"])
  def test_another_unfinished_import_says_to_wait_resume_or_undo_it(self, message: str) -> None:
    error = job_database_error(message, "55000")
    assert (error.code, error.pg_code) == ("SIE_IMPORT_UNFINISHED", "55000")
    status, body = answered(error)
    assert (status, body["code"], body["message"]) == (409, "SIE_IMPORT_UNFINISHED", UNFINISHED)

  @pytest.mark.parametrize(
    "message",
    [
      # The same opening words from the period hold and the IB review, which have their own answers elsewhere.
      "SIE import is unfinished: resume or undo it before closing",
      "SIE import is unfinished: review after it completes",
      "Another SIE execution must finish before undo",
    ],
  )
  def test_every_other_55000_is_a_conflict(self, message: str) -> None:
    error = job_database_error(message, "55000")
    assert (error.code, user_facing_code(error)) == ("CONFLICT", None)
