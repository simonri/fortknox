"""Port of src/lib/digital-mailboxes/__tests__/sweep.test.ts: which mailboxes a run reads and which failures it reports, on real
connections and arrivals. The read itself (sync_connection) and Kivra's activation have tests of their own and are recorded here."""

import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.models.user import User
from api.notifications.digital_mailboxes import connect, connections, providers, receive, sweep
from api.notifications.digital_mailboxes.connections import Connection
from api.notifications.digital_mailboxes.receive import InboxUnavailableError
from api.notifications.digital_mailboxes.sweep import KIVRA_SAFETY_NET_MS, kivra_daily_read_due, sweep_digital_mailboxes
from api.tests.fixtures.database import get_database_url
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from structlog.testing import capture_logs

LOG = structlog.get_logger("test")
NOW = datetime(2026, 11, 1, 12, 3, tzinfo=UTC).timestamp() * 1000
STUCK = "digital mailbox connections have failed for more than a day"


def at(ms: float) -> str:
  return datetime.fromtimestamp(ms / 1000, UTC).isoformat()


def minutes_ago(minutes: float) -> str:
  return at(NOW - minutes * 60_000)


def hours_ago(hours: float) -> str:
  return minutes_ago(hours * 60)


class Sweep:
  """The deployment's providers, and what a run did with them."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> None:
    self.session = session
    self.steps: list[str] = []
    self.read: list[Connection] = []
    self.looked_up: list[Connection] = []
    self.result = {"filed": 0, "already": 0, "noFile": 0, "failed": 0, "more": False}
    self.errors: dict[str, Exception] = {}
    self.activation: connect.ConnectOutcome = {"ok": True, "data": None}
    self.providers: dict[str, Any] = {}
    self.configure(webhook_secret=None)
    run, commit = self, session.commit

    async def sync(_session: AsyncSession, *, connection: Connection, receiver: Any, actor: Any, **_: Any) -> dict[str, Any]:
      run.steps.append(connection["provider"])
      run.read.append(connection)
      # Fails when what ran before left the transaction broken.
      await _session.execute(text("SELECT 1"))
      assert (receiver, actor) == (f"{connection['provider']}-receiver", {"type": "cron", "label": connection["provider"].capitalize()})
      if error := run.errors.get(connection["provider"]):
        raise error
      return run.result

    async def activate(_session: AsyncSession, _kivra: Any, connection: Connection, _org_number: str, _log: Any) -> connect.ConnectOutcome:
      run.looked_up.append(connection)
      return run.activation

    async def identity(*_: Any) -> dict[str, Any]:
      return {"orgNumber": "5560000000"}

    async def committed() -> None:
      run.steps.append("commit")
      await commit()

    monkeypatch.setattr(receive, "sync_connection", sync)
    monkeypatch.setattr(connect, "activate_pending_kivra", activate)
    monkeypatch.setattr(connect, "load_company_identity", identity)
    monkeypatch.setattr(providers, "get_digital_mailbox_providers", lambda: run.providers)
    monkeypatch.setattr(session, "commit", committed)

  def configure(self, *, webhook_secret: str | None) -> None:
    self.providers = {
      "kivra": {"id": "kivra", "receiver": "kivra-receiver", "sender": None, "config": {"webhookSecret": webhook_secret}},
      "billo": {"id": "billo", "receiver": "billo-receiver", "sender": None, "config": {}},
    }

  async def __call__(self, now_ms: Any = lambda: NOW) -> dict[str, Any]:
    return await sweep_digital_mailboxes(self.session, log=LOG, now_ms=now_ms)


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> Sweep:
  return Sweep(monkeypatch, session)


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  return await make_company(session, user)


async def connected(session: AsyncSession, company: UUID, provider: Any = "kivra", **patch: Any) -> Connection:
  mailbox = {"mailbox_ref": "enrolment-1"} if provider == "billo" else {}
  values = {"receive_state": "active", "account_ref": f"{provider}-{company}", **mailbox, "last_synced_at": minutes_ago(10), **patch}
  return await connections.upsert_connection(session, company, provider, values)


async def reread(session: AsyncSession, connection: Connection) -> Connection:
  row = await connections.get_connection(session, connection["company_id"], connection["provider"])
  assert row is not None
  return row


async def arrived(session: AsyncSession, company: UUID, by: str, *, source: str = "kivra", minutes: float = 30) -> None:
  sql = """INSERT INTO arrivals (id, company_id, source, source_ref, received_at, created_at, fetched_by)
    VALUES (:id, :c, :s, :ref, :at, :at, CAST(:by AS jsonb))"""
  params = {"id": uuid4(), "c": company, "s": source, "ref": str(uuid4()), "at": datetime.fromisoformat(minutes_ago(minutes)), "by": json.dumps({"type": by})}
  await session.execute(text(sql), params)


@pytest.mark.asyncio
class TestKivraDailySafetyNet:
  async def test_reads_an_active_kivra_mailbox_every_run_while_no_webhook_secret_is_configured(self, session: AsyncSession, company: UUID, run: Sweep) -> None:
    await connected(session, company)
    await connected(session, company, "billo")
    await arrived(session, company, "webhook")
    summary = await run()
    assert (sorted(row["provider"] for row in run.read), summary["resting"]) == (["billo", "kivra"], 0)

  @pytest.mark.parametrize("by", ["cron", "user"])
  async def test_reads_every_run_while_the_newest_kivra_document_was_not_filed_by_the_webhook(
    self, session: AsyncSession, user: User, company: UUID, run: Sweep, by: str
  ) -> None:
    run.configure(webhook_secret="whsec")
    await connected(session, company)
    await arrived(session, company, "webhook", minutes=60)
    await arrived(session, company, by, minutes=50)
    # Another source's and another company's deliveries say nothing about this mailbox.
    await arrived(session, company, "webhook", source="billo")
    await arrived(session, await make_company(session, user), "webhook")
    summary = await run()
    assert (len(run.read), summary["resting"]) == (1, 0)

  async def test_reads_every_run_while_nothing_has_arrived_from_kivra_yet_or_the_lookup_fails(self, session: AsyncSession, company: UUID, run: Sweep) -> None:
    run.configure(webhook_secret="whsec")
    await connected(session, company)
    await run()
    assert len(run.read) == 1
    await arrived(session, company, "webhook")
    await session.execute(text("ALTER TABLE arrivals RENAME COLUMN fetched_by TO fetched_by_gone"))
    summary = await run()
    assert (len(run.read), summary["errors"]) == (2, [])

  async def test_rests_a_mailbox_the_webhook_carries_until_its_daily_read_and_still_reads_billo(self, session: AsyncSession, company: UUID, run: Sweep) -> None:
    run.configure(webhook_secret="whsec")
    await connected(session, company, last_synced_at=minutes_ago(60))
    await connected(session, company, "billo")
    await arrived(session, company, "webhook")
    summary = await run()
    assert (summary["connections"], summary["resting"], summary["deferred"]) == (2, 1, 0)
    assert [row["provider"] for row in run.read] == ["billo"]

  async def test_reads_a_webhook_carried_mailbox_once_its_day_has_passed_and_one_never_read(
    self, session: AsyncSession, user: User, company: UUID, run: Sweep
  ) -> None:
    run.configure(webhook_secret="whsec")
    other = await make_company(session, user)
    await connected(session, company, last_synced_at=minutes_ago(24 * 60))
    await connected(session, other, last_synced_at=None)
    await arrived(session, company, "webhook")
    await arrived(session, other, "webhook")
    summary = await run()
    assert (len(run.read), summary["resting"]) == (2, 0)

  async def test_keeps_looking_up_a_pending_kivra_connection_every_run(self, session: AsyncSession, company: UUID, run: Sweep) -> None:
    run.configure(webhook_secret="whsec")
    pending = await connected(session, company, receive_state="pending", account_ref=None)
    await arrived(session, company, "webhook")
    run.activation = {"ok": True, "data": {**pending, "receive_state": "active", "account_ref": "ck1"}}
    summary = await run()
    assert (len(run.looked_up), summary["activated"], summary["resting"]) == (1, 1, 0)
    # The activated row is read, not the pending one.
    assert [row["account_ref"] for row in run.read] == ["ck1"]


@pytest.mark.asyncio
class TestAConnectionThatKeepsFailing:
  async def failing(self, session: AsyncSession, company: UUID, **meta: Any) -> Connection:
    error = {"last_error": "Billo answered 401", "last_error_at": minutes_ago(10)}
    return await connected(session, company, "billo", **error, provider_meta=meta)

  async def test_is_reported_to_the_team_once_its_failure_is_a_day_old_and_still_retried(self, session: AsyncSession, company: UUID, run: Sweep) -> None:
    row = await self.failing(session, company, failing_since=hours_ago(25))
    run.result = {**run.result, "failed": 1}
    with capture_logs() as logged:
      summary = await run()
    assert (await reread(session, row))["provider_meta"] == {"failing_since": hours_ago(25), "failure_reported": hours_ago(25)}
    (reported,) = [entry for entry in logged if entry["log_level"] == "error"]
    assert (reported["event"], reported["count"]) == (STUCK, 1)
    assert reported["connections"] == [{"companyId": str(company), "provider": "billo", "failingSince": hours_ago(25), "reason": "Billo answered 401"}]
    assert (summary["stuck"], summary["failed"], len(run.read)) == (1, 1, 1)

  async def test_starts_the_clock_at_the_first_sweep_that_sees_the_failure_and_leaves_last_error_at_alone(
    self, session: AsyncSession, company: UUID, run: Sweep
  ) -> None:
    row = await self.failing(session, company)
    with capture_logs() as logged:
      await run()
    started = await reread(session, row)
    assert (started["provider_meta"], started["last_error_at"]) == ({"failing_since": row["last_error_at"]}, row["last_error_at"])
    assert logged == []

  async def test_is_not_reported_before_a_day_nor_twice_for_the_same_failure_nor_when_another_run_wrote_first(
    self, session: AsyncSession, company: UUID, run: Sweep, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    for meta in ({"failing_since": hours_ago(23)}, {"failing_since": hours_ago(49), "failure_reported": hours_ago(49)}):
      row = await self.failing(session, company, **meta)
      with capture_logs() as logged:
        assert (await run())["stuck"] == 0
      assert ((await reread(session, row))["provider_meta"], logged) == (meta, [])

    row = await self.failing(session, company, failing_since=hours_ago(25))
    stale = {**row, "updated_at": "2026-10-01T00:00:00+00:00"}

    async def read_before_the_other_run_wrote(_session: AsyncSession) -> list[Connection]:
      return [stale]

    monkeypatch.setattr(connections, "list_receiving_connections", read_before_the_other_run_wrote)
    with capture_logs() as logged:
      assert (await run())["stuck"] == 0
    assert ((await reread(session, row))["provider_meta"], logged) == ({"failing_since": hours_ago(25)}, [])

  async def test_clears_the_failure_once_the_connection_heals_so_the_next_failure_is_reported_in_its_turn(
    self, session: AsyncSession, company: UUID, run: Sweep
  ) -> None:
    healed = await connected(session, company, "billo", provider_meta={"failing_since": hours_ago(30), "failure_reported": hours_ago(30)})
    with capture_logs() as logged:
      await run()
    assert ((await reread(session, healed))["provider_meta"], logged) == ({}, [])


@pytest.mark.asyncio
class TestTheRun:
  """What the TS left to its callers."""

  async def test_is_skipped_when_no_provider_receives_or_the_inbox_is_not_enabled(self, session: AsyncSession, company: UUID, run: Sweep) -> None:
    await connected(session, company)
    configured, run.providers = run.providers, {"kivra": {"receiver": None, "config": {"webhookSecret": None}}}
    assert (await run())["skipped"] == "not_configured"
    run.providers, run.errors = configured, {"kivra": InboxUnavailableError("off")}
    skipped = await run()
    assert (skipped["skipped"], skipped["connections"], skipped["errors"]) == ("inbox_unavailable", 1, [])

  async def test_keeps_each_mailbox_before_the_next_is_read_and_goes_on_past_one_that_fails(self, session: AsyncSession, company: UUID, run: Sweep) -> None:
    await connected(session, company, last_synced_at=minutes_ago(20))
    await connected(session, company, "billo")
    run.errors = {"kivra": RuntimeError("provider down")}
    run.result = {**run.result, "filed": 2}
    summary = await run()
    assert run.steps == ["commit", "kivra", "commit", "billo", "commit"]
    assert summary["errors"] == [{"companyId": str(company), "provider": "kivra", "reason": "provider down"}]
    assert summary["filed"] == 2

  async def test_leaves_what_the_budget_does_not_reach_for_the_next_run(self, session: AsyncSession, company: UUID, run: Sweep) -> None:
    await connected(session, company, last_synced_at=minutes_ago(20))
    await connected(session, company, "billo")
    # The first mailbox takes the whole budget.
    summary = await run(now_ms=lambda: NOW + len(run.read) * 241_000)
    assert ([row["provider"] for row in run.read], summary["deferred"]) == (["kivra"], 1)

  async def test_a_statement_the_database_refused_does_not_stop_the_next_mailbox(self, worker_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # A transaction of its own: the test session's is the one every commit of the run would keep open.
    engine = create_async_engine(get_database_url(worker_id))
    try:
      async with AsyncSession(engine) as own:
        run = Sweep(monkeypatch, own)
        rows = [
          {"company_id": str(uuid4()), "provider": p, "receive_state": "active", "last_error": None, "last_synced_at": None, "provider_meta": {}}
          for p in ("kivra", "billo")
        ]
        read: list[str] = []

        async def listed(_session: AsyncSession) -> list[Connection]:
          return rows

        async def sync(session: AsyncSession, *, connection: Connection, **_: Any) -> dict[str, Any]:
          read.append(connection["provider"])
          await session.execute(text("SELECT 1 / 0" if connection["provider"] == "kivra" else "SELECT 1"))
          return {**run.result, "filed": 1}

        monkeypatch.setattr(connections, "list_receiving_connections", listed)
        monkeypatch.setattr(receive, "sync_connection", sync)
        summary = await run()
    finally:
      await engine.dispose()
    assert (read, summary["filed"], [error["provider"] for error in summary["errors"]]) == (["kivra", "billo"], 1, ["kivra"])


class TestKivraDailyReadDue:
  def test_is_due_when_never_read_or_a_day_less_half_a_slot_has_passed_not_before(self) -> None:
    assert kivra_daily_read_due({"last_synced_at": None}, NOW) is True
    assert kivra_daily_read_due({"last_synced_at": at(NOW - KIVRA_SAFETY_NET_MS)}, NOW) is True
    assert kivra_daily_read_due({"last_synced_at": at(NOW - KIVRA_SAFETY_NET_MS + 1000)}, NOW) is False

  def test_keeps_the_ten_minute_slot_when_the_previous_read_finished_a_little_after_its_run_started(self) -> None:
    assert sweep.KIVRA_SAFETY_NET_MS == 86_100_000
    assert kivra_daily_read_due({"last_synced_at": at(NOW - 24 * 60 * 60 * 1000 + 2_000)}, NOW) is True
