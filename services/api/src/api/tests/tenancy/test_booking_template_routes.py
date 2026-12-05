"""Ports of the booking-template route tests:

- src/app/api/settings/booking-templates/__tests__/route.test.ts (9)
- src/app/api/settings/booking-templates/[id]/__tests__/route.test.ts (18)
- src/app/api/settings/booking-templates/[id]/hide/__tests__/route.test.ts (11)
- src/app/api/settings/booking-templates/import/__tests__/route.test.ts (5, new at the f55bc8614 pin)
- src/app/api/settings/booking-templates/sync/cron/__tests__/route.test.ts (4), against the booking_templates.sync actor

The routes run against the migrated database; Accounted's queued Supabase results are rows inserted per test, and a
failing query is a statement the database refuses.

A line's `dimensions` bag is the pin's BookingTemplateLineSchema (lib/bookkeeping/booking-template-schemas.ts,
bookkeeping.delta.18): the cases that need the schema to carry it are behind_pin on that row.
"""

import json
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping import service as bookkeeping
from api.common.route_context import request_user
from api.companies import jobs as company_jobs
from api.models.user import User
from api.skatteverket import service as skatteverket
from api.tests.fixtures.pg import insert_user
from api.tests.port_manifest import behind_pin
from api.tests.tenancy.conftest import make_company, new_team
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

VALID_LINES = [
  {"account": "5010", "label": "Hyra", "side": "debit", "type": "business"},
  {"account": "1930", "label": "Bank", "side": "credit", "type": "settlement"},
]
TAGGED_LINES = [{**VALID_LINES[0], "dimensions": {"1": "KS01", "6": "P001"}}, VALID_LINES[1]]
SKV_LINES = [
  {"account": "1630", "label": "Skattekonto", "side": "debit", "type": "business", "ratio": 1},
  {"account": "1930", "label": "Företagskonto", "side": "credit", "type": "settlement", "ratio": 1},
]

LINE_DIMENSIONS_AT_PIN = behind_pin(
  "files", "src/lib/bookkeeping/booking-template-schemas.ts", "a template line's dimensions bag is the pin's BookingTemplateLineSchema"
)


async def anonymous(app: FastAPI, method: str, url: str, **kwargs: Any) -> httpx.Response:
  override = app.dependency_overrides.pop(request_user)
  try:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
      return await anon.request(method, url, **kwargs)
  finally:
    app.dependency_overrides[request_user] = override


