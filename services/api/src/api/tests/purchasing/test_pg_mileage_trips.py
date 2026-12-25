"""Port of tests/pg/mileage-trips.pg.test.ts (migration 20260807084705_mileage_trips and its follow-ups): a booked trip is
underlag that can neither be deleted nor changed, a draft trip can, and the odometer CHECK.

The two RLS cases (Fortknox has no RLS, PLAN 4.1 step 4) run on the two layers that replace the policies: reads on
company_scope, and the insert on POST /mileage/trips, which takes the company from the session, never from the body."""

from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import pytest
from api.companies.scoping import company_scope
from api.models.purchasing import MileageTrip
from api.models.user import User
from api.tests.fixtures.pg import insert_posted_journal_entry, insert_user, refused, scalar, seed_company
from api.tests.tenancy.conftest import make_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_trip(
  session: AsyncSession, company_id: UUID, user_id: UUID, *, status: str = "draft", odometer_start: int | None = None, odometer_end: int | None = None
) -> UUID:
  trip_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO mileage_trips
        (id, company_id, user_id, trip_date, distance_km, from_location, to_location, purpose, status, odometer_start, odometer_end)
      VALUES (:id, :c, :u, :d, :km, 'Kontoret', 'Kunden', 'Kundbesök', :status, :start, :end)
    """),
    {
      "id": trip_id,
      "c": company_id,
      "u": user_id,
      "d": date(2026, 5, 10),
      "km": Decimal("32.3"),
      "status": status,
      "start": odometer_start,
      "end": odometer_end,
    },
  )
  return trip_id


async def changed(session: AsyncSession, sql: str, trip_id: UUID) -> list[UUID]:
  """The rows the statement touched."""
  return list((await session.execute(text(f"{sql} WHERE id = :id RETURNING id"), {"id": trip_id})).scalars())


class TestMileageTripsAccess:
  async def test_shows_a_member_their_company_trips_and_hides_other_companies(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    own = await insert_trip(session, a.company_id, a.user_id)
    await insert_trip(session, b.company_id, b.user_id)

    async with company_scope(session, a.user_id, a.company_id):
      assert list((await session.execute(select(MileageTrip.id))).scalars()) == [own]
    # Naming the other company does not open it to someone who is not its member.
    async with company_scope(session, a.user_id, b.company_id):
      assert list((await session.execute(select(MileageTrip.id))).scalars()) == []

  async def test_blocks_inserting_a_trip_into_a_foreign_company(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    other = await make_company(session, await session.get_one(User, await insert_user(session)))
    trip = {"trip_date": "2026-05-10", "distance_km": 10, "from_location": "A", "to_location": "B", "purpose": "Test"}

    res = await client.post("/mileage/trips", json={**trip, "company_id": str(other)})

    assert res.status_code == 201
    assert await scalar(session, "SELECT count(*) FROM mileage_trips WHERE company_id = :c", c=company) == 1
    assert await scalar(session, "SELECT count(*) FROM mileage_trips WHERE company_id = :c", c=other) == 0


class TestMileageTripsRetentionTrigger:
  async def test_blocks_deleting_a_booked_trip(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    trip_id = await insert_trip(session, s.company_id, s.user_id, status="booked")
    async with refused(session, "booked mileage trip"):
      await session.execute(text("DELETE FROM mileage_trips WHERE id = :id"), {"id": trip_id})

  async def test_allows_deleting_a_draft_trip(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    trip_id = await insert_trip(session, s.company_id, s.user_id, status="draft")
    assert await changed(session, "DELETE FROM mileage_trips", trip_id) == [trip_id]


class TestMileageTripsBookedImmutability:
  """20260807113215 and 20260807114924."""

  async def test_blocks_changing_core_fields_on_a_booked_trip(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    trip_id = await insert_trip(session, s.company_id, s.user_id, status="booked")
    async with refused(session, "booked mileage trip"):
      await changed(session, "UPDATE mileage_trips SET distance_km = 999", trip_id)

  async def test_allows_a_notes_only_edit_on_a_booked_trip(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    trip_id = await insert_trip(session, s.company_id, s.user_id, status="booked")
    assert await changed(session, "UPDATE mileage_trips SET notes = 'anteckning'", trip_id) == [trip_id]

  async def test_allows_reverting_an_unlinked_claim_back_to_draft(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    trip_id = await insert_trip(session, s.company_id, s.user_id, status="booked")
    assert await changed(session, "UPDATE mileage_trips SET status = 'draft'", trip_id) == [trip_id]

  async def test_forces_a_revert_to_draft_to_clear_salary_run_id(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    run_id = await scalar(
      session,
      "INSERT INTO salary_runs (company_id, user_id, period_year, period_month, payment_date) VALUES (:c, :u, 2026, 5, '2026-05-25') RETURNING id",
      c=s.company_id,
      u=s.user_id,
    )
    trip_id = await insert_trip(session, s.company_id, s.user_id, status="booked")
    await session.execute(text("UPDATE mileage_trips SET salary_run_id = :run WHERE id = :id"), {"run": run_id, "id": trip_id})

    # A draft trip that kept its run would be paid twice: the run holds its allowance and it can be booked again.
    async with refused(session, "clear salary_run_id"):
      await changed(session, "UPDATE mileage_trips SET status = 'draft'", trip_id)
    assert await changed(session, "UPDATE mileage_trips SET status = 'draft', salary_run_id = NULL", trip_id) == [trip_id]

  async def test_blocks_unbooking_a_trip_linked_to_a_verifikat(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry_id = await insert_posted_journal_entry(session, s, voucher_number=1)
    trip_id = await insert_trip(session, s.company_id, s.user_id, status="booked")
    await session.execute(text("UPDATE mileage_trips SET journal_entry_id = :je WHERE id = :id"), {"je": entry_id, "id": trip_id})
    async with refused(session, "linked to a verifikat"):
      await changed(session, "UPDATE mileage_trips SET status = 'draft'", trip_id)


class TestMileageTripsConstraints:
  async def test_rejects_an_arrival_odometer_at_or_below_the_start_reading(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    for arrival in (1000, 1032):
      async with refused(session, "mileage_trips_odometer_order"):
        await insert_trip(session, s.company_id, s.user_id, odometer_start=1032, odometer_end=arrival)

  async def test_accepts_a_plain_km_distance_without_odometer_readings(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    trip_id = await insert_trip(session, s.company_id, s.user_id)
    assert await scalar(session, "SELECT distance_km FROM mileage_trips WHERE id = :id", id=trip_id) == Decimal("32.3")
