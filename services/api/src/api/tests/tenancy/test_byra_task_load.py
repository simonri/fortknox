"""Port of src/lib/byra/tasks/__tests__/load.test.ts (11 cases), and of the wire shape (src/lib/byra/tasks/wire.ts) the
agent doors answer.

Accounted mocked getByraMembership, resolvePersonNames and the Supabase tables; here the team, its clients, the
memberships, the profiles, the rules and the ticks are rows in the migrated database. Assertions on the mock's query
shape become the rows a read must leave out. Two cases have no counterpart: Accounted answered `available: false`
while the database had no task tables (PGRST205) or no byra_task_clients_for (PGRST202) yet, and Fortknox's
migrations create both with the schema (load.py docstring, DECISIONS).
"""

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.common.dates import today_iso_stockholm
from api.common.db.context import DBContext, set_session_context
from api.models.user import User
from api.reports.forecast_calendar import start_of_iso_week
from api.teams.tasks import load as load_module
from api.teams.tasks.load import ByraTaskClient, ByraTaskMember, load_byra_tasks_for_agent, load_byra_tasks_page, requested_week_start
from api.teams.tasks.week import OwnerFilter
from api.teams.tasks.wire import byra_task_week_wire, owner_filter_of
from api.tests.fixtures.pg import insert_company_member, insert_user
from api.tests.tenancy.conftest import make_company, new_team
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@dataclass
class Firm:
  team_id: UUID
  sara: User
  johan: UUID
  gone: UUID
  alfa: UUID
  beta: UUID
  gamma: UUID


async def profile(session: AsyncSession, user_id: UUID, name: str) -> None:
  await session.execute(
    text("INSERT INTO profiles (id, email, full_name) VALUES (:u, :e, :n) ON CONFLICT (id) DO UPDATE SET full_name = EXCLUDED.full_name"),
    {"u": user_id, "e": f"{user_id}@test.invalid", "n": name},
  )


async def insert_rule(session: AsyncSession, team_id: UUID, company_id: UUID, assignee: UUID, **fields: Any) -> UUID:
  await set_session_context(session, DBContext())
  rule_id = uuid4()
  row = {"title": "Leverantörsreskontra", "weekday": 4, "starts_on": "2026-01-01", "ended_on": None, **fields}
  await session.execute(
    text("""
      INSERT INTO byra_task_rules (id, team_id, company_id, title, cadence, weekday, assignee_user_id, starts_on, ended_on)
      VALUES (:id, :t, :c, :title, 'weekly', :weekday, :a, CAST(CAST(:starts_on AS text) AS date), CAST(CAST(:ended_on AS text) AS date))
    """),
    {"id": rule_id, "t": team_id, "c": company_id, "a": assignee, **row},
  )
  return rule_id


@pytest_asyncio.fixture
async def firm(session: AsyncSession, user: User) -> Firm:
  """Sara (the test user) and Johan in a byrå team with the clients Alfa and Beta, as load.test.ts seeds them."""
  sara = user
  johan = await insert_user(session)
  client_user = await insert_user(session)
  gone = await insert_user(session)
  await profile(session, sara.id, "Sara Lind")
  await profile(session, johan, "Johan Berg")
  await profile(session, gone, "Gunnar Gone")
  team_id = await new_team(session, sara, kind="byra", role="member")
  await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'member')"), {"t": team_id, "u": johan})
  beta = await make_company(session, sara, name="Beta", role="admin", active=False, team_id=team_id)
  alfa = await make_company(session, sara, name="Alfa", role="admin", active=False, team_id=team_id)
  await session.execute(text("UPDATE company_settings SET company_name = 'Beta Bygg AB' WHERE company_id = :c"), {"c": beta})
  await session.execute(text("INSERT INTO company_settings (company_id, company_name) VALUES (:c, 'Beta Bygg AB') ON CONFLICT DO NOTHING"), {"c": beta})
  await insert_company_member(session, alfa, johan, "member")
  # A viewer of a client reads its tasks but owns and ticks none.
  await insert_company_member(session, beta, johan, "viewer")
  # The client's own user: a company member outside the team reaches nothing here.
  await insert_company_member(session, beta, client_user, "owner")
  # A client of the team Sara is not a member of: not hers to see.
  gamma = await make_company(session, johan, name="Gamma", role="owner", active=False, team_id=team_id)
  return Firm(team_id, sara, johan, gone, alfa, beta, gamma)


