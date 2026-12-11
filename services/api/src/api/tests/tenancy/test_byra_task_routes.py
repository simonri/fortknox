"""Ports of the byrå task route tests (tenancy.api.05):

- src/app/api/byra/tasks/rules/__tests__/route.test.ts (9)
- src/app/api/byra/tasks/rules/[id]/__tests__/route.test.ts (15)
- src/app/api/byra/tasks/rules/[id]/done/[date]/__tests__/route.test.ts (10)

Accounted mocked requireAuth, getByraMembership and a Supabase table mock; here the byrå team, its clients, the
memberships and the rules are rows in the migrated database and the requests run through the real routes as the test
user. Assertions on the mock's query shape (`.eq('team_id', ...)`, `.is('archived_at', null)`) become the behaviour
they guard: an archived client, another team's client and a client the caller does not reach all answer 404. The
policies Accounted's RLS enforced (byra_task_rules_* and byra_task_completions_*) are the routes' own predicates, so
the viewer cases run against real memberships, plus the cases at the end that pin each policy.
"""

from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.common.db.context import DBContext, set_session_context
from api.models.user import User
from api.teams import task_endpoints
from api.teams.tasks import write
from api.tests.fixtures.pg import insert_company_member
from api.tests.tenancy.conftest import make_company, new_team
from api.tests.tenancy.test_client_routes import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# A Thursday: the weekly rules below fall due on it.
THURSDAY = "2026-11-26"


@dataclass
class Byra:
  team_id: UUID
  alfa: UUID
  beta: UUID
  owner: User
  colleague: User


async def as_no_one(session: AsyncSession) -> None:
  """Seed rows as the service role did: the guards leave starts_on, ended_on and done_by as given."""
  await set_session_context(session, DBContext())


async def insert_rule(session: AsyncSession, byra: Byra, company_id: UUID | None = None, **fields: Any) -> UUID:
  await as_no_one(session)
  row = {
    "id": uuid4(),
    "team_id": byra.team_id,
    "company_id": company_id or byra.alfa,
    "title": "Leverantörsreskontra",
    "note": None,
    "cadence": "weekly",
    "weekday": 4,
    "month_day": None,
    "assignee_user_id": byra.owner.id,
    "starts_on": "2026-11-01",
    "ended_on": None,
    **fields,
  }
  await session.execute(
    text("""
      INSERT INTO byra_task_rules (id, team_id, company_id, title, note, cadence, weekday, month_day, assignee_user_id, starts_on, ended_on)
      VALUES (:id, :team_id, :company_id, :title, :note, :cadence, :weekday, :month_day, :assignee_user_id,
              CAST(CAST(:starts_on AS text) AS date), CAST(CAST(:ended_on AS text) AS date))
    """),
    row,
  )
  return row["id"]


async def insert_tick(session: AsyncSession, rule_id: UUID, date: str, done_by: UUID, done_at: str) -> None:
  await as_no_one(session)
  await session.execute(
    text("""
      INSERT INTO byra_task_completions (rule_id, team_id, company_id, occurrence_date, done_by)
      SELECT id, team_id, company_id, CAST(CAST(:d AS text) AS date), :u FROM byra_task_rules WHERE id = :r
    """),
    {"r": rule_id, "d": date, "u": done_by},
  )
  # The guard stamps done_at with now(); the seeded tick keeps the time it was made.
  await session.execute(text("ALTER TABLE byra_task_completions DISABLE TRIGGER byra_task_completions_guard"))
  await session.execute(
    text("""
      UPDATE byra_task_completions SET done_at = CAST(CAST(:at AS text) AS timestamptz)
      WHERE rule_id = :r AND occurrence_date = CAST(CAST(:d AS text) AS date)
    """),
    {"r": rule_id, "d": date, "at": done_at},
  )
  await session.execute(text("ALTER TABLE byra_task_completions ENABLE TRIGGER byra_task_completions_guard"))


