"""GET /byra/tasks, the server half of Accounted's src/app/(dashboard)/byra/tasks/page.tsx (tenancy.web.08):
loadByraTasksPage for the URL's week, in the shape ByraTasksView reads (lib/byra/tasks/load.ts ByraTasksPageData,
week.ts TaskWeek and TaskOccurrence). Accounted has no test of the page; the loader's own cases are
test_byra_task_load.py."""

from typing import Any

import httpx
import pytest
from api.common.dates import today_iso_stockholm
from api.models.user import User
from api.teams import page_endpoints as team_pages
from api.teams.tasks.week import TaskDay, TaskDone, TaskOccurrence, TaskWeek
from api.tests.tenancy.conftest import make_company, new_team
from api.tests.tenancy.test_byra_routes import anonymous
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

OCCURRENCE_KEYS = {"key", "ruleId", "companyId", "companyName", "title", "note", "dueDate", "ownerId", "done", "late"}


@pytest.mark.asyncio
class TestByraTasksPage:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/byra/tasks")).status_code == 401

  async def test_redirects_a_non_byra_user_to_the_dashboard(self, client: httpx.AsyncClient) -> None:
    assert (await client.get("/byra/tasks")).json() == {"data": {"redirect": "/"}}

  async def test_answers_the_week_with_its_rules_clients_and_members(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id = await new_team(session, user, kind="byra", role="owner", name="Siffra")
    company = await make_company(session, user, name="Alpha AB", active=False, team_id=team_id)
    today = today_iso_stockholm()
    created = await client.post(
      "/byra/tasks/rules",
      json={"company_ids": [str(company)], "title": "Stäm av banken", "cadence": "monthly", "month_day": int(today[8:10]), "assignee_user_id": str(user.id)},
    )
    assert created.status_code == 201, created.text

    data = (await client.get("/byra/tasks", params={"week": today})).json()["data"]
    assert data["redirect"] is None
    assert data["userId"] == str(user.id)
    assert data["team"] == {"id": str(team_id), "name": "Siffra"}
    assert (data["role"], data["today"], data["available"]) == ("owner", today, True)
    assert data["clients"] == [{"id": str(company), "name": "Alpha AB"}]
    assert data["members"] == [{"userId": str(user.id), "name": data["names"][str(user.id)], "companyIds": [str(company)]}]

    week = data["week"]
    assert set(week) == {"weekStart", "weekEnd", "weekLabel", "isCurrentWeek", "late", "days"}
    assert week["isCurrentWeek"] is True and week["weekStart"] <= today <= week["weekEnd"]
    assert [len(day) for day in week["days"]] == [2] * 7
    (task,) = [t for day in week["days"] for t in day["tasks"]]
    assert set(task) == OCCURRENCE_KEYS
    assert (task["companyId"], task["companyName"], task["title"], task["dueDate"], task["ownerId"], task["done"], task["late"]) == (
      str(company),
      "Alpha AB",
      "Stäm av banken",
      today,
      str(user.id),
      None,
      False,
    )

    (rule,) = data["rules"]
    assert task["ruleId"] == rule["id"]
    assert (rule["company_id"], rule["companyName"], rule["ownerId"], rule["assignee_user_id"], rule["cadence"], rule["month_day"]) == (
      str(company),
      "Alpha AB",
      str(user.id),
      str(user.id),
      "monthly",
      int(today[8:10]),
    )

  async def test_a_repeated_week_param_reads_as_this_week(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await new_team(session, user, kind="byra")
    data = (await client.get("/byra/tasks?week=2020-01-06&week=2020-01-13")).json()["data"]
    assert data["week"]["isCurrentWeek"] is True
    assert (await client.get("/byra/tasks", params={"week": "2020-01-08"})).json()["data"]["week"]["weekStart"] == "2020-01-06"


def test_an_occurrence_is_camel_cased_with_its_tick() -> None:
  done = TaskOccurrence(
    key="r:2026-01-05",
    rule_id="r",
    company_id="c",
    company_name="Alpha AB",
    title="T",
    note=None,
    due_date="2026-01-05",
    owner_id=None,
    done=TaskDone(by_id="u", at="2026-01-05T08:00:00Z"),
    late=False,
  )
  week = TaskWeek(
    week_start="2026-01-05", week_end="2026-01-11", week_label="2026-W02", is_current_week=False, late=[], days=[TaskDay(date="2026-01-05", tasks=[done])]
  )
  data: Any = type("Data", (), {})()
  for name, value in {
    "user_id": "u",
    "team": {"id": "t", "name": "Siffra"},
    "role": "member",
    "today": "2026-01-08",
    "week": week,
    "rules": [],
    "clients": [],
    "members": [],
    "names": {},
    "available": True,
  }.items():
    setattr(data, name, value)
  wire = team_pages.byra_tasks_page_json(data)
  assert wire["week"]["days"][0]["tasks"][0]["done"] == {"byId": "u", "at": "2026-01-05T08:00:00Z"}
  assert wire["week"]["weekLabel"] == "2026-W02"
