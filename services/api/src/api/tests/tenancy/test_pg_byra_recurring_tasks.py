"""Port of tests/pg/byra-recurring-tasks.pg.test.ts (20261129114731_byra_recurring_tasks.sql): a byrå's recurring tasks
per client company and the ticks on them. The access rule is tried as every role there is: the byrå team's owner, admin
and member, a member limited to one client, the client's own user outside the team, a member of another byrå, and the
service role; through every write path (insert, update, end, reschedule, tick, untick).

What the table guards enforce is tried with SQL as the user (`as_user`). What RLS and the missing grants enforced is the
predicates and doors of api.teams.tasks.write (PLAN 4.1 step 4), so those cases go through them: a row RLS hid is
NOT_FOUND, an insert its WITH CHECK refused is FORBIDDEN, and what no session had a grant for (deleting a rule, editing a
tick) is what no door does. Dropped: "anon has no grant on either table" (no database roles).
"""

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.js_error import UNDEFINED, database_error_fields
from api.companies.create_company import sync_team_to_company
from api.companies.member_company_access import set_team_member_companies
from api.teams.tasks.schedule import TaskSchedule
from api.teams.tasks.schemas import TaskRuleUpdateInput
from api.teams.tasks.write import (
  READ_POLICY,
  RescheduleRefused,
  TaskWriteResult,
  TaskWriteScope,
  end_task_rule,
  reschedule_byra_task_rule,
  set_task_done,
  update_task_rule,
)
from api.tests.fixtures.pg import as_user, insert_company, insert_company_member, insert_user, refused, scalar, swedish_today
from api.tests.tenancy.conftest import new_team
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# A Thursday, which the weekly rules fall due on.
THURSDAY = "2026-11-26"


@dataclass
class Byra:
  team_id: UUID
  owner: UUID
  admin: UUID
  member: UUID
  limited: UUID
  limited_team_member: UUID
  client_user: UUID
  client_a: UUID
  client_b: UUID

  @property
  def clients(self) -> list[UUID]:
    return sorted([self.client_a, self.client_b])


async def insert_team_member(session: AsyncSession, team_id: UUID, role: str = "member", *, user_id: UUID | None = None, all_companies: bool = True) -> UUID:
  user_id = user_id or await insert_user(session)
  await session.execute(
    text("INSERT INTO team_members (team_id, user_id, role, all_companies) VALUES (:t, :u, :r, :all)"),
    {"t": team_id, "u": user_id, "r": role, "all": all_companies},
  )
  return user_id


async def insert_client(session: AsyncSession, team_id: UUID, client_user: UUID) -> UUID:
  """A client company owned by its own user (a direct membership), then reached by the team sync."""
  company_id = await insert_company(session, client_user, name="Klient AB", team_id=team_id)
  await insert_company_member(session, company_id, client_user)
  await sync_team_to_company(session, company_id, team_id)
  return company_id


async def seed_byra(session: AsyncSession) -> Byra:
  owner = await insert_user(session)
  team_id = await new_team(session, owner, kind="byra")
  admin = await insert_team_member(session, team_id, "admin")
  member = await insert_team_member(session, team_id)
  limited = await insert_team_member(session, team_id, all_companies=False)
  limited_team_member = await scalar(session, "SELECT id FROM team_members WHERE team_id = :t AND user_id = :u", t=team_id, u=limited)
  client_user = await insert_user(session)
  client_a, client_b = await insert_client(session, team_id, client_user), await insert_client(session, team_id, client_user)
  await set_team_member_companies(session, limited_team_member, [str(client_a)])
  return Byra(team_id, owner, admin, member, limited, limited_team_member, client_user, client_a, client_b)


async def seed_rule(session: AsyncSession, b: Byra, company_id: UUID, assignee: UUID | None = None) -> UUID:
  """A weekly rule written outside a session (the guards still run)."""
  return await scalar(
    session,
    """
      INSERT INTO byra_task_rules (team_id, company_id, title, cadence, weekday, assignee_user_id, starts_on)
      VALUES (:t, :c, 'Leverantörsreskontra', 'weekly', 4, :a, '2026-11-01') RETURNING id
    """,
    t=b.team_id,
    c=company_id,
    a=assignee or b.member,
  )


async def seed_tick(session: AsyncSession, rule_id: UUID, done_by: UUID) -> None:
  await session.execute(
    text("""
      INSERT INTO byra_task_completions (rule_id, team_id, company_id, occurrence_date, done_by)
      SELECT id, team_id, company_id, :d, :u FROM byra_task_rules WHERE id = :r
    """),
    {"r": rule_id, "d": date.fromisoformat(THURSDAY), "u": done_by},
  )


