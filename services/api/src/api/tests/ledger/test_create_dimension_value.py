"""src/lib/dimensions/__tests__/create-dimension-value.test.ts: create_dimension_value, the one rule set behind every
door that creates a dimension value (dashboard POST /dimensions/{id}/values, the v1 door, the
gnubok_create_dimension_value commit).

The queued Supabase results become the database: the dimension row a test inserts, the row the insert returns, a
UNIQUE or CHECK refusal raised by a trigger with that SQLSTATE, and a failed dimension lookup (a statement timeout no
trigger can raise on a SELECT) through the service's own `attempt`.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.accounts import ops
from api.accounts.ops import DbResult, LedgerOperationContext
from api.dimensions import registry_service
from api.dimensions.registry_service import create_dimension_value
from api.events.bus import event_bus
from api.events.types import CoreEvent
from api.models.user import User
from api.tests.ledger.conftest import insert_dimension, refuse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def context(session: AsyncSession, company: UUID, user: User) -> LedgerOperationContext:
  return LedgerOperationContext(session=session, company_id=company, log=structlog.get_logger("test"), user_id=user.id)


async def inserted_values(session: AsyncSession, dimension_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("SELECT company_id, dimension_id, code, name, is_active, start_date, end_date FROM dimension_values WHERE dimension_id = :d"), {"d": dimension_id}
  )
  return [dict(r) for r in rows.mappings()]


async def test_looks_the_dimension_up_inside_the_company_and_answers_dimension_not_found(session: AsyncSession, company: UUID, user: User) -> None:
  # A dimension of ANOTHER company is as absent as a missing one: the lookup filters on company_id.
  other_company = await registry_company(session, user)
  foreign = await insert_dimension(session, other_company, 6, "Projekt", resets_annually=False)
  for dimension_id in (str(uuid4()), str(foreign)):
    outcome = await create_dimension_value(context(session, company, user), dimension_id, {"code": "P001", "name": "X"})
    assert (outcome.ok, outcome.code, outcome.details) == (False, "DIMENSION_NOT_FOUND", {"dimension_id": dimension_id})


async def registry_company(session: AsyncSession, user: User) -> UUID:
  from api.tests.tenancy.conftest import make_company

  return await make_company(session, user, name="Annat AB", active=False)


async def test_refuses_start_end_dates_on_a_resets_annually_dimension_and_writes_nothing(session: AsyncSession, company: UUID, user: User) -> None:
  dim = await insert_dimension(session, company, 1, "Kostnadsställe", resets_annually=True)
  outcome = await create_dimension_value(context(session, company, user), str(dim), {"code": "KS01", "name": "Kontoret", "end_date": "2026-12-31"})
  assert (outcome.ok, outcome.code) == (False, "DIMENSION_VALUE_DATES_NOT_ALLOWED")
  assert await inserted_values(session, dim) == []


async def test_treats_explicit_null_dates_on_a_resets_annually_dimension_as_no_dates(session: AsyncSession, company: UUID, user: User) -> None:
  dim = await insert_dimension(session, company, 1, "Kostnadsställe", resets_annually=True)
  body = {"code": "KS01", "name": "Kontoret", "start_date": None, "end_date": None}
  outcome = await create_dimension_value(context(session, company, user), str(dim), body)
  assert outcome.ok is True
  ((row,),) = [await inserted_values(session, dim)]
  assert (row["start_date"], row["end_date"]) == (None, None)


async def test_inserts_company_scoped_active_by_default_and_answers_created(session: AsyncSession, company: UUID, user: User) -> None:
  dim = await insert_dimension(session, company, 6, "Projekt", resets_annually=False)
  outcome = await create_dimension_value(context(session, company, user), str(dim), {"code": "P001", "name": "Villa Almgren", "start_date": "2026-01-01"})
  assert (outcome.ok, outcome.created) == (True, True)
  data = outcome.data
  assert {k: data[k] for k in ("dimension_id", "code", "name", "is_active", "start_date", "end_date")} == {
    "dimension_id": dim,
    "code": "P001",
    "name": "Villa Almgren",
    "is_active": True,
    "start_date": date(2026, 1, 1),
    "end_date": None,
  }
  assert data["id"] is not None
  assert data["created_at"] is not None
  assert await inserted_values(session, dim) == [
    {
      "company_id": company,
      "dimension_id": dim,
      "code": "P001",
      "name": "Villa Almgren",
      "is_active": True,
      "start_date": date(2026, 1, 1),
      "end_date": None,
    }
  ]


async def test_honours_is_active_false_the_value_is_created_archived_in_one_write(session: AsyncSession, company: UUID, user: User) -> None:
  dim = await insert_dimension(session, company, 6, "Projekt", resets_annually=False)
  outcome = await create_dimension_value(context(session, company, user), str(dim), {"code": "P001", "name": "Villa Almgren", "is_active": False})
  assert outcome.ok is True
  assert [row["is_active"] for row in await inserted_values(session, dim)] == [False]


async def test_a_dry_run_checks_the_dimension_and_the_date_rule_previews_the_row_and_writes_nothing(session: AsyncSession, company: UUID, user: User) -> None:
  dim = await insert_dimension(session, company, 6, "Projekt", resets_annually=False)
  outcome = await create_dimension_value(context(session, company, user), str(dim), {"code": "P001", "name": "Villa Almgren", "is_active": False}, dry_run=True)
  assert (outcome.ok, outcome.dry_run) == (True, True)
  assert outcome.preview == {
    "id": None,
    "dimension_id": str(dim),
    "code": "P001",
    "name": "Villa Almgren",
    "is_active": False,
    "start_date": None,
    "end_date": None,
    "created_at": None,
  }
  assert await inserted_values(session, dim) == []


async def test_answers_dimension_value_duplicate_code_when_the_unique_refuses_the_code(session: AsyncSession, company: UUID, user: User) -> None:
  dim = await insert_dimension(session, company, 6, "Projekt", resets_annually=False)
  await refuse(session, "dimension_values", "BEFORE INSERT", "duplicate key value", "23505")
  outcome = await create_dimension_value(context(session, company, user), str(dim), {"code": "P001", "name": "Villa Almgren"})
  assert (outcome.ok, outcome.code, outcome.details) == (False, "DIMENSION_VALUE_DUPLICATE_CODE", {"code": "P001"})


async def test_answers_dimension_value_create_failed_for_any_other_insert_failure(session: AsyncSession, company: UUID, user: User) -> None:
  dim = await insert_dimension(session, company, 6, "Projekt", resets_annually=False)
  await refuse(session, "dimension_values", "BEFORE INSERT", "check violation", "23514")
  outcome = await create_dimension_value(context(session, company, user), str(dim), {"code": "P001", "name": "Villa Almgren"})
  assert (outcome.ok, outcome.code) == (False, "DIMENSION_VALUE_CREATE_FAILED")


async def test_hands_a_failed_dimension_lookup_to_the_door_as_the_raw_error(
  session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  db_error = DBAPIError("SELECT id, resets_annually FROM dimensions", {}, Exception("canceling statement due to statement timeout"))
  real_attempt = ops.attempt

  async def timing_out(session_: AsyncSession, statement: Any, params: Any = None) -> DbResult:
    if isinstance(statement, str) and "FROM dimensions" in statement:
      return DbResult(rows=[], error=db_error)
    return await real_attempt(session_, statement, params)

  monkeypatch.setattr(registry_service, "attempt", timing_out)
  outcome = await create_dimension_value(context(session, company, user), str(uuid4()), {"code": "P001", "name": "Villa Almgren"})
  assert (outcome.ok, outcome.code) == (False, "UNKNOWN_ERROR")
  assert outcome.error is db_error


@pytest.fixture
def created_events(monkeypatch: pytest.MonkeyPatch) -> list[CoreEvent]:
  events: list[CoreEvent] = []

  async def emit(ev: CoreEvent, *, session: object) -> None:
    if ev.type == "dimension_value.created":
      events.append(ev)

  monkeypatch.setattr(event_bus, "emit", emit)
  return events


class TestCreateDimensionValueEvents:
  """createDimensionValue events (accounted#193)."""

  async def test_announces_the_new_value_with_its_dimension_dimension_value_created(
    self, session: AsyncSession, company: UUID, user: User, created_events: list[CoreEvent]
  ) -> None:
    dim = await insert_dimension(session, company, 6, "Projekt", resets_annually=False)
    outcome = await create_dimension_value(context(session, company, user), str(dim), {"code": "P001", "name": "Villa Almgren"})

    assert len(created_events) == 1
    assert created_events[0].payload.model_dump(by_alias=True) == {
      "dimensionValue": {
        "id": str(outcome.data["id"]),
        "dimension_id": str(dim),
        "sie_dim_no": 6,
        "dimension_name": "Projekt",
        "code": "P001",
        "name": "Villa Almgren",
        "is_active": True,
        "start_date": None,
        "end_date": None,
      },
      "previousName": None,
      "userId": str(user.id),
      "companyId": str(company),
    }

  async def test_announces_nothing_for_a_dry_run_or_a_refused_code(
    self, session: AsyncSession, company: UUID, user: User, created_events: list[CoreEvent]
  ) -> None:
    dim = await insert_dimension(session, company, 6, "Projekt", resets_annually=False)
    await create_dimension_value(context(session, company, user), str(dim), {"code": "P001", "name": "X"}, dry_run=True)
    await refuse(session, "dimension_values", "BEFORE INSERT", "duplicate key value", "23505")
    await create_dimension_value(context(session, company, user), str(dim), {"code": "P001", "name": "X"})

    assert created_events == []