class TestLoadByraTasksPage:
  async def test_is_none_outside_every_byra_team(self, session: AsyncSession, user: User) -> None:
    assert await load_byra_tasks_page(session, user.id) is None

  async def test_reads_the_teams_clients_by_display_name_the_members_with_what_each_reaches_and_the_rules_in_force(
    self, session: AsyncSession, firm: Firm
  ) -> None:
    r1 = await insert_rule(session, firm.team_id, firm.alfa, firm.johan)
    # Ended within the days shown: it lays out its own days, but is no rule in force.
    await insert_rule(session, firm.team_id, firm.alfa, firm.johan, ended_on=(date.fromisoformat(today_iso_stockholm()) - timedelta(days=2)).isoformat())
    # A rule of a client Sara does not reach.
    await insert_rule(session, firm.team_id, firm.gamma, firm.johan)
    # A tick by someone who has left the team since.
    last_thursday = start_of_iso_week(today_iso_stockholm())
    await session.execute(
      text("INSERT INTO byra_task_completions (rule_id, team_id, company_id, occurrence_date, done_by) VALUES (:r, :t, :c, CAST(:d AS date) - 4, :u)"),
      {"r": r1, "t": firm.team_id, "c": firm.alfa, "d": date.fromisoformat(last_thursday), "u": firm.gone},
    )
    await set_session_context(session, DBContext(user_id=firm.sara.id, actor_type="user"))

    data = await load_byra_tasks_page(session, firm.sara.id)
    assert data is not None
    assert data.clients == [ByraTaskClient(str(firm.alfa), "Alfa"), ByraTaskClient(str(firm.beta), "Beta Bygg AB")]
    # The caller first, then by name; the client's own user is no member.
    assert data.members == [
      ByraTaskMember(str(firm.sara.id), "Sara Lind", [str(firm.alfa), str(firm.beta)]),
      ByraTaskMember(str(firm.johan), "Johan Berg", [str(firm.alfa)]),
    ]
    # Whoever ticked a task shown is named too, also after leaving the team.
    assert data.names == {str(firm.sara.id): "Sara Lind", str(firm.johan): "Johan Berg", str(firm.gone): "Gunnar Gone"}
    # Only the rule in force is listed; the ended one still lays out its own days.
    assert [(r["id"], r["companyName"], r["ownerId"]) for r in data.rules] == [(str(r1), "Alfa", str(firm.johan))]
    assert data.available is True
    assert data.team == {"id": str(firm.team_id), "name": "Byrån"}
    assert data.role == "member"
    assert all(t.company_id != str(firm.gamma) for day in data.week.days for t in day.tasks)

  async def test_reads_the_ticks_of_the_shown_week_only_and_of_the_late_window_on_the_current_week(self, session: AsyncSession, firm: Firm) -> None:
    r1 = await insert_rule(session, firm.team_id, firm.alfa, firm.johan, starts_on="2099-01-01")
    for day in ("2099-02-26", "2099-03-05", "2099-03-12"):
      await session.execute(
        text("INSERT INTO byra_task_completions (rule_id, team_id, company_id, occurrence_date, done_by) VALUES (:r, :t, :c, CAST(:d AS date), :u)"),
        {"r": r1, "t": firm.team_id, "c": firm.alfa, "d": date.fromisoformat(day), "u": firm.johan},
      )
    await set_session_context(session, DBContext(user_id=firm.sara.id, actor_type="user"))
    data = await load_byra_tasks_page(session, firm.sara.id, week="2099-03-04")
    assert data is not None
    assert data.week.week_start == "2099-03-02"
    done = [t.due_date for day in data.week.days for t in day.tasks if t.done]
    assert done == ["2099-03-05"]
    assert data.week.late == []

  async def test_raises_any_failed_read(self, session: AsyncSession, firm: Firm, monkeypatch: pytest.MonkeyPatch) -> None:
    async def statement_timeout(session: AsyncSession, *_: Any) -> Any:
      async with session.begin_nested():
        await session.execute(text("DO $$ BEGIN RAISE EXCEPTION 'canceling statement due to statement timeout' USING ERRCODE = '57014'; END $$"))

    monkeypatch.setattr(load_module, "_in_slices", statement_timeout)
    await set_session_context(session, DBContext(user_id=firm.sara.id, actor_type="user"))
    with pytest.raises(DBAPIError, match="statement timeout"):
      await load_byra_tasks_page(session, firm.sara.id)