async def visible(session: AsyncSession, table: str, user_id: UUID, team_id: UUID) -> list[UUID]:
  """The clients whose rows of the table the user reads."""
  async with as_user(session, user_id):
    rows = await session.execute(text(f"SELECT company_id FROM {table} WHERE team_id = :t AND {READ_POLICY}"), {"t": team_id})
    return sorted(rows.scalars())


async def visible_rules(session: AsyncSession, user_id: UUID, b: Byra) -> list[UUID]:
  return await visible(session, "byra_task_rules", user_id, b.team_id)


async def insert_rule(session: AsyncSession, b: Byra, company_id: UUID, assignee: UUID | None) -> Any:
  """The insert as the caller, naming the byrå's owner as its creator."""
  return (
    await session.execute(
      text("""
        INSERT INTO byra_task_rules (team_id, company_id, title, cadence, month_day, assignee_user_id, created_by)
        VALUES (:t, :c, 'Lönespecar', 'monthly', 15, :a, :owner) RETURNING id, created_by
      """),
      {"t": b.team_id, "c": company_id, "a": assignee, "owner": b.owner},
    )
  ).one()


async def insert_refused(session: AsyncSession, user_id: UUID | None, b: Byra, company_id: UUID, assignee: UUID | None) -> str | None:
  """The SQLSTATE the insert is refused with, as the user or (None) the service role."""
  if user_id is None:
    async with refused(session) as refusal:
      await insert_rule(session, b, company_id, assignee)
    return refusal.sqlstate
  async with as_user(session, user_id), refused(session) as refusal:
    await insert_rule(session, b, company_id, assignee)
  return refusal.sqlstate


async def update_refused(session: AsyncSession, user_id: UUID, rule_id: UUID, assignment: str, **params: Any) -> str | None:
  async with as_user(session, user_id), refused(session) as refusal:
    await session.execute(text(f"UPDATE byra_task_rules SET {assignment} WHERE id = :id"), {"id": rule_id, **params})
  return refusal.sqlstate


async def rule(session: AsyncSession, rule_id: UUID) -> Any:
  return (await session.execute(text("SELECT * FROM byra_task_rules WHERE id = :id"), {"id": rule_id})).one()


async def ticks(session: AsyncSession, rule_id: UUID) -> list[Any]:
  return list((await session.execute(text("SELECT * FROM byra_task_completions WHERE rule_id = :r"), {"r": rule_id})).all())


async def rename(session: AsyncSession, b: Byra, user_id: UUID, rule_id: UUID, title: str) -> TaskWriteResult:
  change = TaskRuleUpdateInput(title=title, note=UNDEFINED, assignee_user_id=UNDEFINED, schedule=UNDEFINED)
  async with as_user(session, user_id):
    return await update_task_rule(session, TaskWriteScope(str(b.team_id), str(user_id)), str(rule_id), change)


async def set_done(session: AsyncSession, b: Byra, user_id: UUID, rule_id: UUID, done: bool) -> TaskWriteResult:
  async with as_user(session, user_id):
    return await set_task_done(session, TaskWriteScope(str(b.team_id), str(user_id)), str(rule_id), THURSDAY, done)


class TestWhoReadsAByraTask:
  async def test_the_team_members_who_reach_the_client_and_nobody_else(self, session: AsyncSession) -> None:
    b, other = await seed_byra(session), await seed_byra(session)
    await seed_rule(session, b, b.client_a)
    await seed_rule(session, b, b.client_b)
    await seed_rule(session, other, other.client_a)

    for user_id in (b.owner, b.admin, b.member):
      assert await visible_rules(session, user_id, b) == b.clients
    # Limited to client A by set_team_member_companies.
    assert await visible_rules(session, b.limited, b) == [b.client_a]
    # The client's own user is a member of both companies, but not of the byrå team.
    assert await visible_rules(session, b.client_user, b) == []
    # A member of another byrå.
    assert await visible_rules(session, other.member, b) == []

  async def test_follows_a_change_of_the_limited_members_clients(self, session: AsyncSession) -> None:
    b = await seed_byra(session)
    await seed_rule(session, b, b.client_a)
    await seed_rule(session, b, b.client_b)
    await set_team_member_companies(session, b.limited_team_member, [str(b.client_b)])
    assert await visible_rules(session, b.limited, b) == [b.client_b]
    await set_team_member_companies(session, b.limited_team_member, None)
    assert await visible_rules(session, b.limited, b) == b.clients

  async def test_ticks_follow_the_same_rule(self, session: AsyncSession) -> None:
    b = await seed_byra(session)
    for client in (b.client_a, b.client_b):
      await seed_tick(session, await seed_rule(session, b, client), b.member)
    assert await visible(session, "byra_task_completions", b.member, b.team_id) == b.clients
    assert await visible(session, "byra_task_completions", b.limited, b.team_id) == [b.client_a]
    assert await visible(session, "byra_task_completions", b.client_user, b.team_id) == []


