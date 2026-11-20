"""Port of src/app/api/receipt-hunt/cron/__tests__/route.test.ts (5): the nightly receipt hunt, now the
`expenses.receipt_hunt` actor (jobs.run_receipt_hunt).

The shell around the hunt: authorization, the allowlist kill-switch, aggregation and per-company isolation. The cron
secret case has no Fortknox counterpart (PLAN 4.5: there is no request to authenticate); its counterpart asserts the
actor is scheduled and takes no request, and that it touches no database before the allowlist says to. hunt_company
is faked as the TS faked huntCompany; resolve_allowlist stays real.
"""

from typing import Any
from uuid import uuid4

import pytest
from api.common.cron_context import CronContext
from api.expenses import jobs
from api.expenses.receipt_hunt import hunt
from api.settings import settings
from api.worker import scheduler_middleware
from structlog import get_logger

pytestmark = pytest.mark.asyncio

CO_1 = str(uuid4())
CO_2 = str(uuid4())


def ctx() -> CronContext:
  return CronContext(request_id="cron_test", log=get_logger("test"))


class Sessions:
  """AsyncSessionMaker as the TS's createServiceClient mock: counts the sessions opened."""

  def __init__(self) -> None:
    self.opened = 0

  def __call__(self) -> Any:
    sessions = self

    class _Session:
      async def __aenter__(self) -> "_Session":
        sessions.opened += 1
        return self

      async def __aexit__(self, *exc: Any) -> None:
        return None

      async def execute(self, *args: Any, **kwargs: Any) -> None:
        return None

      async def commit(self) -> None:
        return None

    return _Session()


@pytest.fixture
def sessions(monkeypatch: pytest.MonkeyPatch) -> Sessions:
  s = Sessions()
  monkeypatch.setattr(jobs, "AsyncSessionMaker", s)

  async def set_session_context(*args: Any) -> None:
    return None

  monkeypatch.setattr(jobs, "set_session_context", set_session_context)
  return s


@pytest.fixture
def hunt_calls(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  calls: list[Any] = []
  answers: list[Any] = []

  async def hunt_company(session: Any, company_id: str, run_id: str, *rest: Any) -> Any:
    calls.append((company_id, run_id))
    answer = answers.pop(0)
    if isinstance(answer, BaseException):
      raise answer
    return answer

  monkeypatch.setattr(hunt, "hunt_company", hunt_company)
  calls.append(answers)  # the queue rides at index 0
  return calls


async def test_the_cron_is_an_actor_on_its_schedule_with_no_request_to_authenticate(sessions: Sessions, monkeypatch: pytest.MonkeyPatch) -> None:
  # The TS's 401 for a rejected cron secret: there is no secret and no request, the scheduler fires the actor.
  names = [f.__self__.actor_name for f, _ in scheduler_middleware.cron_triggers]
  assert names.count("expenses.receipt_hunt") == 1
  assert jobs.expenses_receipt_hunt.__wrapped__.__code__.co_argcount == 0
  assert sessions.opened == 0


async def test_hunts_nobody_when_the_allowlist_is_unset(sessions: Sessions, hunt_calls: list[Any], monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "RECEIPT_HUNT_COMPANY_IDS", "")
  body = await jobs.run_receipt_hunt(ctx())
  assert {k: body[k] for k in ("success", "skipped", "total")} == {"success": True, "skipped": True, "total": 0}
  assert hunt_calls[1:] == []
  # Fail-safe matters more than the response shape: an empty variable is never "every company".
  assert sessions.opened == 0


async def test_hunts_nobody_when_the_allowlist_is_blank_or_comma_only(sessions: Sessions, hunt_calls: list[Any], monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "RECEIPT_HUNT_COMPANY_IDS", " , ,, ")
  body = await jobs.run_receipt_hunt(ctx())
  assert body["skipped"] is True
  assert hunt_calls[1:] == []


async def test_runs_each_allowlisted_company_and_aggregates_what_was_proposed(
  sessions: Sessions, hunt_calls: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setattr(settings, "RECEIPT_HUNT_COMPANY_IDS", f"{CO_1}, {CO_2}")
  hunt_calls[0].extend(
    [
      {"companyId": CO_1, "candidates": 9, "poolSize": 4, "proposed": 3},
      {"companyId": CO_2, "candidates": 2, "poolSize": 0, "proposed": 0},
    ]
  )
  body = await jobs.run_receipt_hunt(ctx())
  calls = hunt_calls[1:]
  assert len(calls) == 2
  assert {k: body[k] for k in ("success", "total", "succeeded", "failed", "proposed")} == {
    "success": True,
    "total": 2,
    "succeeded": 2,
    "failed": 0,
    "proposed": 3,
  }
  assert len(body["results"]) == 2
  # Every proposal from one night shares a run id so the run can be read back.
  assert isinstance(body["runId"], str)
  assert calls[0] == (CO_1, body["runId"])


async def test_lets_one_company_fail_without_stopping_the_rest(sessions: Sessions, hunt_calls: list[Any], monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "RECEIPT_HUNT_COMPANY_IDS", f"{CO_1},{CO_2}")
  hunt_calls[0].extend([RuntimeError("boom"), {"companyId": CO_2, "candidates": 5, "poolSize": 2, "proposed": 1}])
  body = await jobs.run_receipt_hunt(ctx())
  assert {k: body[k] for k in ("success", "total", "succeeded", "failed", "proposed")} == {
    "success": True,
    "total": 2,
    "succeeded": 1,
    "failed": 1,
    "proposed": 1,
  }
  assert len(body["failures"]) == 1
