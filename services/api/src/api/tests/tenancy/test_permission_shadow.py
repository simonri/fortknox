"""Port of src/lib/permissions/__tests__/shadow.test.ts at the f55bc8614 pin (11 cases, 11 ported).

The TS mocked the writer module (tests/unit/setup.ts) and let after()'s fallback microtask run; here
shadow_writer.insert_shadow_row is replaced on the module and the in-process task runs on the next loop turns (no
JobQueueManager is set, so the shadow takes its scripts-and-tests path). vi.useFakeTimers on Date is the module's _now
moved forward; PERMISSIONS_SHADOW is settings.PERMISSIONS_SHADOW.

Beyond the TS: the write after the response goes to the `permissions.shadow_insert` actor when a JobQueueManager is
set (a request or an actor run), written in process instead when that request or run raises (after() ran on a 500
too), and the writer's row lands in permission_shadow_log as the shadow built it.
"""

import asyncio
from typing import Any
from uuid import UUID

import dramatiq
import pytest
from api.common.db.postgres import create_async_engine as create_engine
from api.companies import jobs
from api.companies.member_permissions import shadow, shadow_writer
from api.companies.member_permissions.doors import DOOR_SPECS, OUTSIDE, DoorClass, DoorSpec
from api.companies.member_permissions.shadow import (
  DEDUPE_WINDOW_MS,
  AgentShadowPrincipal,
  PersonShadowPrincipal,
  ShadowAgentKey,
  ShadowObservation,
  ShadowRequest,
  TodayOutcome,
  reset_permission_shadow_for_tests,
  session_shadow,
  shadow_permission,
  today_from_tool_failure,
)
from api.models.platform import PermissionShadowLog
from api.settings import settings
from api.tests.fixtures.database import get_database_url
from api.worker import JobQueueManager, SQLAlchemyMiddleware
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

COMPANY = "11111111-1111-4111-8111-111111111111"
USER = "22222222-2222-4222-8222-222222222222"
KEY = "33333333-3333-4333-8333-333333333333"
IDENTITY = "44444444-4444-4444-8444-444444444444"
_UNSET: Any = object()


def door(spec: DoorSpec, stageable: bool) -> DoorClass:
  return DoorClass(spec.permission, spec.effect, stageable, spec.or_permission)


BOOK = door(DOOR_SPECS["BOOK"], True)
SETTINGS = door(DOOR_SPECS["SETTINGS"], False)


async def flush() -> None:
  """Let the in-process write task (the TS's after() fallback) and its awaits run."""
  for _ in range(3):
    await asyncio.sleep(0)


def person_obs(**overrides: Any) -> ShadowObservation:
  fields: dict[str, Any] = {
    "door": "session:test.route",
    "method": "POST",
    "door_rule": BOOK,
    "company_id": COMPANY,
    "principal": PersonShadowPrincipal(USER),
    "role": "member",
    "today": TodayOutcome("allow"),
  }
  fields.update(overrides)
  return ShadowObservation(**fields)


def agent_obs(**overrides: Any) -> ShadowObservation:
  fields: dict[str, Any] = {
    "door": "mcp:gnubok_create_voucher",
    "method": None,
    "door_rule": BOOK,
    "company_id": COMPANY,
    "principal": AgentShadowPrincipal(USER, ShadowAgentKey("oauth", ["bookkeeping:write"], KEY, IDENTITY)),
    "role": "owner",
    "today": TodayOutcome("stage"),
  }
  fields.update(overrides)
  return ShadowObservation(**fields)


class Writer:
  """The mocked insert_shadow_row: records its rows; `fail_next` makes the next call raise, as mockRejectedValueOnce."""

  def __init__(self) -> None:
    self.rows: list[dict[str, Any]] = []
    self.fail_next: Exception | None = None

  async def __call__(self, row: dict[str, Any]) -> None:
    self.rows.append(row)
    if self.fail_next is not None:
      failure, self.fail_next = self.fail_next, None
      raise failure


@pytest.fixture
def writer(monkeypatch: pytest.MonkeyPatch) -> Writer:
  reset_permission_shadow_for_tests()
  monkeypatch.setattr(settings, "PERMISSIONS_SHADOW", "")
  recorder = Writer()
  monkeypatch.setattr(shadow_writer, "insert_shadow_row", recorder)
  return recorder


