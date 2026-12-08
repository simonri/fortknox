"""remove_event_personal_details and rollup_agent_telemetry (api.events.retention), the two RPCs the event cleanup cron
calls, against real Postgres. These pin the plpgsql bodies at the pin, and one run of the cron with nothing replaced;
the port of Accounted's own pg test of the removal is test_pg_event_personal_details.py."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import structlog
from api.events import retention
from api.events import service as events_service
from api.tests.events.conftest import Tenant
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

PERSONAL = {"customerName": "Anna Andersson", "status": "sent", "invoiceId": "1f0e2d3c-4b5a-4968-8778-a6b5c4d3e2f1", "amount": 1250.5}
SCRUBBED = {"customerName": None, "status": "sent", "invoiceId": "1f0e2d3c-4b5a-4968-8778-a6b5c4d3e2f1", "amount": 1250.5}


async def log_event(session: AsyncSession, tenant: Tenant, event_type: str, created_at: datetime, data: dict[str, Any]) -> int:
  return (
    await session.execute(
      text("INSERT INTO event_log (user_id, company_id, event_type, data, created_at) VALUES (:u, :c, :t, CAST(:d AS jsonb), :at) RETURNING sequence"),
      {"u": tenant.user_id, "c": tenant.company_id, "t": event_type, "d": json.dumps(data), "at": created_at},
    )
  ).scalar_one()


async def outbox_event(session: AsyncSession, tenant: Tenant, days_ago: int, payload: dict[str, Any]) -> int:
  return (
    await session.execute(
      text(
        "INSERT INTO event_outbox (company_id, event_type, payload, created_at)"  # noqa: ISC002
        " VALUES (:c, 'invoice.sent', CAST(:p AS jsonb), now() - make_interval(days => :d)) RETURNING id"
      ),
      {"c": tenant.company_id, "p": json.dumps(payload), "d": days_ago},
    )
  ).scalar_one()


async def force_rescanning_plan(session: AsyncSession) -> None:
  """The plan that reruns an IN (... LIMIT) subquery per row, which CI's planner picked on its own."""
  for setting in ("enable_hashjoin", "enable_hashagg", "enable_mergejoin", "enable_material", "enable_sort"):
    await session.execute(text(f"SET LOCAL {setting} = off"))


async def log_row(session: AsyncSession, sequence: int) -> Any:
  return (await session.execute(text("SELECT data, personal_details_removed_at FROM event_log WHERE sequence = :s"), {"s": sequence})).one()


async def outbox_row(session: AsyncSession, id_: int) -> Any:
  return (await session.execute(text("SELECT payload, personal_details_removed_at FROM event_outbox WHERE id = :i"), {"i": id_})).one()


