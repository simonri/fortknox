"""Ports of the dimension registry route tests:

- src/app/api/dimensions/__tests__/route.test.ts (4: GET /dimensions)
- src/app/api/dimensions/__tests__/create-dimension.test.ts (6: POST /dimensions)
- src/app/api/dimensions/__tests__/id.test.ts (11: PATCH/DELETE /dimensions/{id})
- src/app/api/dimensions/__tests__/values.test.ts (7: POST /dimensions/{id}/values)
- src/app/api/dimensions/__tests__/value-id.test.ts (11: PATCH/DELETE /dimensions/{id}/values/{value_id}, with the
  dimension_value.* events the PATCH emits; plus the uuid path guard)

The routes run against the migrated database: the TS's queued rows are inserted, and its queued database errors are
the real guards (enforce_dimension_registry_guards, enforce_dimension_value_retention, the UNIQUE on the code) or a
statement refused on purpose (`refuse`).
"""

from uuid import UUID, uuid4

import httpx
import pytest
from api.events.bus import event_bus
from api.events.types import CoreEvent
from api.models.user import User
from api.tests.ledger.conftest import anonymous, insert_dimension, insert_dimension_value, insert_entry, insert_period, refuse
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def dimension_numbers(session: AsyncSession, company: UUID) -> list[int]:
  rows = await session.execute(text("SELECT sie_dim_no FROM dimensions WHERE company_id = :c ORDER BY sie_dim_no"), {"c": company})
  return [r.sie_dim_no for r in rows]


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[CoreEvent]:
  events: list[CoreEvent] = []

  async def emit(ev: CoreEvent, *, session: AsyncSession | None) -> None:
    events.append(ev)

  monkeypatch.setattr(event_bus, "emit", emit)
  return events