async def rules_of(session: AsyncSession, team_id: UUID) -> list[Any]:
  return (await session.execute(text("SELECT * FROM byra_task_rules WHERE team_id = :t ORDER BY created_at, company_id"), {"t": team_id})).all()


async def ticks_of(session: AsyncSession, rule_id: UUID) -> list[Any]:
  return (await session.execute(text("SELECT * FROM byra_task_completions WHERE rule_id = :r"), {"r": rule_id})).all()


async def set_role(session: AsyncSession, company_id: UUID, user_id: UUID, role: str) -> None:
  await session.execute(text("UPDATE company_members SET role = :r WHERE company_id = :c AND user_id = :u"), {"r": role, "c": company_id, "u": user_id})


@pytest_asyncio.fixture
async def byra(session: AsyncSession, user: User, other_user: User) -> Byra:
  """The test user and a colleague in a byrå team, both writers ('member') of its clients Alfa and Beta."""
  team_id = await new_team(session, user, kind="byra", role="member")
  await new_team(session, other_user, kind="personal")
  await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'member')"), {"t": team_id, "u": other_user.id})
  alfa = await make_company(session, user, name="Alfa AB", role="member", active=False, team_id=team_id)
  beta = await make_company(session, user, name="Beta AB", role="member", active=False, team_id=team_id)
  for company_id in (alfa, beta):
    await insert_company_member(session, company_id, other_user.id, "member")
  return Byra(team_id, alfa, beta, user, other_user)


def body(byra: Byra, **extra: Any) -> dict[str, Any]:
  return {
    "company_ids": [str(byra.alfa), str(byra.beta)],
    "title": "  Leverantörsreskontra ",
    "note": "",
    "cadence": "weekly",
    "weekday": 4,
    "assignee_user_id": str(byra.owner.id),
    **extra,
  }


# ── POST /byra/tasks/rules ──────────────────────────────────────────────────────────────────────────────────