class TestPermissionShadow:
  async def test_writes_nothing_when_decide_agrees_with_today(self, writer: Writer) -> None:
    shadow_permission(person_obs(role="member", today=TodayOutcome("allow")))
    shadow_permission(person_obs(role="viewer", today=TodayOutcome("deny", code="WRITE_REQUIRED", by="gate")))
    # An OAuth key without approve stages, as decide() would have it.
    shadow_permission(agent_obs())
    # A dry run that decide() would stage wrote nothing either way.
    shadow_permission(agent_obs(today=TodayOutcome("allow", dry_run=True)))
    await flush()
    assert writer.rows == []

  async def test_writes_one_row_of_ids_and_codes_for_a_disagreement_after_the_response(self, writer: Writer) -> None:
    # A member passes a gate that decide() would refuse (settings is an owner's or admin's).
    shadow_permission(person_obs(door_rule=SETTINGS, today=TodayOutcome("allow")))
    assert writer.rows == []
    await flush()
    assert writer.rows == [
      {
        "company_id": COMPANY,
        "user_id": USER,
        "agent_identity_id": None,
        "api_key_id": None,
        "principal_kind": "person",
        "door": "session:test.route",
        "method": "POST",
        "today_outcome": "allow",
        "today_code": None,
        "decide_outcome": "deny",
        "decide_reason": "PERMISSION_MISSING",
        "permission": "settings",
        "expected": False,
        "expected_reason": None,
      }
    ]

  async def test_logs_an_agents_disagreement_with_its_key_and_identity(self, writer: Writer) -> None:
    # An OAuth key that committed where decide() would stage.
    shadow_permission(agent_obs(today=TodayOutcome("allow")))
    await flush()
    assert len(writer.rows) == 1
    row = writer.rows[0]
    assert {k: row[k] for k in ("principal_kind", "api_key_id", "agent_identity_id", "today_outcome", "decide_outcome", "decide_reason", "expected")} == {
      "principal_kind": "agent",
      "api_key_id": KEY,
      "agent_identity_id": IDENTITY,
      "today_outcome": "allow",
      "decide_outcome": "stage",
      "decide_reason": "PROPOSE_STAGES",
      "expected": False,
    }

  async def test_marks_the_differences_the_plan_intends_as_expected(self, writer: Writer) -> None:
    # A documented preset exception: require_write refuses a viewer managing their own agent key today, and
    # agents.connect lets them.
    shadow_permission(
      person_obs(
        role="viewer",
        method="PATCH",
        door_rule=door(DOOR_SPECS["CONNECT"], False),
        today=TodayOutcome("deny", code="WRITE_REQUIRED", by="gate"),
        request=ShadowRequest("PATCH", "/api/settings/api-keys/key-1"),
      )
    )
    # An agent never holds settings.
    shadow_permission(
      agent_obs(
        door="v1:settings.update",
        door_rule=SETTINGS,
        principal=AgentShadowPrincipal(USER, ShadowAgentKey("manual", ["companies:write"], KEY, None)),
        today=TodayOutcome("allow"),
      )
    )
    # The gate passed and the handler refused (a colleague's key): the finer check stays.
    shadow_permission(
      person_obs(
        door="session:api_keys.revoke",
        door_rule=door(DOOR_SPECS["CONNECT"], False),
        today=TodayOutcome("deny", code="HANDLER_FORBIDDEN", by="handler"),
      )
    )
    await flush()
    assert [[row["door"], row["expected"], row["expected_reason"]] for row in writer.rows] == [
      ["session:test.route", True, "OWN_AGENT_KEYS"],
      ["v1:settings.update", True, "AGENT_NEVER_HOLDS"],
      ["session:api_keys.revoke", True, "HANDLER_CHECK"],
    ]

  async def test_does_nothing_with_permissions_shadow_off(self, writer: Writer, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "PERMISSIONS_SHADOW", "off")
    calls: list[Any] = []
    real = shadow.decide
    monkeypatch.setattr(shadow, "decide", lambda *a: calls.append(a) or real(*a))
    shadow_permission(person_obs(door_rule=SETTINGS))
    record = session_shadow(door="session:x", method="POST", pathname="/api/settings", company_id=COMPANY, user_id=USER, role="member")
    record(TodayOutcome("allow"))
    await flush()
    assert calls == []
    assert writer.rows == []

  async def test_writes_one_row_per_door_principal_reason_and_outcome_per_window(self, writer: Writer, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1_700_000_000_000.0]
    monkeypatch.setattr(shadow, "_now", lambda: now[0])
    for _ in range(5):
      shadow_permission(person_obs(door_rule=SETTINGS))
    await flush()
    assert len(writer.rows) == 1

    # Another principal is its own row.
    shadow_permission(person_obs(door_rule=SETTINGS, principal=PersonShadowPrincipal(KEY)))
    await flush()
    assert len(writer.rows) == 2

    # After the window the same disagreement is logged again.
    now[0] += DEDUPE_WINDOW_MS + 1
    shadow_permission(person_obs(door_rule=SETTINGS))
    await flush()
    assert len(writer.rows) == 3

  async def test_swallows_every_failure_a_raising_decide_door_thunk_or_writer_never_reaches_the_caller(
    self, writer: Writer, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls: list[Any] = []

    def boom(*args: Any) -> Any:
      calls.append(args)
      raise RuntimeError("boom")

    with monkeypatch.context() as patch:
      patch.setattr(shadow, "decide", boom)
      shadow_permission(person_obs(door_rule=SETTINGS))
      assert len(calls) == 1
    await flush()
    assert writer.rows == []

    def door_boom() -> Any:
      raise RuntimeError("door boom")

    shadow_permission(person_obs(door_rule=door_boom))

    writer.fail_next = RuntimeError("db down")
    shadow_permission(person_obs(door_rule=SETTINGS))
    await flush()
    assert len(writer.rows) == 1

  async def test_skips_doors_no_permission_governs_a_missing_company_and_an_unknown_person_role(self, writer: Writer) -> None:
    shadow_permission(person_obs(door_rule=OUTSIDE["approval"], today=TodayOutcome("deny")))
    shadow_permission(person_obs(door_rule=None, today=TodayOutcome("deny")))
    shadow_permission(person_obs(company_id=None, door_rule=SETTINGS))
    shadow_permission(person_obs(role=None, door_rule=SETTINGS))
    await flush()
    assert writer.rows == []

  async def test_never_reads_the_role_itself_a_request_whose_door_did_not_read_it_is_skipped(self, writer: Writer) -> None:
    shadow_permission(agent_obs(role=None, today=TodayOutcome("deny", code="ROLE_READ_ONLY", by="gate")))
    shadow_permission(agent_obs(role=None, today=TodayOutcome("allow")))
    shadow_permission(agent_obs(role="", today=TodayOutcome("allow")))
    await flush()
    assert writer.rows == []

  async def test_reads_a_tool_failure_as_a_handler_refusal_only_when_its_code_answers_403(self) -> None:
    class CodedError(Exception):
      def __init__(self, code: str) -> None:
        super().__init__("x")
        self.code = code

    assert today_from_tool_failure(CodedError("FORBIDDEN"), True) == TodayOutcome("deny", code="FORBIDDEN", by="handler")
    assert today_from_tool_failure(CodedError("VALIDATION_ERROR"), True) == TodayOutcome("stage")
    assert today_from_tool_failure(Exception("plain"), False) == TodayOutcome("allow")

  async def test_records_a_session_request_once_writes_only_and_only_with_a_known_role(self, writer: Writer) -> None:
    base: dict[str, Any] = {"door": "session:x", "pathname": "/api/settings", "company_id": COMPANY, "user_id": USER}
    record = session_shadow(**base, method="PUT", role="member")
    record(TodayOutcome("allow"))
    record(TodayOutcome("allow"))
    session_shadow(**base, method="GET", role="member")(TodayOutcome("allow"))
    session_shadow(**base, method="PUT", role=None)(TodayOutcome("allow"))
    await flush()
    assert len(writer.rows) == 1
    row = writer.rows[0]
    assert (row["door"], row["method"], row["decide_reason"], row["permission"]) == ("session:x", "PUT", "PERMISSION_MISSING", "settings")


class FakeRedis:
  """The two calls JobQueueManager.flush makes, recorded."""

  def __init__(self) -> None:
    self.pushed: list[str] = []

  async def hset(self, _key: str, mapping: dict[str, Any]) -> None:
    pass

  async def rpush(self, _key: str, *message_ids: str) -> None:
    self.pushed.extend(message_ids)


class TestShadowWriteAfterTheResponse:
  async def test_enqueues_the_shadow_insert_actor_on_the_requests_job_queue(self, writer: Writer, job_queue_manager: Any) -> None:
    shadow_permission(person_obs(door_rule=SETTINGS))
    await flush()
    assert writer.rows == []
    [(actor, args, _kwargs, _delay)] = job_queue_manager._enqueued_jobs
    assert actor == shadow_writer.SHADOW_INSERT_ACTOR
    assert dramatiq.get_broker().get_actor(actor).fn.__name__ == jobs.permissions_shadow_insert.__name__
    assert args[0]["decide_reason"] == "PERMISSION_MISSING"

  async def test_writes_the_row_in_process_when_the_request_raises(self, writer: Writer) -> None:
    with pytest.raises(RuntimeError, match="handler failed"):
      async with JobQueueManager.open(dramatiq.get_broker(), FakeRedis()):  # type: ignore[arg-type]
        shadow_permission(person_obs(door_rule=SETTINGS))
        raise RuntimeError("handler failed")
    await flush()
    assert [row["decide_reason"] for row in writer.rows] == ["PERMISSION_MISSING"]

  async def test_leaves_the_write_to_the_actor_when_the_request_answers(self, writer: Writer) -> None:
    redis = FakeRedis()
    async with JobQueueManager.open(dramatiq.get_broker(), redis):  # type: ignore[arg-type]
      shadow_permission(person_obs(door_rule=SETTINGS))
    await flush()
    assert writer.rows == []
    assert len(redis.pushed) == 1

  async def test_writes_the_row_into_permission_shadow_log(self, session: AsyncSession) -> None:
    row = shadow_writer.ShadowRow(
      company_id=COMPANY,
      user_id=USER,
      agent_identity_id=IDENTITY,
      api_key_id=KEY,
      principal_kind="agent",
      door="mcp:gnubok_create_voucher",
      method=None,
      today_outcome="allow",
      today_code="DRY_RUN",
      decide_outcome="stage",
      decide_reason="PROPOSE_STAGES",
      permission="bookkeeping.write",
      expected=False,
      expected_reason=None,
    )
    await shadow_writer.write_shadow_row(session, row)
    stored = (await session.execute(select(PermissionShadowLog).where(PermissionShadowLog.company_id == UUID(COMPANY)))).scalar_one()
    assert (stored.api_key_id, stored.principal_kind, stored.today_code, stored.decide_reason, stored.expected) == (
      UUID(KEY),
      "agent",
      "DRY_RUN",
      "PROPOSE_STAGES",
      False,
    )


class TestShadowWriterOutsideTheWorker:
  """The in-process write (the on_discard fallback and the no-manager path) runs in the API process, where the Dramatiq
  SQLAlchemy middleware never boots: insert_shadow_row must open a session of its own there and commit the row."""

  async def test_insert_shadow_row_commits_the_row_without_the_worker_middleware(self, worker_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError, match="SQLAlchemy not initialized"):
      SQLAlchemyMiddleware.get_async_session()
    engine = create_engine(
      dsn=get_database_url(worker_id),
      application_name=f"test_{worker_id}_shadow",
      pool_size=settings.DATABASE_POOL_SIZE,
      pool_recycle=settings.DATABASE_POOL_RECYCLE_SECONDS,
    )
    # The module's own engine, pointed at this run's database (the app's DSN names the base database).
    monkeypatch.setattr(shadow_writer, "_own_sessionmaker", None)
    monkeypatch.setattr(shadow_writer, "create_async_engine", lambda _process: engine)
    company = "55555555-5555-4555-8555-555555555555"
    row = shadow_writer.ShadowRow(
      company_id=company,
      user_id=USER,
      agent_identity_id=None,
      api_key_id=None,
      principal_kind="person",
      door="PUT /settings",
      method="PUT",
      today_outcome="deny",
      today_code="FORBIDDEN",
      decide_outcome="allow",
      decide_reason="ROLE_ALLOWS",
      permission="settings.write",
      expected=False,
      expected_reason=None,
    )
    try:
      await shadow_writer.insert_shadow_row(row)
      async with engine.connect() as conn:
        stored = (
          await conn.execute(select(PermissionShadowLog.door, PermissionShadowLog.today_code).where(PermissionShadowLog.company_id == UUID(company)))
        ).all()
      assert [tuple(r) for r in stored] == [("PUT /settings", "FORBIDDEN")]
    finally:
      async with engine.begin() as conn:
        await conn.execute(delete(PermissionShadowLog).where(PermissionShadowLog.company_id == UUID(company)))
      await engine.dispose()
