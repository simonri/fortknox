"""Port of src/lib/cron/__tests__/run-ledger.test.ts against a real cron_runs table.

The TS passed a mocked client; here the ledger client opens the test's session (its writes commit into the test's
rolled-back transaction). Where a case needed the database to refuse or hang, the client is one that does.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import pytest
import pytest_asyncio
from api.events.cron import run_ledger
from api.events.cron.run_ledger import (
  LEDGER_START_WAIT_MS,
  MAX_SUMMARY_BYTES,
  CronRun,
  CronRunFinish,
  CronRunStart,
  finish_cron_run,
  start_cron_run,
  storable_error,
  storable_summary,
)
from api.tests.events.conftest import LogCapture, capture_log
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

START = CronRunStart(path="/api/payments/orders/status/cron", operation="cron.payment_order_status", limit_ms=300_000, request_id="cron_1")
OK = CronRunFinish(status="ok", http_status=200, duration_ms=61_234.6, summary={"checked": 23, "deferred": 0})


class PgError(Exception):
  def __init__(self, sqlstate: str, message: str) -> None:
    super().__init__(message)
    self.sqlstate = sqlstate


class Client:
  """A ledger client over the test's session that records each statement, and can refuse or hang chosen ones."""

  def __init__(self, session: AsyncSession) -> None:
    self.session = session
    self.statements: list[str] = []
    self.refuse: list[tuple[str, Exception]] = []
    self.hang: str | None = None
    self.release = asyncio.Event()
    self.before_insert: Any = None

  def kind(self, statement: str) -> str:
    return statement.strip().split()[0].lower()

  def count(self, kind: str) -> int:
    return sum(1 for s in self.statements if self.kind(s) == kind)

  def __call__(self) -> Any:
    client = self

    class Proxy:
      async def execute(self, statement: Any, params: Any = None) -> Any:
        sql = str(statement)
        client.statements.append(sql)
        if client.hang == client.kind(sql):
          await client.release.wait()
        if client.refuse and client.refuse[0][0] == client.kind(sql):
          raise client.refuse.pop(0)[1]
        if client.before_insert is not None and client.kind(sql) == "insert":
          hook, client.before_insert = client.before_insert, None
          await hook()
        async with client.session.begin_nested():
          return await client.session.execute(statement, params)

      async def commit(self) -> None:
        return None

    @asynccontextmanager
    async def opened() -> AsyncIterator[Any]:
      yield Proxy()

    return opened()


@pytest_asyncio.fixture
async def client(session: AsyncSession) -> Client:
  await session.execute(text("DELETE FROM cron_runs"))
  return Client(session)


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> LogCapture:
  return capture_log(monkeypatch, run_ledger)


async def rows(session: AsyncSession) -> list[Any]:
  return (await session.execute(text("SELECT * FROM cron_runs ORDER BY started_at"))).all()