class TestLoadByraTasksForAgent:
  async def test_is_none_outside_every_byra_team(self, session: AsyncSession) -> None:
    assert await load_byra_tasks_for_agent(session, await insert_user(session)) is None

  async def test_asks_the_database_which_clients_the_keys_user_reads_keeps_the_teams_and_reads_only_those(
    self, session: AsyncSession, user: User, firm: Firm
  ) -> None:
    r1 = await insert_rule(session, firm.team_id, firm.alfa, firm.johan)
    r_beta = await insert_rule(session, firm.team_id, firm.beta, firm.sara.id)
    # A client of another byrå team Sara is also in: not this team's list.
    other_team = await new_team(session, user, kind="byra", role="owner", name="Andra byrån")
    # One transaction gives both memberships the same created_at, and the earliest one is the user's byrå team.
    await session.execute(text("UPDATE team_members SET created_at = created_at + interval '1 day' WHERE team_id = :t"), {"t": other_team})
    other_client = await make_company(session, user, name="Annan AB", role="owner", active=False, team_id=other_team)
    await insert_rule(session, other_team, other_client, firm.sara.id)
    await insert_rule(session, firm.team_id, firm.gamma, firm.johan)

    data = await load_byra_tasks_for_agent(session, firm.sara.id)
    assert data is not None
    assert {c.id for c in data.clients} == {str(firm.alfa), str(firm.beta)}
    assert {r["id"] for r in data.rules} == {str(r1), str(r_beta)}
    assert data.available is True

  async def test_stays_within_the_keys_company_allowlist_whatever_case_it_spells_an_id_in(self, session: AsyncSession, firm: Firm) -> None:
    await insert_rule(session, firm.team_id, firm.alfa, firm.johan)
    r_beta = await insert_rule(session, firm.team_id, firm.beta, firm.sara.id)
    data = await load_byra_tasks_for_agent(session, firm.sara.id, restrict_to=[str(firm.beta).upper(), str(firm.gamma)])
    assert data is not None
    assert [c.id for c in data.clients] == [str(firm.beta)]
    assert [r["id"] for r in data.rules] == [str(r_beta)]

  async def test_an_empty_allowlist_reaches_no_client(self, session: AsyncSession, firm: Firm) -> None:
    await insert_rule(session, firm.team_id, firm.alfa, firm.johan)
    await insert_rule(session, firm.team_id, firm.beta, firm.sara.id)
    data = await load_byra_tasks_for_agent(session, firm.sara.id, restrict_to=[])
    assert data is not None
    assert data.clients == []
    assert data.rules == []
    assert data.members
    assert all(member.company_ids == [] for member in data.members)

  async def test_raises_any_failure_of_the_access_function(self, session: AsyncSession, firm: Firm, monkeypatch: pytest.MonkeyPatch) -> None:
    execute = session.execute

    async def timed_out(statement: Any, *args: Any, **kwargs: Any) -> Any:
      if "byra_task_clients_for" in str(statement):
        raise SQLAlchemyError("canceling statement due to statement timeout")
      return await execute(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", timed_out)
    with pytest.raises(SQLAlchemyError, match="statement timeout"):
      await load_byra_tasks_for_agent(session, firm.sara.id)


class TestRequestedWeekStart:
  async def test_is_the_monday_of_the_day_asked_for_or_of_today_for_anything_else(self) -> None:
    assert requested_week_start("2026-11-26", "2026-01-07") == "2026-11-23"
    assert requested_week_start("2026-02-31", "2026-11-26") == "2026-11-23"
    assert requested_week_start("nope", "2026-11-26") == "2026-11-23"
    assert requested_week_start(None, "2026-11-29") == "2026-11-23"


class TestWire:
  async def test_the_agent_doors_week_in_snake_case_with_names_and_the_owner_filter(self, session: AsyncSession, firm: Firm) -> None:
    r1 = await insert_rule(session, firm.team_id, firm.alfa, firm.johan)
    await insert_rule(session, firm.team_id, firm.beta, firm.sara.id, title="Avstämning")
    data = await load_byra_tasks_for_agent(session, firm.sara.id)
    assert data is not None

    everyone = byra_task_week_wire(data, owner_filter_of(None))
    assert everyone["team"] == {"id": str(firm.team_id), "name": "Byrån"}
    assert set(everyone["week"]) == {"start", "end", "label", "is_current"}
    assert set(everyone["summary"]) == {"tasks", "done", "late"}
    assert [p["user_id"] for p in everyone["people"]] == [str(firm.sara.id), str(firm.johan)]
    assert everyone["people"][0]["is_you"] is True
    assert [(r["company_name"], r["title"], r["owner_name"]) for r in everyone["rules"]] == [
      ("Alfa", "Leverantörsreskontra", "Johan Berg"),
      ("Beta Bygg AB", "Avstämning", "Sara Lind"),
    ]

    johans = byra_task_week_wire(data, owner_filter_of(str(firm.johan).upper()))
    assert [r["rule_id"] for r in johans["rules"]] == [str(r1)]
    assert all(t["owner_user_id"] == str(firm.johan) for day in johans["days"] for t in day["tasks"])
    assert owner_filter_of("none") == OwnerFilter("none")
    assert byra_task_week_wire(data, owner_filter_of("none"))["rules"] == []
