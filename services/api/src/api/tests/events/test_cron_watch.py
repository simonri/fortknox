"""Port of src/lib/cron/__tests__/watch.test.ts against a real cron_runs table.

The TS held the ledger in memory and applied each step's filters; here every test states what is in cron_runs (rows named
by a label, stored under a uuid) and reads what the watch made of it. The two RPCs are answered as the TS mocked them
(`latest`, `pg_cron`); their SQL ports are tested on their own at the end. A failing write is injected by wrapping the
repository function that makes it.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.common.logger import LogRecord, create_test_logger
from api.events.cron import repository, watch
from api.events.cron.repository import PgCronFailure, ProblemRow
from api.events.cron.schedule import SCHEDULED_JOBS
from api.events.cron.scheduled_jobs import ScheduledJob
from api.events.cron.watch import (
  ID_CHUNK,
  QUIET_HOURS,
  RETENTION_DAYS,
  JobProblems,
  digest_line,
  get_ops_alert_recipients,
  killed_after_ms,
  schedule_verdicts,
  watch_cron_runs,
)
from api.mailer.service import SendEmailOptions, SendEmailResult
from api.settings import settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 11, 12, 8, 0, tzinfo=UTC)
MINUTE = 60_000
HOUR = 60 * MINUTE
DAY = 24 * HOUR
PAYMENTS = "/api/payments/orders/status/cron"


def ago(ms: float) -> datetime:
  return NOW - timedelta(milliseconds=ms)


class Mailer:
  def __init__(self) -> None:
    self.sent: list[SendEmailOptions] = []
    self.configured: Callable[[], bool] = lambda: True
    self.results: list[Any] = []

  async def send_email(self, options: SendEmailOptions) -> SendEmailResult:
    self.sent.append(options)
    if self.results:
      result = self.results.pop(0)
      if isinstance(result, Exception):
        raise result
      return result
    return SendEmailResult(success=True)

  def is_configured(self) -> bool:
    return self.configured()


class World:
  def __init__(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session = session
    self.monkeypatch = monkeypatch
    self.ids: dict[str, UUID] = {}
    self.records: list[LogRecord] = []
    self.log = create_test_logger("cron/watch", self.records)
    # Every scheduled job ran a minute ago unless a test says otherwise.
    self.latest: list[tuple[str, datetime]] | None = [(job.path, ago(MINUTE)) for job in SCHEDULED_JOBS]
    self.pg_cron: list[PgCronFailure] = []
    self.latest_calls: list[list[str]] = []
    self.longest_id_list = 0
    self.self_hosted = False
    self.mailer = Mailer()
    monkeypatch.setattr(watch, "get_email_service", lambda: self.mailer)
    monkeypatch.setattr(watch.public_flags, "is_self_hosted", lambda: self.self_hosted)
    monkeypatch.setattr(settings, "OPS_ALERT_RECIPIENTS", "ops@example.test")
    monkeypatch.setattr(settings, "PEPPOL_ALERT_RECIPIENTS", "")
    monkeypatch.setattr(settings, "SUPPORT_RECIPIENT_EMAIL", "")

    async def latest(session: AsyncSession, paths: list[str]) -> list[tuple[str, datetime]]:
      self.latest_calls.append(list(paths))
      if self.latest is None:
        raise RuntimeError("function does not exist")
      return self.latest

    async def pg_cron(session: AsyncSession, since: datetime) -> list[PgCronFailure]:
      return self.pg_cron

    monkeypatch.setattr(repository, "cron_latest_runs", latest)
    monkeypatch.setattr(repository, "failed_pg_cron_runs", pg_cron)
    for name in ("close_killed", "stamp_unclaimed", "release_claims"):
      monkeypatch.setattr(repository, name, self._measure(getattr(repository, name)))

  def _measure(self, fn: Any) -> Any:
    async def measured(session: AsyncSession, ids: list[str], *args: Any) -> Any:
      self.longest_id_list = max(self.longest_id_list, len(ids))
      return await fn(session, ids, *args)

    return measured

  def wrap(self, name: str, wrapper: Callable[[Any], Any]) -> None:
    self.monkeypatch.setattr(repository, name, wrapper(getattr(repository, name)))

  async def run(self, label: str, **over: Any) -> None:
    row: dict[str, Any] = {
      "path": PAYMENTS,
      "operation": "cron.payment_order_status",
      "status": "ok",
      "started_at": ago(5 * MINUTE),
      "finished_at": ago(4 * MINUTE),
      "duration_ms": 60_000,
      "limit_ms": 300_000,
      "http_status": 200,
      "error": None,
      "alerted_at": None,
    } | over
    if row["status"] == "running" and "finished_at" not in over:
      row["finished_at"] = None
    self.ids[label] = uuid4()
    await self.session.execute(
      text(
        "INSERT INTO cron_runs (id, path, operation, status, started_at, finished_at, duration_ms, limit_ms, http_status, error, alerted_at) "  # noqa: ISC002
        "VALUES (:id, :path, :operation, :status, :started_at, :finished_at, :duration_ms, :limit_ms, :http_status, :error, :alerted_at)"
      ),
      {"id": self.ids[label], **row},
    )

  async def rows(self) -> list[Any]:
    return (await self.session.execute(text("SELECT * FROM cron_runs ORDER BY started_at, id"))).all()

  async def row(self, label: str) -> Any:
    return (await self.session.execute(text("SELECT * FROM cron_runs WHERE id = :id"), {"id": self.ids[label]})).one()

  async def statuses(self, *labels: str) -> list[str]:
    return [(await self.row(label)).status for label in labels]

  async def watch(self) -> dict[str, Any]:
    return (await watch_cron_runs(self.session, self.log, NOW)).to_dict()

  def errors(self) -> list[LogRecord]:
    return [r for r in self.records if r["level"] == "error"]

  def error_messages(self) -> list[str]:
    return [r["msg"] for r in self.errors()]


@pytest_asyncio.fixture
async def world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> World:
  await session.execute(text("DELETE FROM cron_runs"))
  return World(session, monkeypatch)


def subset(result: dict[str, Any], **expected: Any) -> bool:
  return {k: result[k] for k in expected} == expected


class TestARunThatWasKilled:
  @pytest.mark.asyncio
  async def test_closes_a_run_still_open_a_minute_past_its_limit_as_timed_out_and_reports_it(self, world: World) -> None:
    await world.run("killed", status="running", started_at=ago(7 * MINUTE), duration_ms=None, http_status=None)

    result = await world.watch()

    assert subset(result, timedOut=1, reportedJobs=1, reportedRuns=1, mailed=True, errors=0)
    row = await world.row("killed")
    assert (row.status, row.finished_at, row.alerted_at) == ("timed_out", NOW, NOW)
    [mail] = world.mailer.sent
    assert mail.to == ["ops@example.test"]
    assert "1 jobb har problem" in mail.subject
    assert mail.text is not None and f"{PAYMENTS} | 1 körning avbröts vid tidsgränsen (300 s)" in mail.text
    [failing] = [r for r in world.errors() if r["msg"] == "scheduled job failing"]
    assert (failing["alert"], failing["path"], failing["statuses"]) == (True, PAYMENTS, ["timed_out"])

  @pytest.mark.asyncio
  async def test_leaves_a_run_inside_its_limit_and_one_just_past_it_open(self, world: World) -> None:
    await world.run("young", status="running", started_at=ago(4 * MINUTE))
    await world.run("grace", status="running", started_at=ago(5 * MINUTE + 30_000))
    await world.run("long", status="running", started_at=ago(12 * MINUTE), limit_ms=800_000)

    assert subset(await world.watch(), timedOut=0, reportedJobs=0)
    assert await world.statuses("young", "grace", "long") == ["running", "running", "running"]
    assert world.mailer.sent == []

  @pytest.mark.asyncio
  async def test_gives_a_row_without_a_limit_the_longest_limit_in_the_app_before_calling_it_killed(self, world: World) -> None:
    await world.run("a", status="running", started_at=ago(14 * MINUTE), limit_ms=None)
    await world.run("b", status="running", started_at=ago(17 * MINUTE), limit_ms=None)

    assert subset(await world.watch(), timedOut=1)
    assert await world.statuses("a", "b") == ["running", "timed_out"]

  @pytest.mark.asyncio
  async def test_closes_many_killed_runs_a_hundred_ids_at_a_time(self, world: World) -> None:
    for i in range(150):
      await world.run(f"k{i}", status="running", started_at=ago(10 * MINUTE + i * 1000))

    assert subset(await world.watch(), timedOut=150)
    assert all(row.status == "timed_out" for row in await world.rows())
    assert world.longest_id_list == ID_CHUNK

  @pytest.mark.asyncio
  async def test_on_a_self_hosted_server_waits_six_hours_before_calling_a_run_dead(self, world: World) -> None:
    world.self_hosted = True
    await world.run("slow", status="running", started_at=ago(40 * MINUTE))
    await world.run("dead", status="running", started_at=ago(7 * HOUR))

    assert subset(await world.watch(), timedOut=1)
    assert await world.statuses("slow", "dead") == ["running", "timed_out"]
    assert killed_after_ms(300_000, True) == 6 * HOUR
    assert killed_after_ms(300_000, False) == 301_000 + 59_000


class TestAJobThatFailed:
  @pytest.mark.asyncio
  async def test_reports_each_failing_job_once_with_its_count_span_status_and_newest_error(self, world: World) -> None:
    await world.run("f1", status="failed", started_at=ago(50 * MINUTE), http_status=500, error="Error: register_repair_progress write failed")
    await world.run("f2", status="failed", started_at=ago(20 * MINUTE), http_status=503, error="Error: canceling statement due to statement timeout")
    await world.run("ok")

    assert subset(await world.watch(), reportedJobs=1, reportedRuns=2, mailed=True)
    assert world.mailer.sent[0].text is not None
    assert (
      "2 körningar misslyckades | 2026-11-12 07:10 till 2026-11-12 07:40 UTC | HTTP 503 | Error: canceling statement due to statement timeout"
      in world.mailer.sent[0].text
    )
    assert [(await world.row(label)).alerted_at is not None for label in ("f1", "f2", "ok")] == [True, True, False]

    world.mailer.sent.clear()
    assert subset(await world.watch(), reportedJobs=0, reportedRuns=0, mailed=False)
    assert world.mailer.sent == []

  @pytest.mark.asyncio
  async def test_does_not_mail_again_about_a_job_reported_within_the_quiet_window(self, world: World) -> None:
    reported_at = ago(3 * HOUR)
    await world.run("old", status="failed", started_at=ago(3 * HOUR), alerted_at=reported_at)
    await world.run("new", status="failed", started_at=ago(10 * MINUTE))

    assert subset(await world.watch(), reportedJobs=0, quietJobs=1, mailed=False)
    # Stamped with the time of the report, not of this pass: the window is not moved.
    assert (await world.row("new")).alerted_at == reported_at
    assert world.mailer.sent == []
    # Nothing is left in the queue for the next pass.
    assert subset(await world.watch(), quietJobs=0, reportedJobs=0)

  @pytest.mark.asyncio
  async def test_reports_a_new_kind_of_problem_at_once(self, world: World) -> None:
    await world.run("old", status="failed", started_at=ago(2 * HOUR), alerted_at=ago(2 * HOUR))
    await world.run("again", status="failed", started_at=ago(30 * MINUTE))
    await world.run("killed", status="running", started_at=ago(10 * MINUTE))

    assert subset(await world.watch(), timedOut=1, reportedJobs=1, reportedRuns=1, quietJobs=1, mailed=True)
    mail_text = world.mailer.sent[0].text or ""
    assert f"{PAYMENTS} | 1 körning avbröts vid tidsgränsen" in mail_text
    assert "misslyckades" not in mail_text
    # The repeated failure is covered by its earlier report.
    assert (await world.row("again")).alerted_at == ago(2 * HOUR)

  @pytest.mark.asyncio
  async def test_reports_a_job_again_at_its_first_failure_after_the_quiet_window(self, world: World) -> None:
    await world.run("old", status="failed", started_at=ago(7 * HOUR), alerted_at=ago(QUIET_HOURS * HOUR + MINUTE))
    await world.run("new", status="failed", started_at=ago(10 * MINUTE))
    assert subset(await world.watch(), reportedJobs=1, reportedRuns=1, quietJobs=0, mailed=True)

  @pytest.mark.asyncio
  async def test_reads_another_jobs_first_failure_however_many_failures_a_quiet_job_piles_up(self, world: World) -> None:
    noisy = "/api/webhooks/dispatch/cron"
    await world.run("reported", path=noisy, status="failed", started_at=ago(5 * HOUR), alerted_at=ago(5 * HOUR))
    await world.session.execute(
      text(
        """
        INSERT INTO cron_runs (path, operation, status, started_at, finished_at, limit_ms, http_status)
        SELECT :path, 'x', 'failed', t, t, 300000, 200
          FROM (SELECT CAST(:start AS timestamptz) + make_interval(secs => i) AS t FROM generate_series(0, 619) AS i) s
        """
      ),
      {"path": noisy, "start": ago(4 * HOUR)},
    )
    await world.run("first", status="failed", started_at=ago(5 * MINUTE), error="Error: new")

    # The first pass drains the quiet job's oldest 500 without a mail.
    assert subset(await world.watch(), quietJobs=1, reportedJobs=0, mailed=False)
    # The second reaches the other job's failure and mails it.
    assert subset(await world.watch(), reportedJobs=1, reportedRuns=1, mailed=True)
    assert f"{PAYMENTS} | 1 körning misslyckades" in (world.mailer.sent[0].text or "")
    assert [row for row in await world.rows() if row.alerted_at is None] == []
    assert world.longest_id_list == ID_CHUNK

  @pytest.mark.asyncio
  async def test_releases_its_claims_when_the_digest_could_not_be_sent(self, world: World) -> None:
    await world.run("f1", status="failed")
    world.mailer.results = [SendEmailResult(success=False, error="rate limited")]

    assert subset(await world.watch(), reportedJobs=0, reportedRuns=0, mailed=False, errors=1)
    assert (await world.row("f1")).alerted_at is None
    [sent_failed] = [r for r in world.errors() if r["msg"] == "cron watch digest could not be sent"]
    assert (sent_failed["alert"], sent_failed["reason"]) == (True, "rate limited")

    assert subset(await world.watch(), reportedJobs=1, mailed=True)

  @pytest.mark.asyncio
  async def test_says_so_when_a_failed_digests_claims_could_not_be_released_either(self, world: World) -> None:
    await world.run("f1", status="failed")
    world.mailer.results = [RuntimeError("smtp down")]

    def broken(fn: Any) -> Any:
      async def release(session: AsyncSession, ids: list[str]) -> None:
        raise RuntimeError("connection reset")

      return release

    world.wrap("release_claims", broken)

    assert subset(await world.watch(), mailed=False, errors=1, reportedJobs=1)
    [released] = [r for r in world.errors() if r["msg"] == "cron watch claims could not be released"]
    assert (released["alert"], released["reason"]) == (True, "connection reset")
    assert "scheduled job failing" in world.error_messages()

  @pytest.mark.asyncio
  async def test_gives_back_what_a_claim_took_when_it_fails_half_way(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    for i in range(150):
      await world.run(f"f{i}", status="failed", started_at=ago(50 * MINUTE - i * 1000))
    claims = [0]
    stamp = repository.stamp_unclaimed

    async def second_fails(session: AsyncSession, ids: list[str], at: datetime) -> list[str]:
      if at == NOW:
        claims[0] += 1
        if claims[0] == 2:
          raise RuntimeError("canceling statement due to statement timeout")
      return await stamp(session, ids, at)

    monkeypatch.setattr(repository, "stamp_unclaimed", second_fails)

    assert subset(await world.watch(), reportedJobs=0, mailed=False, errors=1)
    assert world.mailer.sent == []
    assert [row for row in await world.rows() if row.alerted_at is not None] == []
    [failed] = [r for r in world.errors() if r["msg"] == "cron watch: reporting failed"]
    assert (failed["alert"], failed["reason"]) == (True, "canceling statement due to statement timeout")

    # The next pass reports the lot.
    monkeypatch.setattr(repository, "stamp_unclaimed", stamp)
    assert subset(await world.watch(), reportedJobs=1, reportedRuns=150, mailed=True)

  @pytest.mark.asyncio
  async def test_gives_the_claims_back_when_the_email_service_cannot_be_reached_a_hundred_ids_at_a_time(self, world: World) -> None:
    for i in range(120):
      await world.run(f"f{i}", status="failed", started_at=ago(50 * MINUTE - i * 1000))

    def unreachable() -> bool:
      raise RuntimeError("init failed: email extension did not load")

    world.mailer.configured = unreachable

    assert subset(await world.watch(), reportedJobs=0, mailed=False, errors=1)
    assert [row for row in await world.rows() if row.alerted_at is not None] == []
    assert world.longest_id_list == ID_CHUNK
    [failed] = [r for r in world.errors() if r["msg"] == "cron watch digest could not be sent"]
    assert failed["reason"] == "init failed: email extension did not load"

  @pytest.mark.asyncio
  async def test_reports_through_the_error_log_alone_when_no_email_service_is_configured_and_keeps_the_claim(self, world: World) -> None:
    await world.run("f1", status="failed")
    world.mailer.configured = lambda: False

    assert subset(await world.watch(), reportedJobs=1, mailed=False, errors=0)
    assert world.mailer.sent == []
    assert (await world.row("f1")).alerted_at == NOW
    assert "scheduled job failing" in world.error_messages()

  @pytest.mark.asyncio
  async def test_does_not_mail_about_a_problem_older_than_a_week(self, world: World) -> None:
    await world.run("stale", status="failed", started_at=ago(8 * DAY))
    assert subset(await world.watch(), reportedJobs=0, mailed=False)


JOBS = [ScheduledJob("/api/a/cron", "* * * * *", 60), ScheduledJob("/api/b/cron", "0 6 * * *", 300), ScheduledJob("/api/c/cron", "0 6 1 * *", 300)]


def paths(jobs: list[ScheduledJob]) -> list[str]:
  return [job.path for job in jobs]


class TestAJobTheScheduleDidNotCall:
  def test_calls_a_job_missed_once_its_newest_row_is_older_than_its_period_and_grace(self) -> None:
    at = NOW.timestamp() * 1000
    last = {"/api/a/cron": at - 17 * MINUTE, "/api/b/cron": at - 26 * HOUR, "/api/c/cron": at - 20 * DAY}
    assert paths(schedule_verdicts(JOBS, last, at).missed) == ["/api/a/cron"]
    last["/api/a/cron"] = at - 15 * MINUTE
    last["/api/b/cron"] = at - 28 * HOUR
    assert paths(schedule_verdicts(JOBS, last, at).missed) == ["/api/b/cron"]

  def test_never_calls_a_job_missed_that_has_no_row_yet(self) -> None:
    at = NOW.timestamp() * 1000
    verdicts = schedule_verdicts(JOBS, {"/api/a/cron": at - MINUTE}, at)
    assert paths(verdicts.expected) == ["/api/b/cron", "/api/c/cron"]
    assert verdicts.missed == []

  @pytest.mark.asyncio
  async def test_on_the_first_pass_after_the_ledger_is_created_writes_one_expected_row_per_scheduled_job_and_mails_nobody(self, world: World) -> None:
    world.latest = []

    assert subset(await world.watch(), expected=len(SCHEDULED_JOBS), missed=0, reportedJobs=0, mailed=False, errors=0)
    rows = await world.rows()
    assert len(rows) == len(SCHEDULED_JOBS)
    assert all(row.status == "expected" and row.finished_at == NOW and row.operation == "cron.watch" for row in rows)
    assert world.latest_calls == [[job.path for job in SCHEDULED_JOBS]]
    assert world.mailer.sent == []

  @pytest.mark.asyncio
  async def test_records_a_missed_row_for_a_job_that_stayed_away_reports_it_and_does_not_record_another(self, world: World) -> None:
    assert world.latest is not None
    world.latest = [(path, ago(HOUR) if path == PAYMENTS else at) for path, at in world.latest]

    assert subset(await world.watch(), missed=1, expected=0, reportedJobs=1, mailed=True)
    [row] = await world.rows()
    assert (row.path, row.status, row.operation, row.limit_ms) == (PAYMENTS, "missed", "cron.watch", 300_000)
    assert row.error == "No run was recorded for schedule */15 * * * * since 2026-11-12T07:00:00.000Z."
    assert f"{PAYMENTS} | ingen körning inom schemat" in (world.mailer.sent[0].text or "")

    # The next pass counts from the missed row, which is the job's newest.
    world.latest = [(path, NOW if path == PAYMENTS else at) for path, at in world.latest]
    assert subset(await world.watch(), missed=0)
    assert len(await world.rows()) == 1


class TestTheDatabaseScheduler:
  @pytest.mark.asyncio
  async def test_copies_a_failed_pg_cron_run_into_the_ledger_once_and_reports_it(self, world: World) -> None:
    world.pg_cron = [PgCronFailure("update-overdue-supplier-invoices", 1, ago(2 * HOUR), "ERROR: writes to an archived company are refused")]

    assert subset(await world.watch(), pgCronFailed=1, reportedJobs=1, mailed=True)
    [row] = await world.rows()
    assert (row.path, row.status, row.operation) == ("pg_cron:update-overdue-supplier-invoices", "failed", "pg_cron")
    assert "1 failed in 24 h. ERROR: writes to an archived company are refused" in row.error

    assert subset(await world.watch(), pgCronFailed=0, reportedJobs=0)
    assert len(await world.rows()) == 1

  @pytest.mark.asyncio
  async def test_redacts_the_schedulers_message_and_takes_a_copy_another_pass_made_first_as_done(self, world: World, session: AsyncSession) -> None:
    failed_at = ago(2 * HOUR)
    world.pg_cron = [PgCronFailure("redact-expired-invoice-delivery-pii", 2, failed_at, "ERROR: Failing row contains (19800101-9879, ...)")]
    has_row = repository.has_row_since

    async def other_pass_copies_first(s: AsyncSession, path: str, since: datetime) -> bool:
      # The other pass's copy lands between this pass's read and its insert: the read sees nothing, the insert is refused.
      await world.run("theirs", path=path, operation="pg_cron", status="failed", started_at=failed_at, finished_at=failed_at, alerted_at=NOW)
      return False

    world.monkeypatch.setattr(repository, "has_row_since", other_pass_copies_first)

    assert subset(await world.watch(), pgCronFailed=0, errors=0)
    assert len(await world.rows()) == 1

    await session.execute(text("DELETE FROM cron_runs"))
    world.monkeypatch.setattr(repository, "has_row_since", has_row)
    await world.watch()
    assert "9879" not in (await world.rows())[0].error


class TestHousekeepingAndItsOwnFailures:
  @pytest.mark.asyncio
  async def test_deletes_rows_past_the_retention_and_keeps_the_rest(self, world: World) -> None:
    await world.run("old", started_at=ago((RETENTION_DAYS + 1) * DAY))
    await world.run("kept", started_at=ago((RETENTION_DAYS - 1) * DAY))

    assert subset(await world.watch(), pruned=1)
    assert [row.id for row in await world.rows()] == [world.ids["kept"]]

  @pytest.mark.asyncio
  async def test_goes_on_past_a_step_that_cannot_run(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.run("killed", status="running", started_at=ago(10 * MINUTE))

    async def denied(session: AsyncSession, since: datetime) -> list[PgCronFailure]:
      raise RuntimeError("permission denied for schema cron")

    monkeypatch.setattr(repository, "failed_pg_cron_runs", denied)
    world.latest = None

    assert subset(await world.watch(), timedOut=1, reportedJobs=1, mailed=True, errors=2)
    reasons = {r["msg"]: (r["alert"], r["reason"]) for r in world.errors() if r["msg"].startswith("cron watch:")}
    assert reasons["cron watch: reading the database scheduler failed"] == (True, "permission denied for schema cron")
    assert reasons["cron watch: reading the schedule failed"] == (True, "function does not exist")


class PgError(Exception):
  def __init__(self, sqlstate: str, message: str) -> None:
    super().__init__(message)
    self.sqlstate = sqlstate


class TestBeforeItsMigrationHasRun:
  @pytest.mark.asyncio
  async def test_does_nothing_and_raises_nothing_while_the_ledger_table_is_missing(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def missing(session: AsyncSession) -> None:
      raise PgError("42P01", 'relation "public.cron_runs" does not exist')

    monkeypatch.setattr(repository, "probe", missing)
    assert subset(await world.watch(), ledgerMissing=True, errors=0, mailed=False)
    assert world.errors() == []
    assert world.mailer.sent == []
    assert world.latest_calls == []


class TestWhoIsTold:
  def test_prefers_ops_alert_recipients_then_the_peppol_digest_recipients_then_the_operators_support_address(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "OPS_ALERT_RECIPIENTS", "")
    monkeypatch.setattr(settings, "PEPPOL_ALERT_RECIPIENTS", "")
    monkeypatch.setattr(settings, "SUPPORT_RECIPIENT_EMAIL", "support@example.test")
    assert get_ops_alert_recipients() == ["support@example.test"]
    monkeypatch.setattr(settings, "PEPPOL_ALERT_RECIPIENTS", "a@example.test, b@example.test")
    assert get_ops_alert_recipients() == ["a@example.test", "b@example.test"]
    monkeypatch.setattr(settings, "OPS_ALERT_RECIPIENTS", "ops@example.test,not-an-address")
    assert get_ops_alert_recipients() == ["ops@example.test"]

  @pytest.mark.asyncio
  async def test_mails_nobody_when_no_address_is_set(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "OPS_ALERT_RECIPIENTS", "")
    await world.run("f1", status="failed")

    assert get_ops_alert_recipients() == []
    assert subset(await world.watch(), reportedJobs=1, mailed=False, errors=0)
    assert world.mailer.sent == []
    assert "scheduled job failing" in world.error_messages()


def problem(row_id: str, status: str, started_at: str, http_status: int | None, error: str | None) -> ProblemRow:
  return ProblemRow(
    id=row_id,
    path=PAYMENTS,
    operation="x",
    status=status,
    started_at=datetime.fromisoformat(started_at),
    duration_ms=None,
    limit_ms=300_000,
    http_status=http_status,
    error=error,
  )


class TestDigestLine:
  def test_names_every_kind_of_problem_a_job_had(self) -> None:
    line = digest_line(
      JobProblems(
        path=PAYMENTS,
        rows=[
          problem("1", "timed_out", "2026-11-10T04:30:32Z", None, "No finish was recorded: the platform killed the run at its time limit."),
          problem("2", "failed", "2026-11-10T04:45:32Z", 500, None),
          problem("3", "missed", "2026-11-10T05:30:00Z", None, None),
        ],
      )
    )
    parts = [
      PAYMENTS,
      "1 körning avbröts vid tidsgränsen (300 s), 1 körning misslyckades, ingen körning inom schemat",
      "2026-11-10 04:30 till 2026-11-10 05:30 UTC",
      "HTTP 500",
      "No finish was recorded: the platform killed the run at its time limit.",
    ]
    assert line == " | ".join(parts)


class TestTheRpcPorts:
  """cron_latest_runs and failed_pg_cron_runs, as SQL (mocked above, as the TS mocked the RPCs)."""

  @pytest.mark.asyncio
  async def test_cron_latest_runs_answers_each_paths_newest_start_and_skips_a_path_without_rows(self, session: AsyncSession) -> None:
    await session.execute(text("DELETE FROM cron_runs"))
    for started in (ago(HOUR), ago(MINUTE)):
      await session.execute(
        text("INSERT INTO cron_runs (path, operation, status, started_at, finished_at) VALUES (:p, 'x', 'ok', :s, :s)"), {"p": PAYMENTS, "s": started}
      )
    assert await repository.cron_latest_runs(session, [PAYMENTS, "/api/none/cron"]) == [(PAYMENTS, ago(MINUTE))]

  @pytest.mark.asyncio
  async def test_failed_pg_cron_runs_answers_nothing_where_pg_cron_is_not_installed(self, session: AsyncSession) -> None:
    present = (await session.execute(text("SELECT to_regclass('cron.job_run_details') IS NOT NULL"))).scalar_one()
    if present:
      pytest.skip("this database runs pg_cron")
    assert await repository.failed_pg_cron_runs(session, ago(DAY)) == []