class TestStartCronRun:
  @pytest.mark.asyncio
  async def test_opens_a_row_under_an_id_made_here_with_the_path_operation_limit_and_request_id(self, session: AsyncSession, client: Client) -> None:
    run = await start_cron_run(START, client)
    assert run is not None
    assert len(run.id) == 36
    assert run.start == START
    [row] = await rows(session)
    assert (str(row.id), row.path, row.operation, row.limit_ms, row.request_id, row.status) == (
      run.id,
      "/api/payments/orders/status/cron",
      "cron.payment_order_status",
      300_000,
      "cron_1",
      "running",
    )

  @pytest.mark.asyncio
  async def test_never_fails_the_job_no_client_a_refused_write_and_a_raising_client_all_answer_none(self, client: Client, log: LogCapture) -> None:
    assert await start_cron_run(START, None) is None
    client.refuse = [("insert", PgError("42501", "permission denied for table cron_runs"))]
    assert await start_cron_run(START, client) is None

    def broken() -> Any:
      raise RuntimeError("socket hang up")

    assert await start_cron_run(START, broken) is None
    assert log.messages("warn") == ["cron run start could not be recorded"] * 2
    for warned in log.at("warn"):
      assert (warned["path"], warned["operation"], warned["limitMs"], warned["requestId"]) == (
        "/api/payments/orders/status/cron",
        "cron.payment_order_status",
        300_000,
        "cron_1",
      )

  @pytest.mark.asyncio
  async def test_the_warning_carries_a_null_limit_for_a_path_with_no_schedule_entry(self, log: LogCapture) -> None:
    # with-cron-context.ts passes limitMs: null for such a path, and the spread of CronRunStart keeps it.
    unscheduled = CronRunStart(path="/api/unscheduled/cron", operation="cron.unscheduled", limit_ms=None, request_id="cron_2")

    def broken() -> Any:
      raise RuntimeError("socket hang up")

    assert await start_cron_run(unscheduled, broken) is None
    [warned] = log.at("warn")
    assert "limitMs" in warned
    assert warned["limitMs"] is None

  @pytest.mark.asyncio
  async def test_waits_a_bounded_time_and_keeps_the_run_when_the_write_has_not_answered(
    self, session: AsyncSession, client: Client, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    assert LEDGER_START_WAIT_MS == 2_000
    monkeypatch.setattr(run_ledger, "LEDGER_START_WAIT_MS", 20)
    client.hang = "insert"
    run = await start_cron_run(START, client)
    assert run is not None and len(run.id) == 36
    # The write was left running, not cancelled: the row still lands.
    client.release.set()
    await run_ledger.drain_in_flight()
    assert [str(row.id) for row in await rows(session)] == [run.id]

  @pytest.mark.asyncio
  async def test_is_off_in_the_test_suite_unless_a_client_is_passed_in(self) -> None:
    assert await start_cron_run(START) is None


async def open_row(session: AsyncSession, run_id: str = "00000000-0000-4000-8000-000000000001", status: str = "running") -> CronRun:
  await session.execute(
    text(
      "INSERT INTO cron_runs (id, path, operation, limit_ms, request_id, status, finished_at) "  # noqa: ISC002
      "VALUES (:id, :path, :op, 300000, 'cron_1', :status, CASE WHEN :status = 'running' THEN NULL ELSE now() END)"
    ),
    {"id": run_id, "path": START.path, "op": START.operation, "status": status},
  )
  return CronRun(id=run_id, start=START)


RUN = CronRun(id="00000000-0000-4000-8000-000000000001", start=START)


class TestFinishCronRun:
  @pytest.mark.asyncio
  @pytest.mark.parametrize("status", ["running", "timed_out"])
  async def test_closes_the_row_with_what_the_run_answered_while_open_or_called_timed_out(self, session: AsyncSession, client: Client, status: str) -> None:
    await open_row(session, status=status)
    await finish_cron_run(RUN, OK, client)
    [row] = await rows(session)
    assert (row.status, row.http_status, row.duration_ms, row.summary, row.error) == ("ok", 200, 61_235, {"checked": 23, "deferred": 0}, None)
    assert isinstance(row.finished_at, datetime)
    assert (client.count("update"), client.count("insert")) == (1, 0)

  @pytest.mark.asyncio
  async def test_writes_the_finished_run_itself_when_its_start_has_not_landed(self, session: AsyncSession, client: Client) -> None:
    await finish_cron_run(RUN, OK, client)
    [row] = await rows(session)
    assert (str(row.id), row.path, row.operation, row.limit_ms, row.request_id, row.status, row.http_status, row.duration_ms) == (
      RUN.id,
      START.path,
      START.operation,
      300_000,
      "cron_1",
      "ok",
      200,
      61_235,
    )
    # Started when the run started, not when it ended.
    assert (row.finished_at - row.started_at).total_seconds() * 1000 == 61_235

  @pytest.mark.asyncio
  async def test_closes_the_open_row_after_all_when_the_start_landed_between_the_close_and_the_insert(self, session: AsyncSession, client: Client) -> None:
    async def start_lands_first() -> None:
      await session.execute(
        text("INSERT INTO cron_runs (id, path, operation, status) VALUES (:id, :path, :op, 'running')"),
        {"id": RUN.id, "path": START.path, "op": START.operation},
      )

    client.before_insert = start_lands_first
    await finish_cron_run(RUN, OK, client)
    assert (client.count("update"), client.count("insert")) == (2, 1)
    [row] = await rows(session)
    assert row.status == "ok"

  @pytest.mark.asyncio
  async def test_tries_a_refused_close_once_more_and_does_not_repeat_one_that_has_not_answered(
    self, session: AsyncSession, client: Client, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await open_row(session)
    client.refuse = [("update", PgError("08006", "connection reset"))]
    await finish_cron_run(RUN, OK, client)
    assert client.count("update") == 2
    assert (await rows(session))[0].status == "ok"

    hanging = Client(session)
    hanging.hang = "update"
    await finish_cron_run(RUN, OK, hanging, 50)
    assert hanging.count("update") == 1
    hanging.release.set()
    await run_ledger.drain_in_flight()

  @pytest.mark.asyncio
  async def test_waits_no_longer_than_it_is_given(self, session: AsyncSession, client: Client) -> None:
    client.hang = "update"
    loop = asyncio.get_running_loop()
    started = loop.time()
    await finish_cron_run(RUN, OK, client, 100)
    assert 0.09 <= loop.time() - started < 1
    client.release.set()
    await run_ledger.drain_in_flight()

  @pytest.mark.asyncio
  async def test_writes_nothing_for_a_run_that_has_no_row(self, client: Client) -> None:
    await finish_cron_run(None, CronRunFinish(status="failed", http_status=500, duration_ms=10), client)
    assert client.statements == []

  @pytest.mark.asyncio
  async def test_never_raises(self) -> None:
    def broken() -> Any:
      raise RuntimeError("socket hang up")

    await finish_cron_run(RUN, CronRunFinish(status="failed", http_status=500, duration_ms=10), broken)


class TestWhatTheLedgerKeeps:
  def test_keeps_a_small_json_summary_and_drops_one_that_is_too_large_or_not_json(self) -> None:
    assert storable_summary({"checked": 3}) == {"checked": 3}
    assert storable_summary(None) is None
    assert storable_summary({"rows": "x" * MAX_SUMMARY_BYTES}) is None
    loop: dict[str, Any] = {}
    loop["self"] = loop
    assert storable_summary(loop) is None

  def test_redacts_a_personnummer_in_the_summary_and_in_the_error_text_like_every_log_line(self) -> None:
    assert "9879" not in json.dumps(storable_summary({"failures": [{"error": "customer 19800101-9879 not found"}]}))
    assert "9879" not in (storable_error(RuntimeError("customer 19800101-9879 not found")) or "")

  def test_keeps_an_error_short_and_names_its_type(self) -> None:
    assert storable_error(TypeError("x is not a function")) == "TypeError: x is not a function"
    assert len(storable_error("y" * 2_000) or "") == 500
    assert storable_error(None) is None
