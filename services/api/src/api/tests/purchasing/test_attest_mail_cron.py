"""Port of src/app/api/supplier-invoices/attest-mail/__tests__/cron-routes.test.ts (6): the batched attest mail's two
jobs, now the `supplier_invoices.attest_mail` and `supplier_invoices.attest_mail_follow_up` actors. The two cron secret
cases have no counterpart (PLAN 4.5: crons are actors, there is no request to authenticate); theirs assert the actors
are scheduled and take no request. The runs and the stuck-approval sweep are mocked, as the TS mocked them."""

from typing import Any

import pytest
from api.agent import service as agent_service
from api.common.cron_context import CronContext
from api.supplier_invoices import attest_mail_run, jobs
from api.worker import scheduler_middleware
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

pytestmark = pytest.mark.asyncio

SUMMARY = {"skipped": None, "queued": 3, "companies": 1, "invoices_asked": 3, "request_mails_sent": 1, "blocked_notices_sent": 0, "failed_companies": 0}
FOLLOW_UPS = {"skipped": None, "waiting": 0, "reminder_mails_sent": 0, "overdue_notices_sent": 0, "blocked_notices_sent": 0, "failed_companies": 0}


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
  calls: list[tuple[str, Any]] = []

  async def requests(session: AsyncSession, _log: Any) -> dict[str, Any]:
    calls.append(("requests", session))
    return dict(SUMMARY)

  async def follow_ups(session: AsyncSession, _log: Any) -> dict[str, Any]:
    calls.append(("follow_ups", session))
    return dict(FOLLOW_UPS)

  async def sweep(_session: AsyncSession, **options: Any) -> dict[str, int]:
    calls.append(("sweep", options["failure_level"]))
    return {"scanned": 1, "committed": 0, "unknown": 1, "skipped": 0}

  monkeypatch.setattr(attest_mail_run, "run_attest_request_round", requests)
  monkeypatch.setattr(attest_mail_run, "run_attest_follow_ups", follow_ups)
  monkeypatch.setattr(agent_service, "recover_stuck_committing_operations", sweep)
  return calls


def ctx() -> CronContext:
  return CronContext(request_id="cron_test", log=get_logger("test"))


@pytest.mark.parametrize(
  ("name", "actor"),
  [
    ("supplier_invoices.attest_mail", jobs.supplier_invoices_attest_mail),
    ("supplier_invoices.attest_mail_follow_up", jobs.supplier_invoices_attest_mail_follow_up),
  ],
)
async def test_the_cron_is_an_actor_on_its_schedule_with_no_request_to_authenticate(name: str, actor: Any) -> None:
  names = [f.__self__.actor_name for f, _ in scheduler_middleware.cron_triggers]
  assert names.count(name) == 1
  assert actor.__wrapped__.__code__.co_argcount == 0


async def test_runs_the_request_round_and_the_stuck_approval_sweep_after_it(session: AsyncSession, calls: list[tuple[str, Any]]) -> None:
  result = await jobs.run_attest_mail(session, ctx())
  assert result == {**SUMMARY, "stuck_operations": {"scanned": 1, "committed": 0, "unknown": 1, "skipped": 0}}
  # Every 5 minutes: a row that keeps failing is a warning here, an error in the nightly sweep.
  assert calls == [("requests", session), ("sweep", "warn")]


async def test_still_answers_the_round_when_the_sweep_fails(session: AsyncSession, calls: list[tuple[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
  async def broken(*_args: Any, **_options: Any) -> None:
    raise RuntimeError("listing broke")

  monkeypatch.setattr(agent_service, "recover_stuck_committing_operations", broken)
  assert await jobs.run_attest_mail(session, ctx()) == {**SUMMARY, "stuck_operations": {"error": "recovery_sweep_failed"}}


async def test_starts_no_sweep_when_the_round_used_the_run_up(session: AsyncSession, calls: list[tuple[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
  reads = iter([0.0, 250_000.0])
  monkeypatch.setattr(jobs, "_now_ms", lambda: next(reads))
  assert await jobs.run_attest_mail(session, ctx()) == {**SUMMARY, "stuck_operations": {"skipped": "out_of_time"}}
  assert calls == [("requests", session)]


async def test_runs_the_follow_ups_and_answers_their_summary(session: AsyncSession, calls: list[tuple[str, Any]]) -> None:
  assert await jobs.run_attest_mail_follow_up(session, ctx()) == FOLLOW_UPS
  assert calls == [("follow_ups", session)]
