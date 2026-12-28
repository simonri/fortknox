"""Port of src/lib/reminders/__tests__/gather.test.ts over the real database. The bank check, the send and the email capability are
patched where the TS mocked them; one case runs them all for real."""

from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.agent import daily_batch_staging
from api.common.observability.trace_context import run_with_trace
from api.companies import capabilities
from api.invoices import reminders_bank, reminders_dispatch, reminders_gather
from api.invoices.reminders_channel import ReminderChannel
from api.invoices.reminders_fake_channel import FakeReminderChannel
from api.invoices.reminders_gather import (
  AutomaticSend,
  GatheredReminderBatch,
  gather_reminder_batch,
  reminder_batch_start_index,
  run_reminder_batch_cron,
  stage_reminder_batch,
)
from api.models.user import User
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user
from api.tests.invoicing.collections_world import install_batch_fakes
from api.tests.invoicing.conftest import set_role, upsert_settings
from api.tests.invoicing.reminders_world import NOW, Logged, ReminderWorld, create_reminder_world
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

LATER = datetime(2027, 1, 2, 11, tzinfo=UTC)
TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
REAL_DISPATCH, REAL_BANK_CHECK = reminders_dispatch.dispatch_reminder, reminders_bank.check_reminder_bank
SENT = {"status": "sent", "reminderId": "rem-1", "level": 1, "providerMessageId": "m", "recorded": True}


class Sends:
  """The send, answering what the test says and keeping what it was asked."""

  def __init__(self) -> None:
    self.answer: dict[str, Any] | Exception = SENT
    self.asked: list[dict[str, Any]] = []

  async def __call__(self, _session: AsyncSession, **kwargs: Any) -> dict[str, Any]:
    self.asked.append({key: kwargs[key] for key in ("company_id", "invoice_id", "level", "actor_user_id", "mode")})
    if isinstance(self.answer, Exception):
      raise self.answer
    return self.answer


class Bank:
  """The bank check's outcome per invoice number, pass unless said otherwise."""

  def __init__(self) -> None:
    self.outcomes: dict[str, str] = {}
    self.asked: list[str] = []

  async def __call__(self, _session: AsyncSession, ctx: Any, **_: Any) -> dict[str, Any]:
    self.asked.append(ctx.invoice["invoice_number"])
    return {"outcome": self.outcomes.get(ctx.invoice["invoice_number"], "pass")}


@pytest.fixture(autouse=True)
def sends(monkeypatch: pytest.MonkeyPatch) -> Sends:
  install_batch_fakes(monkeypatch)
  sends = Sends()
  monkeypatch.setattr(reminders_dispatch, "dispatch_reminder", sends)
  return sends


@pytest.fixture(autouse=True)
def bank(monkeypatch: pytest.MonkeyPatch) -> Bank:
  bank = Bank()
  monkeypatch.setattr(reminders_bank, "check_reminder_bank", bank)
  return bank