class TestCreateRules:
  async def test_answers_401_without_a_session(self, app: FastAPI, session: AsyncSession, byra: Byra) -> None:
    response = await anonymous(app, "POST", "/byra/tasks/rules", json=body(byra))
    assert response.status_code == 401
    assert await rules_of(session, byra.team_id) == []

  async def test_answers_403_outside_every_byra_team(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user, active=False)
    response = await client.post("/byra/tasks/rules", json={**body(Byra(uuid4(), company_id, company_id, user, user))})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"
    assert response.json()["error"]["message"] == "Uppgifter finns för byråns team."

  async def test_answers_400_for_a_body_that_is_not_a_task(self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra) -> None:
    bad_bodies = [
      body(byra, company_ids=[]),
      body(byra, company_ids=["nope"]),
      body(byra, title="   "),
      body(byra, title="x" * 201),
      body(byra, cadence="daily"),
      body(byra, weekday=None),
      body(byra, weekday=8),
      body(byra, month_day=15),
      body(byra, cadence="monthly", weekday=None),
      body(byra, cadence="monthly", weekday=None, month_day=32),
      {k: v for k, v in body(byra).items() if k != "assignee_user_id"},
      body(byra, note="x" * 2001),
    ]
    for bad in bad_bodies:
      response = await client.post("/byra/tasks/rules", json=bad)
      assert response.status_code == 400, bad
    response = await client.post("/byra/tasks/rules", content=b"{not json", headers={"Content-Type": "application/json"})
    assert response.status_code == 400
    assert await rules_of(session, byra.team_id) == []

  async def test_answers_404_when_a_company_is_not_one_of_the_teams_clients_the_caller_reaches(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, other_user: User, byra: Byra
  ) -> None:
    archived = await make_company(session, user, name="Arkiv AB", role="member", active=False, team_id=byra.team_id)
    await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": archived})
    other_team = await new_team(session, user, kind="byra", role="owner", name="Andra byrån")
    other_client = await make_company(session, user, name="Annan AB", role="member", active=False, team_id=other_team)
    unreached = await make_company(session, other_user, name="Okänd AB", active=False, team_id=byra.team_id)
    for company_id in (archived, other_client, unreached):
      response = await client.post("/byra/tasks/rules", json=body(byra, company_ids=[str(byra.alfa), str(company_id)]))
      assert response.status_code == 404, company_id
      assert response.json()["error"]["code"] == "NOT_FOUND"
    assert await rules_of(session, byra.team_id) == []

  async def test_answers_400_naming_the_clients_the_owner_does_not_reach(
    self, client: httpx.AsyncClient, session: AsyncSession, other_user: User, byra: Byra
  ) -> None:
    await session.execute(text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": byra.beta, "u": other_user.id})
    response = await client.post("/byra/tasks/rules", json=body(byra, assignee_user_id=str(other_user.id)))
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    assert response.json()["error"]["details"]["company_ids"] == [str(byra.beta)]

    await session.execute(text("DELETE FROM team_members WHERE team_id = :t AND user_id = :u"), {"t": byra.team_id, "u": other_user.id})
    outside = await client.post("/byra/tasks/rules", json=body(byra, assignee_user_id=str(other_user.id)))
    assert outside.status_code == 400
    assert outside.json()["error"]["details"]["company_ids"] == [str(byra.alfa), str(byra.beta)]
    assert await rules_of(session, byra.team_id) == []

  async def test_creates_one_rule_per_client_trimmed_with_no_note_for_an_empty_one(self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra) -> None:
    response = await client.post("/byra/tasks/rules", json=body(byra, company_ids=[str(byra.alfa), str(byra.beta), str(byra.alfa)]))
    assert response.status_code == 201
    assert [r["company_id"] for r in response.json()["data"]["rules"]] == [str(byra.alfa), str(byra.beta)]
    stored = await rules_of(session, byra.team_id)
    assert sorted(
      [(r.company_id, r.title, r.note, r.cadence, r.weekday, r.month_day, r.assignee_user_id, r.created_by, r.ended_on) for r in stored], key=str
    ) == sorted(
      [(company_id, "Leverantörsreskontra", None, "weekly", 4, None, byra.owner.id, byra.owner.id, None) for company_id in (byra.alfa, byra.beta)], key=str
    )
    # The rules start today.
    today = (await session.execute(text("SELECT public.stockholm_today()"))).scalar_one()
    assert {r.starts_on for r in stored} == {today}

  async def test_reads_ids_sent_in_capitals_as_the_same_clients_and_owner(self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra) -> None:
    ids = [str(byra.alfa).upper(), str(byra.beta), str(byra.alfa)]
    response = await client.post("/byra/tasks/rules", json=body(byra, company_ids=ids, assignee_user_id=str(byra.owner.id).upper()))
    assert response.status_code == 201
    rows = response.json()["data"]["rules"]
    assert [[r["company_id"], r["assignee_user_id"]] for r in rows] == [[str(byra.alfa), str(byra.owner.id)], [str(byra.beta), str(byra.owner.id)]]

  async def test_a_monthly_task_names_its_day_of_the_month(self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra) -> None:
    response = await client.post("/byra/tasks/rules", json=body(byra, cadence="monthly", weekday=None, month_day=15, note="Skicka före lunch"))
    assert response.status_code == 201
    first = response.json()["data"]["rules"][0]
    assert {k: first[k] for k in ("cadence", "weekday", "month_day", "note")} == {
      "cadence": "monthly",
      "weekday": None,
      "month_day": 15,
      "note": "Skicka före lunch",
    }
    assert response.json()["data"]["rules"][1]["company_id"] == str(byra.beta)

  async def test_answers_503_while_the_tables_are_not_there_yet(
    self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def missing_table(session: AsyncSession, *_: Any) -> Any:
      async with session.begin_nested():
        await session.execute(text("SELECT 1 FROM byra_task_rules_not_there"))

    monkeypatch.setattr(task_endpoints, "create_task_rules", missing_table)
    response = await client.post("/byra/tasks/rules", json=body(byra))
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "TRANSIENT_ERROR"


# ── PATCH and DELETE /byra/tasks/rules/{id} ─────────────────────────────────────────────────────────────────────


class TestUpdateRule:
  async def test_answers_401_without_a_session_and_403_outside_every_byra_team(
    self, app: FastAPI, client: httpx.AsyncClient, session: AsyncSession, byra: Byra
  ) -> None:
    rule_id = await insert_rule(session, byra)
    assert (await anonymous(app, "PATCH", f"/byra/tasks/rules/{rule_id}", json={"title": "X"})).status_code == 401
    await session.execute(text("DELETE FROM team_members WHERE team_id = :t AND user_id = :u"), {"t": byra.team_id, "u": byra.owner.id})
    assert (await client.patch(f"/byra/tasks/rules/{rule_id}", json={"title": "X"})).status_code == 403
    assert (await rules_of(session, byra.team_id))[0].title == "Leverantörsreskontra"

  async def test_answers_400_for_an_empty_or_a_half_schedule(self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra) -> None:
    rule_id = await insert_rule(session, byra)
    for bad in [{}, {"title": ""}, {"weekday": 3}, {"cadence": "weekly"}, {"cadence": "monthly", "weekday": 2}, {"assignee_user_id": "nope"}]:
      response = await client.patch(f"/byra/tasks/rules/{rule_id}", json=bad)
      assert response.status_code == 400, bad

  async def test_answers_404_for_a_malformed_id_and_for_a_rule_the_caller_does_not_reach(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, byra: Byra
  ) -> None:
    assert (await client.patch("/byra/tasks/rules/nope", json={"title": "X"})).status_code == 404
    other_team = await new_team(session, user, kind="byra", role="owner", name="Andra byrån")
    other_client = await make_company(session, user, name="Annan AB", role="member", active=False, team_id=other_team)
    foreign = await insert_rule(session, Byra(other_team, other_client, other_client, byra.owner, byra.colleague))
    await session.execute(text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": byra.beta, "u": byra.owner.id})
    unreached = await insert_rule(session, byra, byra.beta, assignee_user_id=byra.colleague.id)
    for rule_id in (uuid4(), foreign, unreached):
      response = await client.patch(f"/byra/tasks/rules/{rule_id}", json={"title": "X"})
      assert response.status_code == 404, rule_id
      assert response.json()["error"]["code"] == "NOT_FOUND"

  async def test_answers_409_for_a_removed_rule(self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra) -> None:
    rule_id = await insert_rule(session, byra, ended_on="2026-11-20")
    response = await client.patch(f"/byra/tasks/rules/{rule_id}", json={"title": "X"})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "CONFLICT"
    assert (await rules_of(session, byra.team_id))[0].title == "Leverantörsreskontra"

  async def test_changes_title_note_and_owner_in_place(self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra) -> None:
    rule_id = await insert_rule(session, byra)
    response = await client.patch(f"/byra/tasks/rules/{rule_id}", json={"title": "Reskontra", "note": "Ring först", "assignee_user_id": str(byra.colleague.id)})
    assert response.status_code == 200
    assert response.json()["data"]["replaced_rule_id"] is None
    assert response.json()["data"]["rule"]["title"] == "Reskontra"
    [stored] = await rules_of(session, byra.team_id)
    assert (stored.id, stored.title, stored.note, stored.assignee_user_id, stored.ended_on) == (rule_id, "Reskontra", "Ring först", byra.colleague.id, None)

  async def test_an_empty_note_removes_it(self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra) -> None:
    rule_id = await insert_rule(session, byra, note="Gammal")
    # Only the field sent is written, so a concurrent change of another field stands.
    await session.execute(text("UPDATE byra_task_rules SET title = 'Ändrad av någon annan' WHERE id = :r"), {"r": rule_id})
    response = await client.patch(f"/byra/tasks/rules/{rule_id}", json={"note": ""})
    assert response.status_code == 200
    [stored] = await rules_of(session, byra.team_id)
    assert (stored.note, stored.title) == (None, "Ändrad av någon annan")

  async def test_refuses_an_owner_who_does_not_reach_the_client(self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra) -> None:
    rule_id = await insert_rule(session, byra)
    await session.execute(text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": byra.alfa, "u": byra.colleague.id})
    response = await client.patch(f"/byra/tasks/rules/{rule_id}", json={"assignee_user_id": str(byra.colleague.id)})
    assert response.status_code == 400
    assert (await rules_of(session, byra.team_id))[0].assignee_user_id == byra.owner.id

  async def test_another_schedule_replaces_the_rule_from_today_and_answers_the_new_one(
    self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra
  ) -> None:
    rule_id = await insert_rule(session, byra)
    response = await client.patch(f"/byra/tasks/rules/{rule_id}", json={"cadence": "weekly", "weekday": 2, "title": "Reskontra"})
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["replaced_rule_id"] == str(rule_id)
    today = (await session.execute(text("SELECT public.stockholm_today()"))).scalar_one()
    old, new = await rules_of(session, byra.team_id)
    assert (old.id, old.ended_on, old.title, old.weekday) == (rule_id, today, "Leverantörsreskontra", 4)
    assert str(new.id) == data["rule"]["id"]
    assert (new.title, new.note, new.assignee_user_id, new.cadence, new.weekday, new.month_day, new.created_by, new.starts_on, new.ended_on) == (
      "Reskontra",
      None,
      byra.owner.id,
      "weekly",
      2,
      None,
      byra.owner.id,
      today,
      None,
    )

  async def test_answers_409_when_the_rule_changed_under_the_caller(
    self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    rule_id = await insert_rule(session, byra)

    async def guard_refuses(session: AsyncSession, **_: Any) -> str:
      await session.execute(text("DO $$ BEGIN RAISE EXCEPTION 'reschedule_byra_task_rule: an ended rule takes no change' USING ERRCODE = '22023'; END $$"))
      raise AssertionError

    monkeypatch.setattr(write, "reschedule_byra_task_rule", guard_refuses)
    response = await client.patch(f"/byra/tasks/rules/{rule_id}", json={"cadence": "monthly", "month_day": 15})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "CONFLICT"

  async def test_an_ended_rule_found_under_the_row_lock_is_a_conflict(self, session: AsyncSession, byra: Byra) -> None:
    rule_id = await insert_rule(session, byra, ended_on="2026-11-20")
    with pytest.raises(write.RescheduleRefused) as refused:
      await write.reschedule_byra_task_rule(
        session,
        rule_id=str(rule_id),
        title="X",
        note=None,
        assignee_user_id=None,
        schedule={"cadence": "weekly", "weekday": 1, "month_day": None},
        created_by=None,
        as_user=False,
      )
    assert refused.value.sqlstate == "22023"
    assert write.refuse_or_throw(refused.value)["code"] == "CONFLICT"

  async def test_the_same_schedule_alone_writes_nothing(self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra) -> None:
    rule_id = await insert_rule(session, byra)
    before = await rules_of(session, byra.team_id)
    response = await client.patch(f"/byra/tasks/rules/{rule_id}", json={"cadence": "weekly", "weekday": 4})
    assert response.status_code == 200
    assert response.json()["data"]["rule"]["id"] == str(rule_id)
    assert response.json()["data"]["replaced_rule_id"] is None
    assert await rules_of(session, byra.team_id) == before

  async def test_the_same_schedule_sent_again_changes_nothing_but_the_fields_given(self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra) -> None:
    rule_id = await insert_rule(session, byra)
    response = await client.patch(f"/byra/tasks/rules/{rule_id}", json={"cadence": "weekly", "weekday": 4, "title": "Reskontra"})
    assert response.status_code == 200
    [stored] = await rules_of(session, byra.team_id)
    assert (stored.id, stored.title, stored.ended_on) == (rule_id, "Reskontra", None)


class TestEndRule:
  async def test_answers_401_without_a_session(self, app: FastAPI, session: AsyncSession, byra: Byra) -> None:
    rule_id = await insert_rule(session, byra)
    assert (await anonymous(app, "DELETE", f"/byra/tasks/rules/{rule_id}")).status_code == 401
    assert (await rules_of(session, byra.team_id))[0].ended_on is None

  async def test_answers_404_for_a_malformed_id_and_for_a_rule_the_caller_does_not_reach(
    self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra
  ) -> None:
    assert (await client.delete("/byra/tasks/rules/nope")).status_code == 404
    assert (await client.delete(f"/byra/tasks/rules/{uuid4()}")).status_code == 404

  async def test_ends_the_rule_today(self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra) -> None:
    rule_id = await insert_rule(session, byra)
    response = await client.delete(f"/byra/tasks/rules/{rule_id}")
    assert response.status_code == 200
    [stored] = await rules_of(session, byra.team_id)
    today = (await session.execute(text("SELECT public.stockholm_today()"))).scalar_one()
    assert stored.ended_on == today
    assert response.json()["data"]["rule"]["ended_on"] == today.isoformat()

  async def test_a_removed_rule_stays_removed_and_nothing_is_written(self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra) -> None:
    rule_id = await insert_rule(session, byra, ended_on="2026-11-20")
    response = await client.delete(f"/byra/tasks/rules/{rule_id}")
    assert response.status_code == 200
    assert response.json()["data"]["rule"]["ended_on"] == "2026-11-20"
    assert (await rules_of(session, byra.team_id))[0].ended_on.isoformat() == "2026-11-20"


# ── PUT and DELETE /byra/tasks/rules/{id}/done/{date} ───────────────────────────────────────────────────────────


class TestSetDone:
  async def test_answers_401_without_a_session_and_403_outside_every_byra_team(
    self, app: FastAPI, client: httpx.AsyncClient, session: AsyncSession, byra: Byra
  ) -> None:
    rule_id = await insert_rule(session, byra)
    assert (await anonymous(app, "PUT", f"/byra/tasks/rules/{rule_id}/done/{THURSDAY}")).status_code == 401
    await session.execute(text("DELETE FROM team_members WHERE team_id = :t AND user_id = :u"), {"t": byra.team_id, "u": byra.owner.id})
    assert (await client.put(f"/byra/tasks/rules/{rule_id}/done/{THURSDAY}")).status_code == 403
    assert await ticks_of(session, rule_id) == []

  async def test_answers_400_for_a_date_that_is_not_one_and_for_a_day_the_task_does_not_fall_due_on(
    self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra
  ) -> None:
    rule_id = await insert_rule(session, byra)
    for date in ["2026-11-31", "26-11-2026", "today"]:
      response = await client.put(f"/byra/tasks/rules/{rule_id}/done/{date}")
      assert response.status_code == 400, date
    assert response.json()["error"]["message"] == "Datumet ska skrivas ÅÅÅÅ-MM-DD."
    response = await client.put(f"/byra/tasks/rules/{rule_id}/done/2026-11-27")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    assert response.json()["error"]["details"] == {"occurrence_date": "2026-11-27"}
    assert await ticks_of(session, rule_id) == []

  async def test_answers_404_for_a_malformed_id_and_for_a_rule_the_caller_does_not_reach(
    self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra
  ) -> None:
    assert (await client.put(f"/byra/tasks/rules/nope/done/{THURSDAY}")).status_code == 404
    assert (await client.put(f"/byra/tasks/rules/{uuid4()}/done/{THURSDAY}")).status_code == 404

  async def test_ticks_the_day_done_and_answers_who_and_when(self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra) -> None:
    rule_id = await insert_rule(session, byra)
    response = await client.put(f"/byra/tasks/rules/{rule_id}/done/{THURSDAY}")
    assert response.status_code == 200
    done = response.json()["data"]["done"]
    [tick] = await ticks_of(session, rule_id)
    assert done == {"rule_id": str(rule_id), "occurrence_date": THURSDAY, "done_by": str(byra.owner.id), "done_at": tick.done_at.isoformat()}
    assert (tick.team_id, tick.company_id, tick.done_by) == (byra.team_id, byra.alfa, byra.owner.id)

  async def test_answers_403_for_a_viewer_of_the_client_who_reads_its_tasks_but_ticks_none(
    self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra
  ) -> None:
    rule_id = await insert_rule(session, byra)
    await set_role(session, byra.alfa, byra.owner.id, "viewer")
    response = await client.put(f"/byra/tasks/rules/{rule_id}/done/{THURSDAY}")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"
    assert await ticks_of(session, rule_id) == []

  async def test_a_day_already_ticked_keeps_the_first_tick(self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra) -> None:
    rule_id = await insert_rule(session, byra)
    await insert_tick(session, rule_id, THURSDAY, byra.colleague.id, "2026-11-26T08:00:00Z")
    response = await client.put(f"/byra/tasks/rules/{rule_id}/done/{THURSDAY}")
    assert response.status_code == 200
    done = response.json()["data"]["done"]
    assert done["done_by"] == str(byra.colleague.id)
    assert done["done_at"] == "2026-11-26T08:00:00+00:00"
    assert len(await ticks_of(session, rule_id)) == 1


class TestClearDone:
  async def test_answers_401_without_a_session(self, app: FastAPI, session: AsyncSession, byra: Byra) -> None:
    rule_id = await insert_rule(session, byra)
    await insert_tick(session, rule_id, THURSDAY, byra.owner.id, "2026-11-26T08:00:00Z")
    assert (await anonymous(app, "DELETE", f"/byra/tasks/rules/{rule_id}/done/{THURSDAY}")).status_code == 401
    assert len(await ticks_of(session, rule_id)) == 1

  async def test_answers_404_for_a_rule_the_caller_does_not_reach(self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra) -> None:
    await session.execute(text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": byra.beta, "u": byra.owner.id})
    rule_id = await insert_rule(session, byra, byra.beta, assignee_user_id=byra.colleague.id)
    await insert_tick(session, rule_id, THURSDAY, byra.colleague.id, "2026-11-26T08:00:00Z")
    assert (await client.delete(f"/byra/tasks/rules/{rule_id}/done/{THURSDAY}")).status_code == 404
    assert len(await ticks_of(session, rule_id)) == 1

  async def test_takes_the_tick_of_that_day_back(self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra) -> None:
    rule_id = await insert_rule(session, byra)
    await insert_tick(session, rule_id, THURSDAY, byra.colleague.id, "2026-11-26T08:00:00Z")
    await insert_tick(session, rule_id, "2026-11-19", byra.colleague.id, "2026-11-19T08:00:00Z")
    response = await client.delete(f"/byra/tasks/rules/{rule_id}/done/{THURSDAY}")
    assert response.status_code == 200
    assert response.json()["data"]["done"] is None
    assert [t.occurrence_date.isoformat() for t in await ticks_of(session, rule_id)] == ["2026-11-19"]
    # Also when the day was not ticked.
    again = await client.delete(f"/byra/tasks/rules/{rule_id}/done/{THURSDAY}")
    assert again.status_code == 200
    assert again.json()["data"]["done"] is None

  async def test_answers_403_when_the_policy_kept_the_tick(self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra) -> None:
    # A viewer of the client sees the tick but cannot take it back.
    rule_id = await insert_rule(session, byra)
    await insert_tick(session, rule_id, THURSDAY, byra.colleague.id, "2026-11-26T08:00:00Z")
    await set_role(session, byra.alfa, byra.owner.id, "viewer")
    response = await client.delete(f"/byra/tasks/rules/{rule_id}/done/{THURSDAY}")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"
    assert len(await ticks_of(session, rule_id)) == 1


# ── The policies (byra_task_rules_*, byra_task_completions_*) as the routes' predicates ─────────────────────────


class TestPolicies:
  async def test_a_viewer_reads_a_rule_but_changes_and_removes_none(self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra) -> None:
    # byra_task_rules_select admits a viewer (byra_task_clients()); byra_task_rules_update does not
    # (byra_task_clients(true)): the update matches no row, so the rule is not found. A new schedule takes the row
    # lock, which needs the update policy too.
    rule_id = await insert_rule(session, byra, assignee_user_id=byra.colleague.id)
    await set_role(session, byra.alfa, byra.owner.id, "viewer")
    assert (await client.patch(f"/byra/tasks/rules/{rule_id}", json={"title": "X"})).status_code == 404
    assert (await client.patch(f"/byra/tasks/rules/{rule_id}", json={"cadence": "weekly", "weekday": 1})).status_code == 404
    assert (await client.delete(f"/byra/tasks/rules/{rule_id}")).status_code == 404
    [stored] = await rules_of(session, byra.team_id)
    assert (stored.title, stored.weekday, stored.ended_on) == ("Leverantörsreskontra", 4, None)

  async def test_a_viewer_creates_no_rule(self, client: httpx.AsyncClient, session: AsyncSession, byra: Byra) -> None:
    # byra_task_rules_insert: the guard refuses a client the caller cannot write for (42501).
    await set_role(session, byra.beta, byra.owner.id, "viewer")
    response = await client.post("/byra/tasks/rules", json=body(byra, assignee_user_id=str(byra.colleague.id)))
    assert response.status_code == 403
    assert response.json()["error"]["message"] == "Du kan se men inte ändra uppgifterna för den här klienten."
    assert await rules_of(session, byra.team_id) == []

  async def test_the_service_role_scope_skips_the_policies(self, session: AsyncSession, byra: Byra) -> None:
    # An agent door clears its client first and writes as the service role did.
    rule_id = await insert_rule(session, byra)
    await set_role(session, byra.alfa, byra.owner.id, "viewer")
    scope = write.TaskWriteScope(team_id=str(byra.team_id), user_id=str(byra.colleague.id), company_id=str(byra.alfa), as_user=False)
    result = await write.set_task_done(session, scope, str(rule_id), THURSDAY, True)
    assert result["ok"] is True
    assert result["data"]["done"]["done_by"] == str(byra.colleague.id)
    other = write.TaskWriteScope(team_id=str(byra.team_id), user_id=str(byra.colleague.id), company_id=str(byra.beta), as_user=False)
    assert (await write.set_task_done(session, other, str(rule_id), THURSDAY, False))["code"] == "NOT_FOUND"

  async def test_a_dry_run_writes_nothing(self, session: AsyncSession, byra: Byra) -> None:
    rule_id = await insert_rule(session, byra)
    scope = write.TaskWriteScope(team_id=str(byra.team_id), user_id=str(byra.owner.id), company_id=str(byra.alfa), dry_run=True, as_user=False)
    tick = await write.set_task_done(session, scope, str(rule_id), THURSDAY, True)
    assert tick == {
      "ok": True,
      "dry_run": True,
      "preview": {"rule_id": str(rule_id), "occurrence_date": THURSDAY, "is_completed": True, "done": None, "changes": True},
    }
    ended = await write.end_task_rule(session, scope, str(rule_id), "2026-12-07")
    assert ended["preview"]["changes"] is True
    assert ended["preview"]["rule"]["ended_on"] == "2026-12-07"
    assert await ticks_of(session, rule_id) == []
    assert (await rules_of(session, byra.team_id))[0].ended_on is None