class TestListDimensions:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/dimensions")).status_code == 401

  async def test_ensures_system_dims_exist_then_returns_dimensions_with_nested_values(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    await session.execute(
      text("INSERT INTO dimensions (company_id, sie_dim_no, name, resets_annually, is_system, sort_order) VALUES (:c, 6, 'Projekt', false, true, 20)"),
      {"c": company},
    )
    projekt = (await session.execute(text("SELECT id FROM dimensions WHERE company_id = :c AND sie_dim_no = 6"), {"c": company})).scalar_one()
    await session.execute(
      text("""
        INSERT INTO dimension_values (company_id, dimension_id, code, name, is_active, start_date, end_date)
        VALUES (:c, :d, 'P001', 'Projekt Björk', false, '2026-01-01', '2026-06-30')
      """),
      {"c": company, "d": projekt},
    )

    res = await client.get("/dimensions")
    assert res.status_code == 200
    dims = res.json()["dimensions"]
    # ensure_company_dimensions seeded Kostnadsställe (1) next to the existing Projekt (6), sorted by sort_order.
    assert len(dims) == 2
    kst = dims[0]
    assert {k: kst[k] for k in ("sie_dim_no", "name", "resets_annually", "is_system")} == {
      "sie_dim_no": 1,
      "name": "Kostnadsställe",
      "resets_annually": True,
      "is_system": True,
    }
    kst_id = (await session.execute(text("SELECT id FROM dimensions WHERE company_id = :c AND sie_dim_no = 1"), {"c": company})).scalar_one()
    await session.execute(
      text("INSERT INTO dimension_values (company_id, dimension_id, code, name) VALUES (:c, :d, 'BUTIK', 'Butiken')"), {"c": company, "d": kst_id}
    )
    dims = (await client.get("/dimensions")).json()["dimensions"]
    assert [{k: v for k, v in value.items() if k != "id"} for value in dims[0]["values"]] == [
      {"code": "BUTIK", "name": "Butiken", "is_active": True, "start_date": None, "end_date": None}
    ]
    assert [{k: v for k, v in value.items() if k != "id"} for value in dims[1]["values"]] == [
      {"code": "P001", "name": "Projekt Björk", "is_active": False, "start_date": "2026-01-01", "end_date": "2026-06-30"}
    ]

  async def test_returns_a_dimension_with_an_empty_values_array_when_it_has_no_values(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get("/dimensions")
    assert res.status_code == 200
    assert res.json()["dimensions"][0]["values"] == []

  async def test_returns_500_when_the_ensure_step_fails(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await refuse(session, "dimensions", "BEFORE INSERT", errcode="XX000")
    res = await client.get("/dimensions")
    assert res.status_code == 500
    assert res.json()["error"]["code"]


class TestCreateDimension:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", "/dimensions", json={"name": "Avdelning"})).status_code == 401

  async def test_picks_the_next_free_number_from_20_when_sie_dim_no_is_omitted(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await insert_dimension(session, company, 20, "Tjugo")
    res = await client.post("/dimensions", json={"name": "Avdelning"})
    assert res.status_code == 201
    dimension = res.json()["data"]["dimension"]
    assert dimension["sie_dim_no"] == 21
    assert dimension["is_system"] is False

  async def test_auto_picks_exactly_21_pinned_via_the_self_parent_guard_message(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await insert_dimension(session, company, 20, "Tjugo")
    res = await client.post("/dimensions", json={"name": "Avdelning", "parent_sie_dim_no": 21})
    assert res.status_code == 400
    error = res.json()["error"]
    assert error["code"] == "DIMENSION_PARENT_INVALID"
    assert error["message"] == "En dimension kan inte vara sin egen överordnade dimension."

  async def test_returns_409_dimension_number_taken_for_an_explicitly_taken_number(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/dimensions", json={"name": "Projekt igen", "sie_dim_no": 6})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "DIMENSION_NUMBER_TAKEN"

  async def test_returns_400_dimension_parent_invalid_for_an_unknown_parent(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/dimensions", json={"name": "Avdelning", "sie_dim_no": 30, "parent_sie_dim_no": 99})
    assert res.status_code == 400
    error = res.json()["error"]
    assert error["code"] == "DIMENSION_PARENT_INVALID"
    assert "99" in error["message"]

  async def test_creates_an_explicit_number_dimension_with_the_201_data_dimension_shape(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/dimensions", json={"name": "Maskin", "sie_dim_no": 30, "parent_sie_dim_no": 6, "resets_annually": False})
    assert res.status_code == 201
    dimension = res.json()["data"]["dimension"]
    assert {k: v for k, v in dimension.items() if k != "id"} == {
      "sie_dim_no": 30,
      "name": "Maskin",
      "parent_sie_dim_no": 6,
      "resets_annually": False,
      "is_system": False,
      "is_active": True,
      "sort_order": 100,
    }


class TestPatchDimension:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "PATCH", f"/dimensions/{uuid4()}", json={"name": "Avdelning"})).status_code == 401

  async def test_rejects_an_empty_body_with_400(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.patch(f"/dimensions/{uuid4()}", json={})).status_code == 400

  async def test_returns_404_when_the_dimension_does_not_belong_to_the_company(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    other = await make_company(session, user, name="Other AB", active=False)
    foreign = await insert_dimension(session, other, 7, "Främmande")
    res = await client.patch(f"/dimensions/{foreign}", json={"name": "Avdelning"})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "DIMENSION_NOT_FOUND"

  async def test_rejects_renaming_a_system_dimension_with_400_dimension_system_rename(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    kst = await insert_dimension(session, company, 1, "Kostnadsställe", is_system=True)
    res = await client.patch(f"/dimensions/{kst}", json={"name": "Avdelning"})
    assert res.status_code == 400
    error = res.json()["error"]
    assert error["code"] == "DIMENSION_SYSTEM_RENAME"
    assert error["message"] == "Systemdimensioner kan inte döpas om."

  async def test_allows_archiving_a_system_dimension(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    kst = await insert_dimension(session, company, 1, "Kostnadsställe", is_system=True)
    res = await client.patch(f"/dimensions/{kst}", json={"is_active": False})
    assert res.status_code == 200
    assert res.json()["data"]["is_active"] is False

  async def test_renames_a_non_system_dimension(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    dim = await insert_dimension(session, company, 7, "Dimension 7")
    res = await client.patch(f"/dimensions/{dim}", json={"name": "Avdelning", "sort_order": 30})
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["name"], data["sort_order"]) == ("Avdelning", 30)


class TestDeleteDimension:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "DELETE", f"/dimensions/{uuid4()}")).status_code == 401

  async def test_returns_404_when_the_dimension_does_not_belong_to_the_company(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    other = await make_company(session, user, name="Other AB", active=False)
    foreign = await insert_dimension(session, other, 7, "Främmande")
    res = await client.delete(f"/dimensions/{foreign}")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "DIMENSION_NOT_FOUND"

  async def test_refuses_a_system_dimension_with_400_dimension_system_delete(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    kst = await insert_dimension(session, company, 1, "Kostnadsställe", is_system=True)
    res = await client.delete(f"/dimensions/{kst}")
    assert res.status_code == 400
    error = res.json()["error"]
    assert error["code"] == "DIMENSION_SYSTEM_DELETE"
    assert "avaktivera" in error["message"]

  async def test_surfaces_the_db_guard_verbatim_as_409_when_posted_lines_carry_the_number(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    dim = await insert_dimension(session, company, 7, "Avdelning")
    await insert_dimension_value(session, company, dim, "A1")
    period = await insert_period(session, company, user.id)
    await insert_entry(session, company, user.id, period, [("5010", 100, 0, {"7": "A1"}), ("1930", 0, 100)])
    res = await client.delete(f"/dimensions/{dim}")
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "DIMENSION_REFERENCED"
    assert "Avdelning" in error["message"]

  async def test_deletes_an_unused_custom_dimension(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    dim = await insert_dimension(session, company, 7, "Avdelning")
    res = await client.delete(f"/dimensions/{dim}")
    assert res.status_code == 200
    assert res.json()["success"] is True
    assert 7 not in await dimension_numbers(session, company)


class TestCreateDimensionValue:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", f"/dimensions/{uuid4()}/values", json={"code": "P001", "name": "Projekt Björk"})).status_code == 401

  @pytest.mark.parametrize("code", ["P 001", "A" * 21, "P{1}"], ids=["space in code", "too long (>20 chars)", "SIE-breaking char"])
  async def test_rejects_an_invalid_code_with_400(self, client: httpx.AsyncClient, company: UUID, code: str) -> None:
    assert (await client.post(f"/dimensions/{uuid4()}/values", json={"code": code, "name": "Projekt"})).status_code == 400

  async def test_rejects_end_date_before_start_date_with_400(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post(f"/dimensions/{uuid4()}/values", json={"code": "P001", "name": "Projekt", "start_date": "2026-06-01", "end_date": "2026-01-01"})
    assert res.status_code == 400

  async def test_returns_404_when_the_dimension_does_not_belong_to_the_company(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    other = await make_company(session, user, name="Other AB", active=False)
    foreign = await insert_dimension(session, other, 6, "Projekt", is_system=True, resets_annually=False)
    res = await client.post(f"/dimensions/{foreign}/values", json={"code": "P001", "name": "Projekt Björk"})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "DIMENSION_NOT_FOUND"

  async def test_rejects_start_end_dates_on_a_resets_annually_dimension_with_400(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    # Kostnadsställe-style dims reset annually: value date ranges only mean something on accumulating dims.
    kst = await insert_dimension(session, company, 1, "Kostnadsställe", is_system=True, resets_annually=True)
    res = await client.post(f"/dimensions/{kst}/values", json={"code": "KS01", "name": "Kontoret", "start_date": "2026-01-01"})
    assert res.status_code == 400
    error = res.json()["error"]
    assert error["code"] == "DIMENSION_VALUE_DATES_NOT_ALLOWED"
    assert error["message"] == "Datum kan bara sättas på ackumulerande dimensioner (t.ex. projekt)."

  async def test_creates_a_value_as_archived_when_is_active_false(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    dim = await insert_dimension(session, company, 6, "Projekt", is_system=True, resets_annually=False)
    res = await client.post(f"/dimensions/{dim}/values", json={"code": "NEDLAGD", "name": "Nedlagd avdelning", "is_active": False})
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["is_active"] is False
    stored = (await session.execute(text("SELECT is_active FROM dimension_values WHERE id = :id"), {"id": data["id"]})).scalar_one()
    assert stored is False

  async def test_returns_409_with_a_swedish_message_on_a_duplicate_code(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    dim = await insert_dimension(session, company, 6, "Projekt", is_system=True, resets_annually=False)
    await insert_dimension_value(session, company, dim, "P001")
    res = await client.post(f"/dimensions/{dim}/values", json={"code": "P001", "name": "Projekt Björk"})
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "DIMENSION_VALUE_DUPLICATE_CODE"
    assert error["message"] == "Ett värde med samma kod finns redan i dimensionen."

  async def test_creates_a_value_with_swedish_chars_in_the_code(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    dim = await insert_dimension(session, company, 1, "Kostnadsställe", is_system=True)
    res = await client.post(f"/dimensions/{dim}/values", json={"code": "GÖTEBORG", "name": "Göteborgskontoret"})
    assert res.status_code == 200
    assert res.json()["data"]["code"] == "GÖTEBORG"


class TestPatchDimensionValue:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "PATCH", f"/dimensions/{uuid4()}/values/{uuid4()}", json={"name": "Nytt namn"})).status_code == 401

  async def test_rejects_an_empty_body_with_400(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.patch(f"/dimensions/{uuid4()}/values/{uuid4()}", json={})).status_code == 400

  async def test_returns_404_when_the_value_does_not_exist_in_the_company(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    other = await make_company(session, user, name="Other AB", active=False)
    dim = await insert_dimension(session, other, 1, "Kostnadsställe", is_system=True)
    value = await insert_dimension_value(session, other, dim, "BUTIK")
    res = await client.patch(f"/dimensions/{dim}/values/{value}", json={"name": "Nytt namn"})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "DIMENSION_VALUE_NOT_FOUND"

  async def test_answers_404_for_a_path_id_that_is_not_a_uuid_before_any_read(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.patch(f"/dimensions/{uuid4()}/values/v1", json={"name": "Nytt namn"})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "DIMENSION_VALUE_NOT_FOUND"

  async def test_archives_a_value_via_is_active_false_and_emits_dimension_value_archived(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, emitted: list[CoreEvent]
  ) -> None:
    # The request carries end_date: the parent is accumulating, so dates are allowed.
    dim = await insert_dimension(session, company, 6, "Projekt", is_system=True, resets_annually=False)
    value = await insert_dimension_value(session, company, dim, "BUTIK", name="Butiken")
    res = await client.patch(f"/dimensions/{dim}/values/{value}", json={"is_active": False, "end_date": "2026-06-30"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["is_active"] is False
    assert data["end_date"] == "2026-06-30"
    # The code is untouched: immutable in v1.
    assert data["code"] == "BUTIK"
    assert [e.type for e in emitted] == ["dimension_value.archived"]
    payload = emitted[0].payload
    assert payload.dimension_value.model_dump() == {
      "id": str(value),
      "dimension_id": str(dim),
      "sie_dim_no": 6,
      "dimension_name": "Projekt",
      "code": "BUTIK",
      "name": "Butiken",
      "is_active": False,
      "start_date": None,
      "end_date": "2026-06-30",
    }
    assert payload.previous_name is None
    assert (payload.company_id, payload.user_id) == (str(company), str(user.id))

  async def test_a_rename_emits_dimension_value_renamed_with_the_old_name(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, emitted: list[CoreEvent]
  ) -> None:
    dim = await insert_dimension(session, company, 6, "Projekt", is_system=True, resets_annually=False)
    value = await insert_dimension_value(session, company, dim, "BUTIK", name="Butiken")
    res = await client.patch(f"/dimensions/{dim}/values/{value}", json={"name": "Butiken Södermalm"})
    assert res.status_code == 200
    assert [e.type for e in emitted] == ["dimension_value.renamed"]
    assert emitted[0].payload.dimension_value.name == "Butiken Södermalm"
    assert emitted[0].payload.previous_name == "Butiken"

  async def test_rejects_start_end_dates_on_a_resets_annually_dimension_with_400_writing_and_emitting_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, emitted: list[CoreEvent]
  ) -> None:
    kst = await insert_dimension(session, company, 1, "Kostnadsställe", is_system=True, resets_annually=True)
    value = await insert_dimension_value(session, company, kst, "KS01")
    res = await client.patch(f"/dimensions/{kst}/values/{value}", json={"start_date": "2026-01-01"})
    assert res.status_code == 400
    error = res.json()["error"]
    assert error["code"] == "DIMENSION_VALUE_DATES_NOT_ALLOWED"
    assert error["message"] == "Datum kan bara sättas på ackumulerande dimensioner (t.ex. projekt)."
    assert emitted == []
    start = (await session.execute(text("SELECT start_date FROM dimension_values WHERE id = :v"), {"v": value})).scalar_one()
    assert start is None

  async def test_allows_clearing_dates_on_any_dimension_emitting_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, emitted: list[CoreEvent]
  ) -> None:
    # An explicit null clears the field, a harmless no-op on any dimension (a resets-annually one too).
    kst = await insert_dimension(session, company, 1, "Kostnadsställe", is_system=True, resets_annually=True)
    value = await insert_dimension_value(session, company, kst, "KS01")
    res = await client.patch(f"/dimensions/{kst}/values/{value}", json={"start_date": None, "end_date": None})
    assert res.status_code == 200
    assert emitted == []


class TestDeleteDimensionValue:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "DELETE", f"/dimensions/{uuid4()}/values/{uuid4()}")).status_code == 401

  async def test_surfaces_the_retention_trigger_as_409_with_the_triggers_swedish_message(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    kst = await insert_dimension(session, company, 1, "Kostnadsställe", is_system=True)
    value = await insert_dimension_value(session, company, kst, "BUTIK")
    period = await insert_period(session, company, user.id)
    await insert_entry(session, company, user.id, period, [("5010", 100, 0, {"1": "BUTIK"}), ("1930", 0, 100)])
    res = await client.delete(f"/dimensions/{kst}/values/{value}")
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "DIMENSION_VALUE_REFERENCED"
    # The trigger's message (naming the code) is surfaced verbatim for the toast (the TS mocked its text; this is the
    # trigger's own).
    assert error["message"] == 'Värdet "BUTIK" används på bokförda verifikat och kan inte tas bort: arkivera det istället.'
    assert "arkivera det istället" in error["message"]

  async def test_returns_404_when_nothing_was_deleted(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.delete(f"/dimensions/{uuid4()}/values/{uuid4()}")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "DIMENSION_VALUE_NOT_FOUND"

  async def test_deletes_an_unreferenced_value(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    kst = await insert_dimension(session, company, 1, "Kostnadsställe", is_system=True)
    value = await insert_dimension_value(session, company, kst, "BUTIK")
    res = await client.delete(f"/dimensions/{kst}/values/{value}")
    assert res.status_code == 200
    assert res.json()["success"] is True
    assert (await session.execute(text("SELECT count(*) FROM dimension_values WHERE id = :id"), {"id": value})).scalar_one() == 0