class TestWhoWritesAByraTask:
  async def test_a_member_creates_one_for_a_client_they_reach_named_as_its_creator_whatever_they_send(self, session: AsyncSession) -> None:
    b = await seed_byra(session)
    for user_id in (b.member, b.limited):
      async with as_user(session, user_id):
        assert (await insert_rule(session, b, b.client_a, user_id)).created_by == user_id

  async def test_a_rule_written_from_a_session_starts_today_and_in_force_whatever_days_are_sent(self, session: AsyncSession) -> None:
    b = await seed_byra(session)
    async with swedish_today(session, date(2099, 3, 4)), as_user(session, b.member):
      row = (
        await session.execute(
          text("""
            INSERT INTO byra_task_rules (team_id, company_id, title, cadence, weekday, assignee_user_id, starts_on, ended_on)
            VALUES (:t, :c, 'Reskontra', 'weekly', 4, :a, '2020-01-01', '2020-06-01') RETURNING starts_on, ended_on
          """),
          {"t": b.team_id, "c": b.client_a, "a": b.member},
        )
      ).one()
    assert (row.starts_on, row.ended_on) == (date(2099, 3, 4), None)

  async def test_a_viewer_in_the_client_reads_its_tasks_but_writes_none_and_cannot_own_one(self, session: AsyncSession) -> None:
    b = await seed_byra(session)
    viewer = await insert_user(session)
    # A direct viewer membership on client A first: the team sync then leaves it as it is.
    await insert_company_member(session, b.client_a, viewer, "viewer")
    await insert_team_member(session, b.team_id, user_id=viewer)
    rule_a = await seed_rule(session, b, b.client_a)
    await seed_rule(session, b, b.client_b)

    assert await visible_rules(session, viewer, b) == b.clients
    assert await insert_refused(session, viewer, b, b.client_a, None) == "42501"
    async with as_user(session, viewer):
      await insert_rule(session, b, b.client_b, viewer)
    ticked = await set_done(session, b, viewer, rule_a, True)
    assert (ticked["ok"], ticked["code"], await ticks(session, rule_a)) == (False, "FORBIDDEN", [])
    assert (await rename(session, b, viewer, rule_a, "X"))["ok"] is False
    assert (await rule(session, rule_a)).title == "Leverantörsreskontra"
    assert await insert_refused(session, b.member, b, b.client_a, viewer) == "22023"

  async def test_an_accounts_hard_delete_keeps_its_rules_and_ticks_who_goes_when_stays(self, session: AsyncSession) -> None:
    b = await seed_byra(session)
    gone = await insert_team_member(session, b.team_id)
    in_force, ended = await seed_rule(session, b, b.client_a, gone), await seed_rule(session, b, b.client_b, gone)
    created = await scalar(
      session,
      """
        INSERT INTO byra_task_rules (team_id, company_id, title, cadence, weekday, assignee_user_id, created_by)
        VALUES (:t, :c, 'Reskontra', 'weekly', 4, :u, :u) RETURNING id
      """,
      t=b.team_id,
      c=b.client_a,
      u=gone,
    )
    await seed_tick(session, in_force, gone)
    await session.execute(text("UPDATE byra_task_rules SET ended_on = now()::date WHERE id = :id"), {"id": ended})
    [before] = await ticks(session, in_force)
    assert before.done_by == gone

    await session.execute(text("DELETE FROM users WHERE id = :id"), {"id": gone})

    for rule_id in (in_force, ended, created):
      row = await rule(session, rule_id)
      assert (row.created_by, row.assignee_user_id) == (None, None)
    [after] = await ticks(session, in_force)
    assert (after.done_by, after.done_at) == (None, before.done_at)

  async def test_refuses_a_client_the_caller_does_not_reach(self, session: AsyncSession) -> None:
    b, other = await seed_byra(session), await seed_byra(session)
    assert await insert_refused(session, b.limited, b, b.client_b, b.limited) == "42501"
    assert await insert_refused(session, b.client_user, b, b.client_a, None) == "42501"
    assert await insert_refused(session, other.owner, b, b.client_a, None) == "42501"

  async def test_refuses_a_company_that_is_not_a_client_of_the_team_also_for_the_service_role(self, session: AsyncSession) -> None:
    b, other = await seed_byra(session), await seed_byra(session)
    assert await insert_refused(session, None, b, other.client_a, None) == "22023"

  async def test_takes_an_owner_only_among_the_team_members_who_reach_the_client(self, session: AsyncSession) -> None:
    b, other = await seed_byra(session), await seed_byra(session)
    # The limited member does not reach client B.
    assert await insert_refused(session, b.member, b, b.client_b, b.limited) == "22023"
    # The client's own user reaches the company but is not in the team.
    assert await insert_refused(session, b.member, b, b.client_a, b.client_user) == "22023"
    # A member of another byrå.
    assert await insert_refused(session, b.member, b, b.client_a, other.member) == "22023"
    # Changing the owner later is held to the same rule.
    rule_id = await seed_rule(session, b, b.client_b)
    assert await update_refused(session, b.admin, rule_id, "assignee_user_id = :a", a=b.limited) == "22023"

  async def test_keeps_an_owner_who_lost_the_client_when_something_else_changes(self, session: AsyncSession) -> None:
    b = await seed_byra(session)
    rule_id = await seed_rule(session, b, b.client_a, b.limited)
    await set_team_member_companies(session, b.limited_team_member, [str(b.client_b)])
    result = await rename(session, b, b.member, rule_id, "Reskontra")
    assert result["ok"] is True, result
    row = await rule(session, rule_id)
    assert (row.title, row.assignee_user_id) == ("Reskontra", b.limited)

  async def test_never_changes_a_rules_team_client_schedule_or_start(self, session: AsyncSession) -> None:
    b = await seed_byra(session)
    rule_id = await seed_rule(session, b, b.client_a)
    for assignment in (f"company_id = '{b.client_b}'", "cadence = 'monthly', weekday = NULL, month_day = 3", "weekday = 5", "starts_on = starts_on - 7"):
      assert await update_refused(session, b.member, rule_id, assignment) == "22023", assignment

  async def test_ends_a_rule_on_the_day_it_is_ended_and_takes_no_change_after_that(self, session: AsyncSession) -> None:
    b = await seed_byra(session)
    rule_id = await seed_rule(session, b, b.client_a)
    async with swedish_today(session, date(2099, 12, 3)):
      await session.execute(text("UPDATE byra_task_rules SET ended_on = '2026-12-01' WHERE id = :id"), {"id": rule_id})
    assert (await rule(session, rule_id)).ended_on == date(2099, 12, 3)
    assert await update_refused(session, b.member, rule_id, "title = 'Ny'") == "22023"

  async def test_a_rule_is_never_deleted_from_a_user_session(self, session: AsyncSession) -> None:
    b = await seed_byra(session)
    rule_id = await seed_rule(session, b, b.client_a)
    today = await scalar(session, "SELECT public.stockholm_today()")
    async with as_user(session, b.owner):
      removed = await end_task_rule(session, TaskWriteScope(str(b.team_id), str(b.owner)), str(rule_id), today.isoformat())
    assert removed["ok"] is True, removed
    assert (await rule(session, rule_id)).ended_on == today

  async def test_refuses_every_write_to_a_client_the_caller_does_not_reach(self, session: AsyncSession) -> None:
    b = await seed_byra(session)
    rule_id = await seed_rule(session, b, b.client_b)
    for user_id in (b.limited, b.client_user):
      result = await rename(session, b, user_id, rule_id, "X")
      assert (result["ok"], result["code"]) == (False, "NOT_FOUND")
    assert (await rule(session, rule_id)).title == "Leverantörsreskontra"