class TestRemoveEventPersonalDetails:
  @pytest.mark.asyncio
  async def test_takes_the_personal_details_out_of_business_events_past_30_days_and_nothing_else(self, session: AsyncSession, tenant: Tenant) -> None:
    now = datetime.now(UTC)
    old = await log_event(session, tenant, "invoice.sent", now - timedelta(days=31), PERSONAL)
    recent = await log_event(session, tenant, "invoice.sent", now - timedelta(days=29), PERSONAL)
    telemetry = await log_event(session, tenant, "mcp.tool_called", now - timedelta(days=40), PERSONAL)
    agent = await log_event(session, tenant, "agent.feedback", now - timedelta(days=40), PERSONAL)
    outbox_old = await outbox_event(session, tenant, 31, PERSONAL)
    outbox_recent = await outbox_event(session, tenant, 29, PERSONAL)

    assert await retention.remove_event_personal_details(session, p_limit=100) == 2

    data, removed_at = await log_row(session, old)
    assert (data, removed_at is not None) == (SCRUBBED, True)
    payload, removed_at = await outbox_row(session, outbox_old)
    assert (payload, removed_at is not None) == (SCRUBBED, True)
    for sequence in (recent, telemetry, agent):
      assert await log_row(session, sequence) == (PERSONAL, None)
    assert await outbox_row(session, outbox_recent) == (PERSONAL, None)
    # None is left: the next call answers 0.
    assert await retention.remove_event_personal_details(session, p_limit=100) == 0

  @pytest.mark.asyncio
  async def test_takes_at_most_p_limit_rows_of_each_table_oldest_first(self, session: AsyncSession, tenant: Tenant) -> None:
    await force_rescanning_plan(session)
    now = datetime.now(UTC)
    oldest = await log_event(session, tenant, "invoice.sent", now - timedelta(days=50), PERSONAL)
    newer = await log_event(session, tenant, "invoice.sent", now - timedelta(days=40), PERSONAL)
    outbox_oldest = await outbox_event(session, tenant, 50, PERSONAL)
    outbox_newer = await outbox_event(session, tenant, 40, PERSONAL)

    assert await retention.remove_event_personal_details(session, p_limit=1) == 2
    assert (await log_row(session, oldest))[0] == SCRUBBED
    assert (await log_row(session, newer))[0] == PERSONAL
    assert (await outbox_row(session, outbox_oldest))[0] == SCRUBBED
    assert (await outbox_row(session, outbox_newer))[0] == PERSONAL
    assert await retention.remove_event_personal_details(session, p_limit=1) == 2
    assert await retention.remove_event_personal_details(session, p_limit=1) == 0

  @pytest.mark.asyncio
  async def test_leaves_an_outbox_event_whose_delivery_is_still_live(self, session: AsyncSession, tenant: Tenant) -> None:
    live = await outbox_event(session, tenant, 31, PERSONAL)
    done = await outbox_event(session, tenant, 31, PERSONAL)
    await session.execute(
      text("INSERT INTO event_deliveries (outbox_id, consumer_id, status) VALUES (:live, 'webhooks', 'pending'), (:done, 'webhooks', 'dead')"),
      {"live": live, "done": done},
    )
    assert await retention.remove_event_personal_details(session, p_limit=100) == 1
    assert await outbox_row(session, live) == (PERSONAL, None)
    assert (await outbox_row(session, done))[0] == SCRUBBED

  @pytest.mark.parametrize("p_limit", [0, 10001])
  @pytest.mark.asyncio
  async def test_refuses_a_limit_outside_1_to_10000(self, session: AsyncSession, p_limit: int) -> None:
    with pytest.raises(retention.InvalidParameterValue, match="p_limit must be between 1 and 10000"):
      await retention.remove_event_personal_details(session, p_limit=p_limit)


def utc_midnight(days_ago: int) -> datetime:
  today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
  return today - timedelta(days=days_ago)


async def rolled_rows(session: AsyncSession, table: str, day: datetime) -> list[dict[str, Any]]:
  rows = await session.execute(text(f"SELECT * FROM {table} WHERE day = :d ORDER BY 2, 3, 4, 5, 6"), {"d": day.date()})
  return [dict(r._mapping) for r in rows]