@pytest.fixture(autouse=True)
def capability(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  state: dict[str, Any] = {"has": True, "asked": []}

  async def has_capability(_session: AsyncSession, company_id: Any, key: str) -> bool:
    state["asked"].append((str(company_id), key))
    return bool(state["has"])

  monkeypatch.setattr(capabilities, "has_capability", has_capability)
  return state


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> ReminderWorld:
  """One due reminder: F-1042."""
  return await create_reminder_world(session, company, user.id)


@pytest_asyncio.fixture
async def five(world: ReminderWorld, bank: Bank) -> dict[str, UUID]:
  """F-1042 due; F-2 due with 400 left and a bank not synced; F-3 with a possible payment; F-4 answered; F-5 issued before reminders
  were turned on, so it never joins the ladder by itself and is not listed."""
  ids = {
    "F-1042": world.invoice,
    "F-2": await world.another("F-2", status="partially_paid", remaining_amount=Decimal(400), paid_amount=Decimal(850)),
    "F-3": await world.another("F-3"),
    "F-4": await world.another("F-4"),
    "F-5": await world.another("F-5", invoice_date=date(2026, 10, 1)),
  }
  bank.outcomes = {"F-2": "stale", "F-3": "candidates"}
  await world.reminder(1, invoice_id=ids["F-4"], sent_at=datetime(2026, 12, 1, 9, tzinfo=UTC), response_type="disputed")
  return ids


@pytest.fixture
def sessions(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  """The run's own sessions are savepoints on the test's connection, committed as the worker commits them (a send commits too)."""
  maker = async_sessionmaker(bind=session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint")

  @asynccontextmanager
  async def opened() -> AsyncIterator[AsyncSession]:
    async with maker() as own:
      yield own
      await own.commit()

  monkeypatch.setattr(reminders_gather, "AsyncSessionMaker", opened)


async def gather(world: ReminderWorld, now: datetime = NOW) -> GatheredReminderBatch:
  return await gather_reminder_batch(world.session, world.company, now)


async def stage(world: ReminderWorld, now: datetime = NOW, automatic: AutomaticSend | None = None) -> dict[str, Any]:
  return await stage_reminder_batch(world.session, world.company, now, automatic)


def numbers(rows: list[dict[str, Any]]) -> list[str]:
  # Invoices due the same day come in id order.
  return sorted(row["invoice_number"] for row in rows)


async def failed_unknown(world: ReminderWorld, failed_at: datetime) -> None:
  await world.reminder(1, status="failed", failed_at=failed_at, error_code="SEND_INTERRUPTED", outcome_unknown=True)


@pytest.mark.asyncio
class TestGatherReminderBatch:
  async def test_stages_the_due_reminders_marks_an_unchecked_bank_and_lists_what_a_person_should_see(
    self, world: ReminderWorld, five: dict[str, UUID], bank: Bank
  ) -> None:
    # Due 2026-12-03: level 1 falls due tomorrow, so it is not read.
    await world.another("F-tomorrow", due_date=date(2026, 12, 3))
    batch = await gather(world)
    assert batch.batch_date == "2026-12-17"
    assert sorted(batch.items, key=lambda item: item["invoice_number"]) == [
      {
        "kind": "reminder",
        "invoice_id": str(five[number]),
        "invoice_number": number,
        "customer_name": "Kund AB",
        "recipient": "kund@example.se",
        "due_date": "2026-12-02",
        "level": 1,
        "remaining_amount": remaining,
        "currency": "SEK",
        "bank": state,
      }
      for number, remaining, state in (("F-1042", Decimal(1250), "fresh"), ("F-2", Decimal(400), "stale"))
    ]
    assert sorted(batch.excluded, key=lambda row: row["invoice_number"]) == [
      {"invoice_id": str(five[number]), "invoice_number": number, "customer_name": "Kund AB", "due_date": "2026-12-02", "reason": reason}
      for number, reason in (("F-3", "possible_payment"), ("F-4", "response"))
    ]
    # The bank is asked only for reminders that are due.
    assert sorted(bank.asked) == ["F-1042", "F-2", "F-3"]
    assert set(batch.automatic_invoice_ids) == {str(five["F-1042"]), str(five["F-2"])}

  async def test_reads_the_turn_on_day_in_stockholm_and_only_invoices_on_the_ladder_while_reminders_are_off(
    self, world: ReminderWorld, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    asked: list[tuple[str, str | None]] = []
    candidates = reminders_gather._candidate_invoice_ids

    async def recorded(session: AsyncSession, company_id: UUID, due: str, enabled_on: str | None) -> list[str]:
      asked.append((due, enabled_on))
      return await candidates(session, company_id, due, enabled_on)

    monkeypatch.setattr(reminders_gather, "_candidate_invoice_ids", recorded)
    await world.another("F-day-before", invoice_date=date(2026, 10, 31))
    await world.another("F-day-of", invoice_date=date(2026, 11, 1))
    await world.settings(reminders_enabled_at=datetime(2026, 10, 31, 23, 30, tzinfo=UTC))
    assert numbers((await gather(world)).items) == ["F-1042", "F-day-of"]

    await world.settings(reminders_enabled_at=None)
    await world.reminder(1, sent_at=datetime(2026, 11, 1, 9, tzinfo=UTC))
    batch = await gather(world, LATER)
    assert [(item["invoice_number"], item["level"]) for item in batch.items] == [("F-1042", 2)]
    assert asked == [("2026-12-02", "2026-11-01"), ("2026-12-18", None)]

  async def test_leaves_an_invoice_not_issued_and_delivered_from_fortknox_out_of_the_automatic_ones(self, world: ReminderWorld) -> None:
    await world.imported()
    await world.reminder(1, sent_at=NOW)
    batch = await gather(world, LATER)
    assert [(item["invoice_id"], item["level"]) for item in batch.items] == [(str(world.invoice), 2)]
    assert batch.automatic_invoice_ids == []

  @pytest.mark.usefixtures("five")
  async def test_reminds_nobody_for_an_archived_reset_or_sandbox_company(self, world: ReminderWorld) -> None:
    await world.set("companies", world.company, archived_at=NOW)
    assert await gather(world) == GatheredReminderBatch(batch_date="2026-12-17")


@pytest.mark.asyncio
class TestStageReminderBatch:
  @pytest.mark.usefixtures("five")
  async def test_stages_one_pending_operation_under_the_owner_for_a_person_to_approve(self, world: ReminderWorld) -> None:
    outcome = await stage(world)
    [row] = await world.operations()
    assert outcome == {"status": "staged", "operationId": row["id"], "items": 2, "excluded": 2, "sent": 0}
    expected = {
      "company_id": str(world.company),
      "user_id": str(world.user),
      "status": "pending",
      "title": "Påminnelser 2026-12-17: 2 fakturor att granska",
      "actor_type": "cron",
      "actor_label": "Daglig påminnelseomgång",
      "risk_level": "high",
      "agent_metadata": {"source": "reminder_batch"},
      "preview_data": {
        "batch_date": "2026-12-17",
        "item_count": 2,
        "excluded_count": 2,
        "levels": [2, 0, 0],
        "unchecked_bank_count": 1,
        "sent_automatically": 0,
      },
      # Outside a request scope: no trace.
      "trace_id": None,
    }
    assert {key: row[key] for key in expected} == expected
    assert datetime.fromisoformat(row["created_at"]) == NOW
    assert (row["params"]["batch_date"], len(row["params"]["excluded"])) == ("2026-12-17", 2)
    assert {item["invoice_number"]: item["remaining_amount"] for item in row["params"]["items"]} == {"F-1042": 1250, "F-2": 400}

  async def test_stamps_the_trace_id_of_the_run_that_staged_the_batch(self, world: ReminderWorld) -> None:
    await run_with_trace(TRACE_ID, lambda: stage(world))
    assert [row["trace_id"] for row in await world.operations()] == [TRACE_ID]

  async def test_stages_nothing_while_a_batch_waits_once_today_or_with_nothing_due(self, world: ReminderWorld, bank: Bank) -> None:
    waiting = await world.operation()
    assert await stage(world) == {"status": "pending_exists", "operationId": waiting, "sent": 0}
    # Nothing waits; today's batch was decided already.
    await world.set("pending_operations", waiting, status="rejected")
    await world.operation(status="rejected", params={"batch_date": "2026-12-17"}, created_at=NOW - timedelta(hours=1))
    assert await stage(world) == {"status": "already_staged", "sent": 0}
    assert len(await world.operations()) == 2
    # Neither gathered anything.
    assert bank.asked == []
    # The next day, with nothing due.
    await world.set("invoices", world.invoice, status="paid")
    assert await stage(world, NOW + timedelta(days=1)) == {"status": "empty", "excluded": 0, "sent": 0}

  async def test_needs_an_owner_to_stage_under_and_takes_a_racing_run_as_already_staged(self, world: ReminderWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    async def nobody(*_: Any) -> None:
      return None

    async def raced(*_: Any) -> str:
      # The other run stages between this one's look and its insert.
      await world.operation(params={"batch_date": "2026-12-17"}, created_at=NOW)
      return str(world.user)

    monkeypatch.setattr(daily_batch_staging, "resolve_daily_batch_owner", nobody)
    assert await stage(world) == {"status": "no_owner", "sent": 0}
    monkeypatch.setattr(daily_batch_staging, "resolve_daily_batch_owner", raced)
    assert await stage(world) == {"status": "already_staged", "sent": 0}
    assert len(await world.operations()) == 1


@pytest.mark.asyncio
class TestStageReminderBatchAReminderNobodyKnowsWentOut:
  async def test_stages_a_batch_that_only_lists_it_on_a_day_with_nothing_due_when_it_failed_since_the_last_run(self, world: ReminderWorld) -> None:
    # Failed since the last run: within the last 26 hours.
    await failed_unknown(world, NOW - timedelta(hours=26))
    outcome = await stage(world)
    [row] = await world.operations()
    assert outcome == {"status": "staged", "operationId": row["id"], "items": 0, "excluded": 1, "sent": 0}
    assert row["title"] == "Påminnelser 2026-12-17: 1 påminnelse att kontrollera"
    assert row["params"]["items"] == []
    assert [(e["invoice_id"], e["reason"]) for e in row["params"]["excluded"]] == [(str(world.invoice), "send_failed")]

  async def test_stages_nothing_for_a_failure_an_earlier_batch_showed_or_while_a_batch_that_lists_waits(self, world: ReminderWorld) -> None:
    await failed_unknown(world, NOW - timedelta(hours=26, minutes=1))
    assert await stage(world) == {"status": "empty", "excluded": 1, "sent": 0}

    await world.run("UPDATE invoice_reminders SET failed_at = :at", at=NOW)
    waiting = await world.operation(params={"batch_date": "2026-12-16"}, preview_data={"item_count": 0})
    assert await stage(world) == {"status": "pending_exists", "operationId": waiting, "sent": 0}
    assert len(await world.operations()) == 1

  async def test_replaces_a_waiting_batch_that_only_lists_with_a_batch_that_has_reminders(self, world: ReminderWorld) -> None:
    await world.operation(params={"batch_date": "2026-12-16"}, preview_data={"item_count": 0})
    outcome = await stage(world)
    listed, staged = await world.operations()
    assert outcome == {"status": "staged", "operationId": staged["id"], "items": 1, "excluded": 0, "sent": 0}
    assert (listed["status"], listed["rejection_category"]) == ("rejected", "superseded")
    assert listed["result_data"] == {"auto_rejected": True, "reason": "superseded"}
    assert datetime.fromisoformat(listed["resolved_at"]) == NOW


@pytest.mark.asyncio
class TestStageReminderBatchWithAutomaticSendingOn:
  @staticmethod
  def automatic(world: ReminderWorld, **overrides: Any) -> AutomaticSend:
    log: Any = Logged()
    return AutomaticSend(**{"actor_user_id": str(world.user), "channel": world.channel, "log": log, "sending_enabled": True, **overrides})

  async def test_sends_the_reminders_whose_bank_passed_and_stages_only_the_uncertain_ones(
    self, world: ReminderWorld, five: dict[str, UUID], sends: Sends
  ) -> None:
    outcome = await stage(world, automatic=self.automatic(world))
    [row] = await world.operations()
    assert outcome == {"status": "staged", "operationId": row["id"], "items": 1, "excluded": 2, "sent": 1}
    assert sends.asked == [{"company_id": world.company, "invoice_id": str(five["F-1042"]), "level": 1, "actor_user_id": str(world.user), "mode": "automatic"}]
    assert numbers(row["params"]["items"]) == ["F-2"]
    assert row["preview_data"]["sent_automatically"] == 1

  @pytest.mark.usefixtures("five")
  async def test_still_sends_while_yesterdays_batch_waits_and_stages_nothing_beside_it(self, world: ReminderWorld, sends: Sends) -> None:
    sends.answer = {"status": "skipped", "reason": "already_sent"}
    waiting = await world.operation(params={"batch_date": "2026-12-16"})
    assert await stage(world, automatic=self.automatic(world)) == {"status": "pending_exists", "operationId": waiting, "sent": 0}
    assert len(sends.asked) == 1
    assert len(await world.operations()) == 1

  async def test_sends_only_invoices_issued_and_delivered_from_fortknox_any_other_waits_for_a_person(self, world: ReminderWorld, sends: Sends) -> None:
    await world.run("UPDATE invoice_deliveries SET provider_status = 'bounced' WHERE invoice_id = :i", i=world.invoice)
    await world.reminder(1, sent_at=NOW)
    outcome = await stage(world, LATER, self.automatic(world))
    assert sends.asked == []
    assert (outcome["status"], outcome["sent"]) == ("staged", 0)
    [row] = await world.operations()
    assert [(item["invoice_id"], item["level"]) for item in row["params"]["items"]] == [(str(world.invoice), 2)]

  @pytest.mark.usefixtures("five")
  async def test_stages_an_item_dispatch_left_for_a_person(self, world: ReminderWorld, sends: Sends) -> None:
    sends.answer = {"status": "skipped", "reason": "needs_person"}
    outcome = await stage(world, automatic=self.automatic(world))
    assert (outcome["status"], outcome["items"], outcome["excluded"], outcome["sent"]) == ("staged", 2, 2, 0)

  async def test_does_not_stage_a_reminder_whose_send_raised(self, world: ReminderWorld, sends: Sends) -> None:
    sends.answer = RuntimeError("boom")
    automatic = self.automatic(world)
    assert await stage(world, automatic=automatic) == {"status": "empty", "excluded": 0, "sent": 0}
    lines: Any = automatic.log
    assert lines.said("exception") == ["automatic reminder failed"]

  @pytest.mark.usefixtures("five")
  async def test_past_the_run_deadline_starts_no_reminder_and_stages_none_of_them_for_approval(self, world: ReminderWorld, sends: Sends) -> None:
    deferred: list[int] = []
    outcome = await stage(world, automatic=self.automatic(world, deadline_ms=1_000, clock=lambda: 1_000, on_deferred=deferred.append))
    assert (sends.asked, deferred) == ([], [1])
    # Only the uncertain one waits for a person, as on any day: the sure one was not handed to approval just because the run was
    # short of time.
    assert (outcome["status"], outcome["items"], outcome["excluded"], outcome["sent"]) == ("staged", 1, 2, 0)
    [row] = await world.operations()
    assert numbers(row["params"]["items"]) == ["F-2"]


class TestReminderBatchStartIndex:
  def test_the_start_moves_from_day_to_day_so_a_run_cut_short_does_not_leave_the_same_companies_every_time(self) -> None:
    starts = [reminder_batch_start_index(100, NOW + timedelta(days=n)) for n in range(10)]
    # No two consecutive days begin within a tenth of the list of each other, and ten days begin in ten different places.
    for before, after in zip(starts, starts[1:], strict=False):
      gap = abs(after - before)
      assert min(gap, 100 - gap) > 10
    assert len(set(starts)) == 10
    # Later the same day: the same order, so a second run walks past what the first did.
    assert reminder_batch_start_index(100, NOW + timedelta(hours=1)) == starts[0]
    assert (reminder_batch_start_index(1, NOW), reminder_batch_start_index(0, NOW)) == (0, 0)


async def cron(world: ReminderWorld, log: Logged | None = None, **overrides: Any) -> Mapping[str, Any]:
  recorded: Any = log or Logged()
  channel: ReminderChannel = world.channel
  return await run_reminder_batch_cron(**{"log": recorded, "now": lambda: NOW, "sending_enabled": True, "channel": channel, **overrides})


def subset(summary: Mapping[str, Any], **expected: Any) -> bool:
  return {key: summary[key] for key in expected} == expected


@pytest.mark.asyncio
@pytest.mark.usefixtures("sessions")
class TestRunReminderBatchCron:
  async def test_reads_nothing_while_sending_is_off(self, world: ReminderWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_session() -> Any:
      raise AssertionError("no query runs")

    monkeypatch.setattr(reminders_gather, "AsyncSessionMaker", no_session)
    summary = await cron(world, sending_enabled=False)
    assert summary["enabled"] is False
    assert not any(summary.values())
    # The switch is off unless an operator turned it on.
    assert (await cron(world, sending_enabled=None))["enabled"] is False

  async def test_sweeps_interrupted_sends_withdraws_a_batch_past_its_three_days_then_stages_per_company_the_run_visits(self, world: ReminderWorld) -> None:
    # Reserved for more than 15 minutes, and one still in flight.
    interrupted, in_flight = await world.another("F-2"), await world.another("F-3")
    await world.reminder(1, invoice_id=interrupted, status="reserved", reserved_at=NOW - timedelta(minutes=16))
    await world.reminder(1, invoice_id=in_flight, status="reserved", reserved_at=NOW - timedelta(minutes=15), action_token="tok-x")
    old = await world.operation(created_at=NOW - timedelta(days=4))
    log = Logged()
    assert subset(await cron(world, log), enabled=True, companies=1, staged=1, failed=0, withdrawn=1, swept=1)
    rows = {row["invoice_id"]: row for row in await world.reminders()}
    swept = rows[str(interrupted)]
    assert (swept["status"], swept["error_code"], swept["outcome_unknown"]) == ("failed", "SEND_INTERRUPTED", True)
    assert rows[str(in_flight)]["status"] == "reserved"
    assert [(level, fields) for level, message, fields in log.lines if "outcome unknown" in message] == [
      ("warning", {"companyId": str(world.company), "swept": 1})
    ]
    expired, staged = await world.operations()
    assert (expired["id"], expired["status"], expired["rejection_category"]) == (old, "rejected", "expired")
    # The sweep runs before any batch is gathered, so today's batches list what it swept.
    assert [(e["invoice_id"], e["reason"]) for e in staged["params"]["excluded"]] == [(str(interrupted), "send_failed")]

  async def test_goes_on_when_the_sweep_or_the_withdrawal_of_turned_off_companies_fails(self, world: ReminderWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.reminder(1, invoice_id=await world.another("F-2"), status="reserved", reserved_at=NOW - timedelta(hours=1))
    await world.run(
      "CREATE FUNCTION pg_temp.refuse() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'statement timeout'; END $$",
    )
    await world.run("CREATE TRIGGER refuse BEFORE UPDATE ON invoice_reminders FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse()")

    async def reset(*_: Any) -> int:
      raise RuntimeError("connection reset")

    monkeypatch.setattr(reminders_gather, "_withdraw_batches_of_companies_turned_off", reset)
    log = Logged()
    assert subset(await cron(world, log), swept=0, staged=1, failed=0)
    assert [(message, fields["error"]) for level, message, fields in log.lines if level == "exception"] == [
      ("interrupted reminders not swept", "statement timeout"),
      ("reminder batches of companies that turned reminders off not withdrawn", "connection reset"),
    ]

  async def test_withdraws_a_pending_batch_of_a_company_that_turned_reminders_off(self, world: ReminderWorld) -> None:
    off = [await insert_company(world.session, world.user, name=name) for name in ("B AB", "C AB")]
    # One turned them off; the other has no settings at all.
    await upsert_settings(world.session, off[0], world.user, send_invoice_reminders=False)
    await world.run("DELETE FROM company_settings WHERE company_id = :c", c=off[1])
    withdrawn = {await world.operation(company_id=company) for company in off}
    kept = await world.operation()
    assert subset(await cron(world), withdrawn=2, companies=1, pendingExists=1)
    rows = {row["id"]: row for row in await world.operations()}
    assert rows[kept]["status"] == "pending"
    for batch in withdrawn:
      assert (rows[batch]["status"], rows[batch]["rejection_category"]) == ("rejected", "superseded")
      assert rows[batch]["result_data"] == {"auto_rejected": True, "reason": "reminders_off"}

  async def test_counts_a_company_that_fails_and_goes_on(self, world: ReminderWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    await turned_on(world, "B AB")

    async def boom(*_: Any) -> Any:
      raise RuntimeError("boom")

    monkeypatch.setattr(reminders_gather, "gather_reminder_batch", boom)
    assert subset(await cron(world), companies=2, failed=2, staged=0)

  async def test_visits_no_company_with_reminders_off_archived_reset_or_a_sandbox(self, world: ReminderWorld) -> None:
    off, archived, reset, never = [await turned_on(world, name) for name in ("Av AB", "Arkiv AB", "Reset AB", "Aldrig AB")]
    await upsert_settings(world.session, off, world.user, send_invoice_reminders=False)
    await upsert_settings(world.session, never, world.user, reminders_enabled_at=None)
    await world.set("companies", archived, archived_at=NOW)
    await turned_on(world, "Sandlåda AB", is_sandbox=True)
    await world.run(
      """INSERT INTO company_migration_resets (source_company_id, replacement_company_id, reason, confirmation_snapshot, source_counts)
         VALUES (:s, :r, 'the books start over from a new import', '{}', '{}')""",
      s=reset,
      r=world.company,
    )
    assert subset(await cron(world), companies=1, staged=1)


async def turned_on(world: ReminderWorld, name: str, **settings: Any) -> UUID:
  """One more company of the user's with reminders on and nothing overdue."""
  company = await insert_company(world.session, world.user, name=name)
  await insert_company_member(world.session, company, world.user, "owner")
  await world.run("DELETE FROM company_settings WHERE company_id = :c", c=company)
  enabled_at = datetime(2026, 11, 1, 9, tzinfo=UTC)
  await upsert_settings(world.session, company, world.user, send_invoice_reminders=True, reminders_enabled_at=enabled_at, **settings)
  return company


async def automatic_by(world: ReminderWorld, user: UUID) -> None:
  # An UPDATE: guard_reminders_automatic clears the columns on an upsert's insert half, where reminders are off by default.
  await world.run(
    "UPDATE company_settings SET reminders_automatic_at = :at, reminders_automatic_by = :u WHERE company_id = :c",
    at=datetime(2026, 12, 10, 8, tzinfo=UTC),
    u=user,
    c=world.company,
  )


@pytest.mark.asyncio
@pytest.mark.usefixtures("sessions")
class TestAutomaticSending:
  @pytest_asyncio.fixture(autouse=True)
  async def _on(self, world: ReminderWorld) -> None:
    await automatic_by(world, world.user)

  async def test_sends_for_a_company_whose_automatic_sending_an_owner_or_administrator_turned_on(
    self, world: ReminderWorld, sends: Sends, capability: dict[str, Any]
  ) -> None:
    assert subset(await cron(world), sentAutomatically=1, automaticHeld=0, empty=1)
    assert capability["asked"] == [(str(world.company), "email_send")]
    assert [(sent["actor_user_id"], sent["mode"]) for sent in sends.asked] == [(str(world.user), "automatic")]

  async def test_waits_for_approval_when_that_person_is_no_longer_an_owner_or_administrator(self, world: ReminderWorld, sends: Sends) -> None:
    former = await insert_user(world.session)
    await insert_company_member(world.session, world.company, former, "admin")
    await automatic_by(world, former)
    await set_role(world.session, world.company, former, "member")
    log = Logged()
    assert subset(await cron(world, log), sentAutomatically=0, automaticHeld=1, staged=1)
    assert sends.asked == []
    assert [(fields, "no longer an owner or administrator" in message) for level, message, fields in log.lines if level == "warning"] == [
      ({"companyId": str(world.company), "automaticBy": str(former)}, True)
    ]

  async def test_waits_for_approval_when_the_company_cannot_send_email(self, world: ReminderWorld, sends: Sends, capability: dict[str, Any]) -> None:
    capability["has"] = False
    assert subset(await cron(world), sentAutomatically=0, automaticHeld=1, staged=1)
    assert sends.asked == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("sessions")
class TestInsideATimeBudget:
  @pytest_asyncio.fixture(autouse=True)
  async def _five_companies(self, world: ReminderWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    others = [await turned_on(world, f"{letter} AB") for letter in "BCDE"]
    await world.set("invoices", world.invoice, status="paid")
    self.companies = sorted([world.company, *others], key=str)
    self.visited: list[UUID] = []
    self.clock_ms = 0
    self.on_visit: Callable[[], None] = lambda: None
    candidates = reminders_gather._candidate_invoice_ids

    async def recorded(session: AsyncSession, company_id: UUID, due: str, enabled_on: str | None) -> list[str]:
      self.visited.append(company_id)
      self.on_visit()
      return await candidates(session, company_id, due, enabled_on)

    monkeypatch.setattr(reminders_gather, "_candidate_invoice_ids", recorded)

  async def test_visits_every_company_starting_where_the_day_falls_and_wrapping_around(self, world: ReminderWorld) -> None:
    # A day whose turn does not fall on the first company.
    now = next(at for at in (NOW + timedelta(days=n) for n in range(5)) if reminder_batch_start_index(5, at) > 0)
    start = reminder_batch_start_index(5, now)
    summary = await cron(world, now=lambda: now)
    assert self.visited == [*self.companies[start:], *self.companies[:start]]
    assert subset(summary, companies=5, empty=5, notReached=0, automaticDeferred=0)

  async def test_starts_no_company_after_the_deadline_counts_the_ones_left_and_reports_them_as_an_error(self, world: ReminderWorld) -> None:
    # The second company's read takes the run past its deadline.
    def slow() -> None:
      self.clock_ms = 10_000 if len(self.visited) == 2 else self.clock_ms

    self.on_visit = slow
    log = Logged()
    summary = await cron(world, log, deadline_ms=5_000, clock=lambda: self.clock_ms)
    assert len(self.visited) == 2
    assert subset(summary, companies=5, empty=2, notReached=3, failed=0)
    # Nothing was written for the three left: the next run simply visits them.
    assert await world.operations() == []
    message = "reminder batch run stopped at its time budget; what is left waits for the next run"
    assert log.lines == [("error", message, {"notReached": 3, "automaticDeferred": 0, "companies": 5})]

  async def test_says_nothing_when_the_run_finished_in_time(self, world: ReminderWorld) -> None:
    log = Logged()
    assert (await cron(world, log, deadline_ms=5_000, clock=lambda: 0))["empty"] == 5
    assert log.lines == []

  async def test_counts_the_automatic_reminders_a_company_could_not_start_in_time(self, world: ReminderWorld, sends: Sends) -> None:
    await world.set("invoices", world.invoice, status="sent", remaining_amount=Decimal(1250))
    await automatic_by(world, world.user)
    await world.run("UPDATE company_settings SET send_invoice_reminders = false WHERE company_id <> :c", c=world.company)

    # In time when the company starts, out of time when its first reminder would.
    def slow() -> None:
      self.clock_ms = 10_000

    self.on_visit = slow
    log = Logged()
    summary = await cron(world, log, deadline_ms=5_000, clock=lambda: self.clock_ms)
    assert sends.asked == []
    assert subset(summary, companies=1, sentAutomatically=0, automaticDeferred=1, notReached=0)
    assert [fields["automaticDeferred"] for level, _, fields in log.lines if level == "error"] == [1]


@pytest.mark.asyncio
@pytest.mark.usefixtures("sessions")
async def test_a_run_over_the_real_bank_check_and_send_mails_the_reminder_once(
  session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setattr(reminders_dispatch, "dispatch_reminder", REAL_DISPATCH)
  monkeypatch.setattr(reminders_bank, "check_reminder_bank", REAL_BANK_CHECK)
  world = await create_reminder_world(session, company, user.id)
  await automatic_by(world, world.user)
  channel = FakeReminderChannel()
  first = await cron(world, channel=channel)
  assert subset(first, sentAutomatically=1, empty=1, failed=0)
  assert [message.to for message in channel.sent] == [["kund@example.se"]]
  [reminder] = await world.reminders()
  assert (reminder["status"], reminder["mode"], reminder["user_id"]) == ("sent", "automatic", str(world.user))
  # The same day again: the level is on record.
  assert subset(await cron(world, channel=channel), sentAutomatically=0, empty=1, failed=0)
  assert len(channel.sent) == 1