async def reschedule(session: AsyncSession, user_id: UUID, rule_id: UUID, assignee: UUID) -> str:
  async with as_user(session, user_id), session.begin_nested():
    return await reschedule_byra_task_rule(
      session,
      rule_id=str(rule_id),
      title="Reskontra",
      note="Ring först",
      assignee_user_id=str(assignee),
      schedule=TaskSchedule(cadence="weekly", weekday=2, month_day=None),
      created_by=None,
      as_user=True,
    )


async def reschedule_refused(session: AsyncSession, user_id: UUID, rule_id: UUID, assignee: UUID) -> str | None:
  with pytest.raises((RescheduleRefused, DBAPIError)) as raised:
    await reschedule(session, user_id, rule_id, assignee)
  if isinstance(raised.value, RescheduleRefused):
    return raised.value.sqlstate
  fields = database_error_fields(raised.value)
  return fields["code"] if fields else None


class TestRescheduleByraTaskRule:
  async def test_ends_the_rule_today_and_starts_its_successor_today_in_one_go(self, session: AsyncSession) -> None:
    b = await seed_byra(session)
    rule_id = await seed_rule(session, b, b.client_a)
    async with swedish_today(session, date(2099, 12, 1)):
      new_id = await reschedule(session, b.member, rule_id, b.member)
    assert (await rule(session, rule_id)).ended_on == date(2099, 12, 1)
    successor = await rule(session, UUID(new_id))
    assert (successor.ended_on, successor.starts_on, successor.weekday, successor.title, successor.note) == (
      None,
      date(2099, 12, 1),
      2,
      "Reskontra",
      "Ring först",
    )

  async def test_reaches_only_a_rule_the_caller_reaches_and_refuses_an_ended_rule(self, session: AsyncSession) -> None:
    b = await seed_byra(session)
    rule_id = await seed_rule(session, b, b.client_b)
    assert await reschedule_refused(session, b.limited, rule_id, b.limited) == "P0002"
    assert await reschedule_refused(session, b.client_user, rule_id, b.member) == "P0002"
    await session.execute(text("UPDATE byra_task_rules SET ended_on = now()::date WHERE id = :id"), {"id": rule_id})
    assert await reschedule_refused(session, b.member, rule_id, b.member) == "22023"

  async def test_holds_the_successors_owner_to_the_same_rule(self, session: AsyncSession) -> None:
    b = await seed_byra(session)
    rule_id = await seed_rule(session, b, b.client_b)
    assert await reschedule_refused(session, b.member, rule_id, b.limited) == "22023"
    # In one go: the rule is still in force.
    assert (await rule(session, rule_id)).ended_on is None


