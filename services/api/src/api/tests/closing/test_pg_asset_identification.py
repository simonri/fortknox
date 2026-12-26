"""Port of src/lib/bokslut/assets/__tests__/identification.test.ts (9 cases) against Postgres: the identifieringsuppgifter
of a building and of a vehicle (BFNAR 2013:2 punkt 4.5)."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.closing import repository
from api.closing.asset_identification import AssetIdentificationSchema, identification_fields_for, list_car_benefits, update_asset_identification
from api.common.zod import safe_parse
from api.settings import settings
from api.tests.assets.pg_assets import insert_building
from api.tests.fixtures.payroll import insert_employee
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BLANK = {"fastighetsbeteckning": None, "taxeringsvarde": None, "registration_number": None, "employee_benefit_id": None}


@pytest_asyncio.fixture
async def seed(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Seeded:
  seeded = await seed_company(session)
  monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", str(seeded.company_id))
  return seeded


async def insert_benefit(session: AsyncSession, seed: Seeded, kind: str = "car", valid_from: date = date(2026, 1, 1)) -> str:
  employee = await insert_employee(session, seed.company_id, seed.user_id, first_name="Anna", last_name="Svensson")
  inserted = await session.execute(
    text("""
      INSERT INTO employee_benefits (employee_id, company_id, user_id, benefit_type, description, monthly_value, valid_from)
      VALUES (:e, :c, :u, :kind, 'Volvo XC40', 3000, :start) RETURNING id
    """),
    {"e": employee, "c": seed.company_id, "u": seed.user_id, "kind": kind, "start": valid_from},
  )
  return str(inserted.scalar_one())


async def insert_vehicle(session: AsyncSession, seed: Seeded) -> UUID:
  return await insert_building(session, seed, category="vehicle", asset_account="1240", accumulated_account="1249", expense_account="7834", life=60)


async def stored(session: AsyncSession, asset_id: UUID) -> dict[str, Any]:
  row = await session.execute(text(f"SELECT {', '.join(BLANK)} FROM assets WHERE id = :a"), {"a": asset_id})
  return dict(row.mappings().one())


async def test_the_fields_of_each_category() -> None:
  assert identification_fields_for("building") == ("fastighetsbeteckning", "taxeringsvarde")
  assert identification_fields_for("vehicle") == ("registration_number", "employee_benefit_id")
  assert identification_fields_for("computer") == ()


async def test_the_schema_refuses_unknown_fields_and_a_negative_taxeringsvarde() -> None:
  assert not safe_parse(AssetIdentificationSchema, {"acquisition_cost": 1}).success
  assert not safe_parse(AssetIdentificationSchema, {"taxeringsvarde": -1}).success
  assert safe_parse(AssetIdentificationSchema, {"taxeringsvarde": 1_250_000}).success


class TestUpdate:
  async def test_is_closed_outside_the_rollout(self, session: AsyncSession, seed: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    vehicle = await insert_vehicle(session, seed)
    monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", "")
    outcome = await update_asset_identification(session, seed.company_id, str(vehicle), {"registration_number": "ABC123"})
    assert (outcome.ok, outcome.code) == (False, "COMMITMENTS_UNAVAILABLE")
    assert (await list_car_benefits(session, seed.company_id)).code == "COMMITMENTS_UNAVAILABLE"
    assert await stored(session, vehicle) == BLANK

  async def test_an_asset_the_company_does_not_have(self, session: AsyncSession, seed: Seeded) -> None:
    others = await insert_vehicle(session, await seed_company(session))
    for asset in (uuid4(), others):
      outcome = await update_asset_identification(session, seed.company_id, str(asset), {"registration_number": "ABC123"})
      assert (outcome.ok, outcome.code) == (False, "ASSET_NOT_FOUND")

  async def test_refuses_a_vehicle_field_on_a_building_but_lets_it_be_cleared(self, session: AsyncSession, seed: Seeded) -> None:
    building = await insert_building(session, seed)
    outcome = await update_asset_identification(session, seed.company_id, str(building), {"registration_number": "ABC123"})
    assert (outcome.ok, outcome.code, outcome.details) == (False, "ASSET_IDENTIFICATION_INVALID", {"fields": ["registration_number"]})
    assert await stored(session, building) == BLANK
    cleared = await update_asset_identification(session, seed.company_id, str(building), {"registration_number": "", "employee_benefit_id": None})
    assert cleared.ok
    assert cleared.data == {"asset_id": str(building), **BLANK}

  async def test_links_a_vehicle_to_a_car_benefit_of_the_company_only(self, session: AsyncSession, seed: Seeded) -> None:
    vehicle = await insert_vehicle(session, seed)
    meals = await insert_benefit(session, seed, "meals")
    elsewhere = await insert_benefit(session, await seed_company(session))
    for benefit in (meals, elsewhere):
      outcome = await update_asset_identification(session, seed.company_id, str(vehicle), {"employee_benefit_id": benefit})
      assert (outcome.ok, outcome.code, outcome.details) == (False, "COMMITMENTS_REFERENCE_NOT_FOUND", {"field": "employee_benefit_id"})
    assert await stored(session, vehicle) == BLANK

  async def test_saves_a_building_with_its_taxeringsvarde_to_the_ore(self, session: AsyncSession, seed: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    building = await insert_building(session, seed)
    written: list[dict[str, Any]] = []
    update = repository.update_asset

    async def recorded(*args: Any) -> bool:
      written.append(args[-1])
      return await update(*args)

    monkeypatch.setattr(repository, "update_asset", recorded)
    given = {"fastighetsbeteckning": "Uppsala Kungsängen 1:23", "taxeringsvarde": Decimal("1250000.005")}
    outcome = await update_asset_identification(session, seed.company_id, str(building), given)
    saved = {**BLANK, "fastighetsbeteckning": "Uppsala Kungsängen 1:23", "taxeringsvarde": Decimal("1250000.01")}
    assert outcome.ok
    assert outcome.data == {"asset_id": str(building), **saved}
    assert written == [{"fastighetsbeteckning": "Uppsala Kungsängen 1:23", "taxeringsvarde": Decimal("1250000.01")}]
    # A field left out keeps its value, a blank text clears it.
    outcome = await update_asset_identification(session, seed.company_id, str(building), {"fastighetsbeteckning": ""})
    assert outcome.data == {"asset_id": str(building), **saved, "fastighetsbeteckning": None}

  async def test_saves_a_vehicles_registration_number_in_capitals_with_its_car_benefit(self, session: AsyncSession, seed: Seeded) -> None:
    vehicle, benefit = await insert_vehicle(session, seed), await insert_benefit(session, seed)
    given = {"registration_number": "abc123", "employee_benefit_id": benefit}
    outcome = await update_asset_identification(session, seed.company_id, str(vehicle), given)
    assert outcome.ok
    assert await stored(session, vehicle) == {**BLANK, "registration_number": "ABC123", "employee_benefit_id": UUID(benefit)}


async def test_lists_the_companys_car_benefits_with_the_employees_name_the_latest_first(session: AsyncSession, seed: Seeded) -> None:
  earlier, later = await insert_benefit(session, seed), await insert_benefit(session, seed, valid_from=date(2026, 7, 1))
  await insert_benefit(session, seed, "meals")
  await insert_benefit(session, await seed_company(session))
  outcome = await list_car_benefits(session, seed.company_id)
  assert outcome.ok
  car = {"description": "Volvo XC40", "employee_name": "Anna Svensson", "valid_to": None}
  assert outcome.data == {
    "benefits": [{**car, "employee_benefit_id": later, "valid_from": "2026-07-01"}, {**car, "employee_benefit_id": earlier, "valid_from": "2026-01-01"}]
  }