async def insert_template(
  session: AsyncSession,
  *,
  company_id: UUID | None = None,
  team_id: UUID | None = None,
  is_system: bool = False,
  is_active: bool = True,
  name: str = "Hyra",
  category: str = "other",
  lines: list[dict[str, Any]] | None = None,
) -> UUID:
  template_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO booking_template_library (id, company_id, team_id, name, description, category, entity_type, lines, is_system, is_active)
      VALUES (:id, :c, :t, :n, 'Beskrivning', :cat, 'all', CAST(:l AS jsonb), :s, :a)
    """),
    {"id": template_id, "c": company_id, "t": team_id, "n": name, "cat": category, "l": json.dumps(lines or VALID_LINES), "s": is_system, "a": is_active},
  )
  return template_id


async def template(session: AsyncSession, template_id: UUID) -> Any:
  return (await session.execute(text("SELECT * FROM booking_template_library WHERE id = :id"), {"id": template_id})).mappings().one()


async def refuse_writes(session: AsyncSession, table: str, when: str = "BEFORE UPDATE OR INSERT OR DELETE") -> None:
  """Make the database refuse every write to `table` (Accounted's queued `{ error: { message: 'boom' } }`)."""
  await session.execute(text("CREATE OR REPLACE FUNCTION pg_temp.boom() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'boom'; END $$"))
  await session.execute(text(f"CREATE TRIGGER boom_{table} {when} ON {table} FOR EACH ROW EXECUTE FUNCTION pg_temp.boom()"))


async def make_viewer_company(session: AsyncSession, user: User) -> UUID:
  return await make_company(session, user, role="viewer")


# ── GET /settings/booking-templates ──────────────────────────────────────────────────────────────────────────


class TestListBookingTemplates:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/settings/booking-templates")).status_code == 401

  async def test_marks_hidden_templates_but_still_returns_them(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    tpl_1 = await insert_template(session, company_id=company, name="Egen mall")
    tpl_2 = await insert_template(session, is_system=True, name="Systemmall")
    await session.execute(text("INSERT INTO booking_template_hidden (template_id, company_id) VALUES (:t, :c)"), {"t": tpl_2, "c": company})
    response = await client.get("/settings/booking-templates")
    assert response.status_code == 200
    by_id = {t["id"]: t for t in response.json()["data"]}
    assert by_id[str(tpl_1)]["is_hidden"] is False
    assert by_id[str(tpl_2)]["is_hidden"] is True

  async def test_hands_a_2012_firm_the_system_skattekonto_templates_on_2012_its_own_templates_as_written(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    # PH 175: an enskild firma that runs its skattekonto on 2012.
    await session.execute(text("UPDATE companies SET entity_type = 'enskild_firma' WHERE id = :c"), {"c": company})
    await session.execute(
      text("INSERT INTO company_settings (company_id, user_id, entity_type, skattekonto_account) VALUES (:c, :u, 'enskild_firma', '2012')"),
      {"c": company, "u": user.id},
    )
    system = await insert_template(session, is_system=True, name="Insättning skattekonto", lines=SKV_LINES)
    own = await insert_template(session, company_id=company, name="Egen", lines=SKV_LINES)
    response = await client.get("/settings/booking-templates")
    assert response.status_code == 200
    by_id = {t["id"]: t for t in response.json()["data"]}
    assert [line["account"] for line in by_id[str(system)]["lines"]] == ["2012", "1930"]
    assert [line["account"] for line in by_id[str(own)]["lines"]] == ["1630", "1930"]

  async def test_reads_the_skattekonto_account_only_when_a_system_template_names_1630(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    reads: list[Any] = []

    async def resolve(_session: AsyncSession, company_id: Any) -> str:
      reads.append(company_id)
      return "1630"

    monkeypatch.setattr(skatteverket, "resolve_skattekonto_account", resolve)
    await session.execute(text("UPDATE booking_template_library SET is_active = false WHERE is_system"))
    await insert_template(session, is_system=True, name="Hyra")
    await insert_template(session, company_id=company, name="Egen", lines=SKV_LINES)
    assert (await client.get("/settings/booking-templates")).status_code == 200
    assert reads == []

  async def test_falls_back_to_nothing_hidden_when_the_hidden_lookup_fails(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    tpl = await insert_template(session, is_system=True, name="Systemmall")
    await session.execute(text("INSERT INTO booking_template_hidden (template_id, company_id) VALUES (:t, :c)"), {"t": tpl, "c": company})
    # The hidden lookup fails in the database: the table cannot be read.
    await session.execute(text("ALTER TABLE booking_template_hidden RENAME TO booking_template_hidden_gone"))
    response = await client.get("/settings/booking-templates")
    assert response.status_code == 200
    assert all(t["is_hidden"] is False for t in response.json()["data"])

  async def test_hides_the_team_templates_from_a_company_member_who_is_not_on_the_team(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    # Not in Accounted's suite. btl_select showed a team template only when team_id IN user_team_ids().
    owner = await insert_user(session)
    team_id = await new_team(session, owner, kind="byra")
    company_id = await make_company(session, user, role="member", team_id=team_id)
    own = await insert_template(session, company_id=company_id, name="Egen mall")
    team_tpl = await insert_template(session, team_id=team_id, name="Byråmall")
    response = await client.get("/settings/booking-templates")
    assert response.status_code == 200
    ids = {t["id"] for t in response.json()["data"]}
    assert str(own) in ids
    assert str(team_tpl) not in ids

  async def test_shows_the_team_templates_to_the_team_creator_outside_team_members(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    # Not in Accounted's suite. user_team_ids() is teams.created_by UNION team_members.
    team_id = await new_team(session, user, kind="byra")
    await session.execute(text("DELETE FROM team_members WHERE team_id = :t AND user_id = :u"), {"t": team_id, "u": user.id})
    await make_company(session, user, team_id=team_id)
    team_tpl = await insert_template(session, team_id=team_id, name="Byråmall")
    response = await client.get("/settings/booking-templates")
    assert response.status_code == 200
    assert str(team_tpl) in {t["id"] for t in response.json()["data"]}

  async def test_orders_used_templates_as_accounteds_comparator_does_then_unused_by_category_and_name(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    # Not in Accounted's suite. Its comparator (`if (bUsed > aUsed) return -1`) puts the used templates oldest
    # first, whatever its comment says; node gave [old, new, none] for these rows.
    unused_b = await insert_template(session, company_id=company, name="B oanvänd", category="other")
    newer = await insert_template(session, company_id=company, name="Ny", category="other")
    older = await insert_template(session, company_id=company, name="Gammal", category="other")
    unused_a = await insert_template(session, company_id=company, name="A oanvänd", category="other")
    unused_bank = await insert_template(session, company_id=company, name="Z bank", category="financial")
    for template_id, used_at in ((newer, "2026-06-01T10:00:00.123456Z"), (older, "2026-01-01T10:00:00Z")):
      await session.execute(
        text("INSERT INTO booking_template_usage (template_id, company_id, last_used_at) VALUES (:t, :c, CAST(CAST(:at AS text) AS timestamptz))"),
        {"t": template_id, "c": company, "at": used_at},
      )
    response = await client.get("/settings/booking-templates")
    assert response.status_code == 200
    ids = [t["id"] for t in response.json()["data"] if t["company_id"] == str(company)]
    assert ids == [str(older), str(newer), str(unused_bank), str(unused_a), str(unused_b)]
    by_id = {t["id"]: t for t in response.json()["data"]}
    assert by_id[str(older)]["last_used_at"] == "2026-01-01T10:00:00+00:00"
    assert by_id[str(unused_a)]["last_used_at"] is None


class TestCreateBookingTemplate:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", "/settings/booking-templates", json={"name": "Hyra", "lines": VALID_LINES})).status_code == 401

  async def test_returns_400_for_a_template_with_fewer_than_two_lines(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    assert (await client.post("/settings/booking-templates", json={"name": "Hyra", "lines": VALID_LINES[:1]})).status_code == 400
    assert (await session.execute(text("SELECT count(*) FROM booking_template_library WHERE company_id = :c"), {"c": company})).scalar_one() == 0

  @LINE_DIMENSIONS_AT_PIN
  async def test_keeps_a_company_templates_dimensions(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    response = await client.post("/settings/booking-templates", json={"name": "Hyra", "lines": TAGGED_LINES})
    assert response.status_code == 201
    row = await template(session, UUID(response.json()["data"]["id"]))
    assert (row["company_id"], row["team_id"], row["lines"]) == (company, None, TAGGED_LINES)

  async def test_stores_a_team_template_without_the_dimensions_its_lines_were_sent_with(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    # A tag is one company's own code; a team template is booked by every company of the team.
    team_id = await new_team(session, user)
    await make_company(session, user, team_id=team_id)
    response = await client.post("/settings/booking-templates", json={"name": "Hyra", "lines": TAGGED_LINES, "team_id": str(team_id)})
    assert response.status_code == 201
    row = await template(session, UUID(response.json()["data"]["id"]))
    assert (row["company_id"], row["team_id"], row["lines"]) == (None, team_id, VALID_LINES)


# ── PUT /settings/booking-templates/{id} ─────────────────────────────────────────────────────────────────────


class TestUpdateBookingTemplate:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    response = await anonymous(app, "PUT", f"/settings/booking-templates/{uuid4()}", json={"name": "Nytt namn"})
    assert response.status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company_id = await make_viewer_company(session, user)
    tpl = await insert_template(session, company_id=company_id)
    assert (await client.put(f"/settings/booking-templates/{tpl}", json={"name": "Nytt namn"})).status_code == 403

  async def test_returns_400_for_an_invalid_body(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    tpl = await insert_template(session, company_id=company)
    response = await client.put(f"/settings/booking-templates/{tpl}", json={"lines": [VALID_LINES[0]]})
    assert response.status_code == 400

  async def test_returns_500_when_the_update_fails(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    tpl = await insert_template(session, company_id=company)
    await refuse_writes(session, "booking_template_library", "BEFORE UPDATE")
    response = await client.put(f"/settings/booking-templates/{tpl}", json={"name": "Nytt namn"})
    assert response.status_code == 500

  async def test_returns_404_when_the_template_does_not_exist(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.put(f"/settings/booking-templates/{uuid4()}", json={"name": "Nytt namn"})
    assert response.status_code == 404
    assert response.json() == {"error": "Mallen hittades inte"}

  async def test_returns_404_for_another_companys_template_without_touching_it(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    # A company the user also belongs to, but not the active one.
    other = await make_company(session, user, active=False)
    tpl = await insert_template(session, company_id=other)
    response = await client.put(f"/settings/booking-templates/{tpl}", json={"name": "Nytt namn"})
    assert response.status_code == 404
    assert response.json() == {"error": "Mallen hittades inte"}
    assert (await template(session, tpl))["name"] == "Hyra"

  async def test_returns_404_for_a_system_template(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    tpl = await insert_template(session, is_system=True)
    response = await client.put(f"/settings/booking-templates/{tpl}", json={"name": "Nytt namn"})
    assert response.status_code == 404
    assert (await template(session, tpl))["name"] == "Hyra"

  async def test_updates_a_team_template_shared_with_the_active_companys_team(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id = await new_team(session, user)
    company_id = await make_company(session, user, team_id=team_id)
    tpl = await insert_template(session, team_id=team_id)
    response = await client.put(f"/settings/booking-templates/{tpl}", json={"name": "Nytt namn"})
    assert response.status_code == 200
    assert (await template(session, tpl))["name"] == "Nytt namn"
    assert company_id

  async def test_updates_a_team_template_for_the_team_creator_outside_team_members(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    # Not in Accounted's suite. btl_update's user_team_ids() includes the teams the caller created.
    team_id = await new_team(session, user)
    await session.execute(text("DELETE FROM team_members WHERE team_id = :t AND user_id = :u"), {"t": team_id, "u": user.id})
    await make_company(session, user, team_id=team_id)
    tpl = await insert_template(session, team_id=team_id)
    response = await client.put(f"/settings/booking-templates/{tpl}", json={"name": "Nytt namn"})
    assert response.status_code == 200
    assert (await template(session, tpl))["name"] == "Nytt namn"

  async def test_returns_404_for_another_teams_template(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    own_team = await new_team(session, user)
    other_team = await new_team(session, user)
    await make_company(session, user, team_id=own_team)
    tpl = await insert_template(session, team_id=other_team)
    response = await client.put(f"/settings/booking-templates/{tpl}", json={"name": "Nytt namn"})
    assert response.status_code == 404
    assert (await template(session, tpl))["name"] == "Hyra"

  async def test_updates_the_template_on_the_happy_path(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    tpl = await insert_template(session, company_id=company)
    response = await client.put(f"/settings/booking-templates/{tpl}", json={"name": "Nytt namn"})
    assert response.status_code == 200
    assert response.json()["data"]["name"] == "Nytt namn"

  async def test_writes_only_the_field_the_caller_named(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    tpl = await insert_template(session, company_id=company, category="vat")
    before = await template(session, tpl)
    assert (await client.put(f"/settings/booking-templates/{tpl}", json={"name": "Nytt namn"})).status_code == 200
    after = await template(session, tpl)
    assert {k for k in before if before[k] != after[k]} <= {"name", "updated_at"}

  async def test_leaves_lines_category_and_entity_type_alone_on_a_name_only_update(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    lines = [{**VALID_LINES[0], "ratio": 0.5}, VALID_LINES[1]]
    tpl = await insert_template(session, company_id=company, category="vat", lines=lines)
    assert (await client.put(f"/settings/booking-templates/{tpl}", json={"name": "Nytt namn"})).status_code == 200
    after = await template(session, tpl)
    for field_name, expected in (("lines", lines), ("category", "vat"), ("entity_type", "all"), ("description", "Beskrivning")):
      assert after[field_name] == expected, f"{field_name} must not be written by a name-only PUT"

  async def test_takes_a_supplied_lines_array_wholesale(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    tpl = await insert_template(session, company_id=company, lines=[*VALID_LINES, {"account": "2641", "label": "Moms", "side": "debit", "type": "vat"}])
    assert (await client.put(f"/settings/booking-templates/{tpl}", json={"lines": VALID_LINES})).status_code == 200
    after = await template(session, tpl)
    assert after["lines"] == VALID_LINES
    assert after["name"] == "Hyra"

  @LINE_DIMENSIONS_AT_PIN
  async def test_stores_the_dimensions_a_line_carries(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    tpl = await insert_template(session, company_id=company)
    assert (await client.put(f"/settings/booking-templates/{tpl}", json={"lines": TAGGED_LINES})).status_code == 200
    assert (await template(session, tpl))["lines"] == TAGGED_LINES

  async def test_stores_a_team_template_without_the_dimensions_a_line_was_sent_with(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    # A tag is one company's own code; a team template is booked by every company of the team, so it never carries
    # one, whoever sends the lines.
    team_id = await new_team(session, user)
    await make_company(session, user, team_id=team_id)
    tpl = await insert_template(session, team_id=team_id)
    assert (await client.put(f"/settings/booking-templates/{tpl}", json={"name": "Hyra", "lines": TAGGED_LINES})).status_code == 200
    after = await template(session, tpl)
    assert (after["name"], after["lines"]) == ("Hyra", VALID_LINES)

  async def test_leaves_a_team_template_update_without_lines_as_the_caller_sent_it(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    team_id = await new_team(session, user)
    await make_company(session, user, team_id=team_id)
    lines = [{**VALID_LINES[0], "ratio": 0.5}, VALID_LINES[1]]
    tpl = await insert_template(session, team_id=team_id, lines=lines)
    assert (await client.put(f"/settings/booking-templates/{tpl}", json={"description": "Delad mall"})).status_code == 200
    after = await template(session, tpl)
    assert (after["description"], after["lines"]) == ("Delad mall", lines)

  @LINE_DIMENSIONS_AT_PIN
  async def test_returns_400_for_a_dimensions_bag_a_journal_line_could_not_carry(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    tpl = await insert_template(session, company_id=company)
    lines = [{**VALID_LINES[0], "dimensions": {"projekt": "P001"}}, VALID_LINES[1]]
    assert (await client.put(f"/settings/booking-templates/{tpl}", json={"lines": lines})).status_code == 400
    assert (await template(session, tpl))["lines"] == VALID_LINES

  async def test_answers_its_404_to_a_path_id_that_is_not_a_uuid_before_it_reads(self, client: httpx.AsyncClient, company: UUID) -> None:
    # Not in Accounted's suite: withRouteContext's uuidParams { id: 'NOT_FOUND' } (lib/api/uuid-params.ts).
    response = await client.put("/settings/booking-templates/new", json={"name": "Nytt namn"})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"

  async def test_drops_unknown_keys_instead_of_forwarding_them_to_the_update(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    tpl = await insert_template(session, company_id=company)
    response = await client.put(f"/settings/booking-templates/{tpl}", json={"name": "Nytt namn", "is_system": True, "company_id": str(uuid4())})
    assert response.status_code == 200
    after = await template(session, tpl)
    assert (after["name"], after["is_system"], after["company_id"]) == ("Nytt namn", False, company)


# ── /settings/booking-templates/{id}/hide ────────────────────────────────────────────────────────────────────


async def hidden_rows(session: AsyncSession, template_id: UUID) -> list[Any]:
  return (await session.execute(text("SELECT company_id, hidden_by FROM booking_template_hidden WHERE template_id = :t"), {"t": template_id})).all()


class TestHideBookingTemplate:
  async def test_post_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", f"/settings/booking-templates/{uuid4()}/hide")).status_code == 401

  async def test_post_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await make_viewer_company(session, user)
    tpl = await insert_template(session, is_system=True)
    assert (await client.post(f"/settings/booking-templates/{tpl}/hide")).status_code == 403

  async def test_returns_404_when_the_template_does_not_exist(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.post(f"/settings/booking-templates/{uuid4()}/hide")
    assert response.status_code == 404
    assert response.json() == {"error": "Template not found"}

  async def test_returns_404_for_a_retired_inactive_template(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    tpl = await insert_template(session, is_system=True, is_active=False)
    assert (await client.post(f"/settings/booking-templates/{tpl}/hide")).status_code == 404
    assert await hidden_rows(session, tpl) == []

  async def test_returns_400_for_a_non_system_template(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    tpl = await insert_template(session, company_id=company)
    response = await client.post(f"/settings/booking-templates/{tpl}/hide")
    assert response.status_code == 400
    assert response.json() == {"error": "Only system templates can be hidden"}
    assert await hidden_rows(session, tpl) == []

  async def test_returns_404_for_a_template_of_a_company_the_caller_does_not_belong_to(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    # Not in Accounted's suite: btl_select hid the row, so the route never revealed that the id exists.
    stranger = await insert_user(session)
    foreign = await make_company(session, stranger, name="Någon annans AB", active=False)
    tpl = await insert_template(session, company_id=foreign)
    response = await client.post(f"/settings/booking-templates/{tpl}/hide")
    assert response.status_code == 404
    assert response.json() == {"error": "Template not found"}
    assert await hidden_rows(session, tpl) == []

  async def test_returns_500_when_the_upsert_fails(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    tpl = await insert_template(session, is_system=True)
    await refuse_writes(session, "booking_template_hidden")
    assert (await client.post(f"/settings/booking-templates/{tpl}/hide")).status_code == 500

  async def test_hides_a_system_template_for_the_active_company_on_the_happy_path(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    tpl = await insert_template(session, is_system=True)
    assert (await client.post(f"/settings/booking-templates/{tpl}/hide")).status_code == 200
    assert [(r.company_id, r.hidden_by) for r in await hidden_rows(session, tpl)] == [(company, user.id)]
    # The conflict arm does nothing: a concurrent re-hide is a no-op success, never an error.
    assert (await client.post(f"/settings/booking-templates/{tpl}/hide")).status_code == 200
    assert len(await hidden_rows(session, tpl)) == 1

  async def test_hide_and_unhide_answer_their_404_to_a_path_id_that_is_not_a_uuid(self, client: httpx.AsyncClient, company: UUID) -> None:
    # Not in Accounted's suite: uuidParams { id: 'NOT_FOUND' } on both doors, and on touch.
    for method in ("POST", "DELETE"):
      response = await client.request(method, "/settings/booking-templates/tpl-1/hide")
      assert response.status_code == 404, method
      assert response.json()["error"]["code"] == "NOT_FOUND"
    assert (await client.post("/settings/booking-templates/tpl-1/touch")).status_code == 404

  async def test_delete_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "DELETE", f"/settings/booking-templates/{uuid4()}/hide")).status_code == 401

  async def test_delete_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await make_viewer_company(session, user)
    assert (await client.delete(f"/settings/booking-templates/{uuid4()}/hide")).status_code == 403

  async def test_returns_500_when_the_delete_fails(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    tpl = await insert_template(session, is_system=True)
    await session.execute(text("INSERT INTO booking_template_hidden (template_id, company_id) VALUES (:t, :c)"), {"t": tpl, "c": company})
    await refuse_writes(session, "booking_template_hidden")
    assert (await client.delete(f"/settings/booking-templates/{tpl}/hide")).status_code == 500

  async def test_unhides_scoped_to_the_active_company_idempotently(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    other = await make_company(session, user, active=False)
    tpl = await insert_template(session, is_system=True)
    for company_id in (company, other):
      await session.execute(text("INSERT INTO booking_template_hidden (template_id, company_id) VALUES (:t, :c)"), {"t": tpl, "c": company_id})
    assert (await client.delete(f"/settings/booking-templates/{tpl}/hide")).status_code == 200
    assert [r.company_id for r in await hidden_rows(session, tpl)] == [other]
    assert (await client.delete(f"/settings/booking-templates/{tpl}/hide")).status_code == 200


# ── booking_templates.sync (the sync cron) ───────────────────────────────────────────────────────────────────


@pytest.fixture
def pack_sync(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> list[bookkeeping.PackSyncResult]:
  results: list[bookkeeping.PackSyncResult] = []

  class SessionContext:
    async def __aenter__(self) -> AsyncSession:
      return session

    async def __aexit__(self, *args: Any) -> None:
      return None

  async def sync(sync_session: AsyncSession, *, dry_run: bool = False) -> bookkeeping.PackSyncResult:
    return results.pop(0)

  async def commit() -> None:
    return None

  monkeypatch.setattr(company_jobs, "AsyncSessionMaker", SessionContext)
  monkeypatch.setattr(company_jobs.bookkeeping, "sync_system_packs", sync)
  monkeypatch.setattr(session, "commit", commit)
  return results


OK_RESULT = bookkeeping.PackSyncResult(inserted=["a"], updated=["b"], unchanged=["c", "d"], retired=[], errors=[])


class TestBookingTemplateSyncCron:
  async def test_returns_the_sync_counts_on_success(self, pack_sync: list[bookkeeping.PackSyncResult]) -> None:
    pack_sync.append(OK_RESULT)
    summary = await company_jobs.sync_booking_templates()
    assert (summary.inserted, summary.updated, summary.unchanged, summary.retired) == (1, 1, 2, 0)

  async def test_names_the_retired_slugs_so_a_retirement_is_never_silent(self, pack_sync: list[bookkeeping.PackSyncResult]) -> None:
    pack_sync.append(bookkeeping.PackSyncResult(inserted=[], updated=[], unchanged=[], retired=["gammal-mall"], errors=[]))
    summary = await company_jobs.sync_booking_templates()
    assert summary.retired_slugs == ["gammal-mall"]

  async def test_fails_when_the_catalogue_is_invalid_instead_of_reporting_success(self, pack_sync: list[bookkeeping.PackSyncResult]) -> None:
    pack_sync.append(bookkeeping.PackSyncResult(inserted=[], updated=[], unchanged=[], retired=[], errors=["packs/x.yaml: invalid"]))
    with pytest.raises(company_jobs.PackCatalogueInvalid):
      await company_jobs.sync_booking_templates()

  async def test_runs_daily_at_0430_utc_with_no_configuration_to_miss(self) -> None:
    # Accounted's fourth case refused the run without the Supabase service configuration. A Dramatiq actor always
    # has its database, so what is left to pin is that the run is scheduled at all, on Vercel's `30 4 * * *` (UTC).
    from api.worker import scheduler_middleware

    triggers = [t for func, t in scheduler_middleware.cron_triggers if getattr(func, "__self__", None) and func.__self__.actor_name == "booking_templates.sync"]
    assert len(triggers) == 1
    assert str(triggers[0]) == "cron[month='*', day='*', day_of_week='*', hour='4', minute='30']"
    assert str(triggers[0].timezone) == "UTC"


# ── POST /settings/booking-templates/import ──────────────────────────────────────────────────────────────────
# The file comes from another company, so a line's dimensions (that company's own cost centre and project codes) are
# not imported with it.


def import_body(lines: list[dict[str, Any]]) -> dict[str, Any]:
  return {"version": 1, "templates": [{"name": "Hyra", "lines": lines}]}


async def company_templates(session: AsyncSession, company_id: UUID) -> list[Any]:
  return list((await session.execute(text("SELECT * FROM booking_template_library WHERE company_id = :c"), {"c": company_id})).mappings())


class TestImportBookingTemplates:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", "/settings/booking-templates/import", json=import_body(VALID_LINES))).status_code == 401

  async def test_returns_400_for_a_template_with_fewer_than_two_lines(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    assert (await client.post("/settings/booking-templates/import", json=import_body(VALID_LINES[:1]))).status_code == 400
    assert await company_templates(session, company) == []

  async def test_imports_the_templates_into_the_active_company(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    response = await client.post("/settings/booking-templates/import", json=import_body(VALID_LINES))
    assert response.status_code == 201
    assert response.json()["imported"] == 1
    [row] = await company_templates(session, company)
    assert (row["team_id"], row["name"], row["lines"], row["is_system"]) == (None, "Hyra", VALID_LINES, False)

  async def test_leaves_the_exporting_companys_dimension_codes_out_of_the_imported_lines(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    assert (await client.post("/settings/booking-templates/import", json=import_body(TAGGED_LINES))).status_code == 201
    [row] = await company_templates(session, company)
    assert row["lines"] == VALID_LINES

  async def test_imports_a_line_whose_dimensions_bag_this_company_could_not_carry(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    # Not in Accounted's suite: the import schema omits `dimensions`, so a bag is dropped, never judged.
    lines = [{**VALID_LINES[0], "dimensions": {"projekt": "P001"}}, VALID_LINES[1]]
    assert (await client.post("/settings/booking-templates/import", json=import_body(lines))).status_code == 201
    [row] = await company_templates(session, company)
    assert row["lines"] == VALID_LINES

  async def test_returns_500_when_the_insert_fails(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await refuse_writes(session, "booking_template_library", "BEFORE INSERT")
    assert (await client.post("/settings/booking-templates/import", json=import_body(VALID_LINES))).status_code == 500


class TestExportBookingTemplates:
  async def test_answers_the_company_templates_as_a_json_attachment(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    # Not in Accounted's suite: the export answers through fileResponse at the pin.
    await insert_template(session, company_id=company)
    response = await client.get("/settings/booking-templates/export")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.headers["content-disposition"].startswith('attachment; filename="bokforingsmallar.json"')
    assert response.json()["version"] == 1
    assert [t["name"] for t in response.json()["templates"]] == ["Hyra"]