class TestTicks:
  async def tick(self, session: AsyncSession, b: Byra, rule_id: UUID) -> Any:
    """The insert as the caller, naming another team, client, person and time."""
    return (
      await session.execute(
        text("""
          INSERT INTO byra_task_completions (rule_id, team_id, company_id, occurrence_date, done_by, done_at)
          VALUES (:r, :t, :c, :d, :u, '2020-01-01T00:00:00Z')
          RETURNING done_by, team_id, company_id, now() - done_at AS age
        """),
        {"r": rule_id, "t": uuid4(), "c": b.client_b, "d": date.fromisoformat(THURSDAY), "u": b.owner},
      )
    ).one()

  async def test_names_the_caller_and_now_and_takes_team_and_client_from_the_rule_whatever_is_sent(self, session: AsyncSession) -> None:
    b = await seed_byra(session)
    rule_id = await seed_rule(session, b, b.client_a)
    async with as_user(session, b.limited):
      row = await self.tick(session, b, rule_id)
    assert (row.done_by, row.team_id, row.company_id) == (b.limited, b.team_id, b.client_a)
    assert row.age < timedelta(minutes=1)

  async def test_refuses_a_tick_on_a_rule_the_caller_does_not_reach_and_a_second_tick_of_the_same_day(self, session: AsyncSession) -> None:
    b = await seed_byra(session)
    rule_b = await seed_rule(session, b, b.client_b)
    for user_id in (b.limited, b.client_user):
      assert (await set_done(session, b, user_id, rule_b, True))["code"] == "NOT_FOUND"
    assert await ticks(session, rule_b) == []
    await seed_tick(session, rule_b, b.member)
    async with as_user(session, b.admin), refused(session) as refusal:
      await self.tick(session, b, rule_b)
    assert refusal.sqlstate == "23505"

  async def test_an_untick_reaches_only_the_ticks_the_caller_reaches_a_tick_is_never_edited_from_a_session(self, session: AsyncSession) -> None:
    b = await seed_byra(session)
    rule_b = await seed_rule(session, b, b.client_b)
    await seed_tick(session, rule_b, b.member)

    assert (await set_done(session, b, b.limited, rule_b, False))["code"] == "NOT_FOUND"
    # Ticking a done day again keeps who did it.
    assert (await set_done(session, b, b.owner, rule_b, True))["ok"] is True
    assert [tick.done_by for tick in await ticks(session, rule_b)] == [b.member]
    assert (await set_done(session, b, b.member, rule_b, False))["ok"] is True
    assert await ticks(session, rule_b) == []