class TestRollupAgentTelemetry:
  @pytest.mark.asyncio
  async def test_counts_one_whole_utc_day_by_label_client_and_outcome_and_marks_it_rolled(self, session: AsyncSession, tenant: Tenant) -> None:
    day = utc_midnight(3)
    calls = [
      # (minutes into the day, tool, client, success, extra)
      (60, "gnubok_list_invoices", "Claude-Code/1.2", True, {"latencyMs": "100"}),
      (70, "gnubok_create_invoice", "claude-code", False, {"latencyMs": "300", "errorKind": "validation", "errorCode": "VALIDATION_ERROR"}),
      (150, "gnubok_list_invoices", "claude-code", True, {"latencyMs": "200"}),  # 80 min of silence: a new session
      (160, "Not A Tool!", "Cursor", True, {}),
      (170, "whatever", "zed-editor", False, {"errorKind": "unknown_tool"}),
    ]
    for minutes, tool, client, success, extra in calls:
      await log_event(
        session,
        tenant,
        "mcp.tool_called",
        day + timedelta(minutes=minutes),
        {"tool": tool, "client": client, "success": success, "actorId": "key-1", "actorType": "api_key", **extra},
      )
    await log_event(session, tenant, "agent.feedback", day + timedelta(hours=5), {"toolName": "my own words", "sentiment": "negative", "actorId": "key-1"})
    await log_event(session, tenant, "invoice.sent", day + timedelta(hours=5), PERSONAL)  # not telemetry
    await log_event(session, tenant, "mcp.tool_called", day + timedelta(days=1, hours=1), {"tool": "gnubok_next_day", "actorId": "key-1"})

    assert await retention.rollup_agent_telemetry(session, p_since=day, p_max_days=1) == 1

    daily = {
      (r["event_type"], r["name"], r["client"], r["outcome"], r["error_kind"], r["error_code"]): r
      for r in await rolled_rows(session, "agent_telemetry_daily", day)
    }
    assert set(daily) == {
      ("mcp.tool_called", "gnubok_list_invoices", "claude-code", "ok", "", ""),
      ("mcp.tool_called", "gnubok_create_invoice", "claude-code", "error", "validation", "VALIDATION_ERROR"),
      ("mcp.tool_called", "(other)", "cursor", "ok", "", ""),
      ("mcp.tool_called", "(unknown_tool)", "zed", "error", "unknown_tool", ""),
      ("agent.feedback", "(other)", "(none)", "negative", "", ""),
    }
    listed = daily[("mcp.tool_called", "gnubok_list_invoices", "claude-code", "ok", "", "")]
    assert (listed["events"], listed["actors"], listed["companies"], listed["actor_type"], listed["latency_ms_p50"], listed["latency_ms_p95"]) == (
      2,
      1,
      1,
      "api_key",
      100,
      200,
    )

    transitions = [
      (r["client"], r["from_tool"], r["from_outcome"], r["to_tool"], r["to_outcome"], r["transitions"])
      for r in await rolled_rows(session, "agent_tool_transitions_daily", day)
    ]
    assert sorted(transitions) == sorted(
      [
        ("claude-code", "(start)", "", "gnubok_list_invoices", "ok", 2),
        ("claude-code", "gnubok_list_invoices", "ok", "gnubok_create_invoice", "error", 1),
        ("cursor", "gnubok_list_invoices", "ok", "(other)", "ok", 1),
        ("zed", "(other)", "ok", "(unknown_tool)", "error", 1),
      ]
    )
    assert (await session.execute(text("SELECT count(*) FROM agent_telemetry_rollup_days WHERE day = :d"), {"d": day.date()})).scalar_one() == 1
    # The next call takes the next day, never the same one twice.
    assert await retention.rollup_agent_telemetry(session, p_since=day, p_max_days=1) == 1
    assert [r["name"] for r in await rolled_rows(session, "agent_telemetry_daily", day + timedelta(days=1))] == ["gnubok_next_day"]

  @pytest.mark.asyncio
  async def test_never_rolls_today_and_starts_at_the_first_whole_day_after_p_since(self, session: AsyncSession) -> None:
    yesterday = utc_midnight(1)
    assert await retention.rollup_agent_telemetry(session, p_since=yesterday - timedelta(hours=1), p_max_days=400) == 1
    days = (
      (await session.execute(text("SELECT day FROM agent_telemetry_rollup_days WHERE day >= :d ORDER BY day"), {"d": (yesterday - timedelta(days=1)).date()}))
      .scalars()
      .all()
    )
    assert days == [yesterday.date()]
    assert await retention.rollup_agent_telemetry(session, p_since=yesterday, p_max_days=400) == 0

  @pytest.mark.parametrize("p_max_days", [0, 401])
  @pytest.mark.asyncio
  async def test_refuses_max_days_outside_1_to_400(self, session: AsyncSession, p_max_days: int) -> None:
    with pytest.raises(retention.InvalidParameterValue, match="p_max_days must be between 1 and 400"):
      await retention.rollup_agent_telemetry(session, p_since=utc_midnight(2), p_max_days=p_max_days)

  @pytest.mark.asyncio
  async def test_leaves_the_statement_timeout_as_it_found_it(self, session: AsyncSession) -> None:
    await session.execute(text("SELECT set_config('statement_timeout', '7s', true)"))
    await retention.rollup_agent_telemetry(session, p_since=utc_midnight(1), p_max_days=1)
    assert (await session.execute(text("SELECT current_setting('statement_timeout')"))).scalar_one() == "7s"


class TestTheCleanupCronWithNothingReplaced:
  @pytest.mark.asyncio
  async def test_runs_all_three_steps_without_a_failure(self, session: AsyncSession, tenant: Tenant) -> None:
    now = datetime.now(UTC)
    business = await log_event(session, tenant, "invoice.sent", now - timedelta(days=31), PERSONAL)
    await log_event(session, tenant, "mcp.tool_called", now - timedelta(days=200), {"tool": "gnubok_list_invoices", "actorId": "key-1"})

    # The test transaction stands in for the per-call commits: a flush ends each call.
    result = await events_service.cleanup_event_log(session, structlog.get_logger("test"), commit=session.flush)

    assert result.failure is None
    assert result.removed_personal_details >= 1
    assert (await log_row(session, business))[0] == SCRUBBED
    assert result.deleted_telemetry >= 1
