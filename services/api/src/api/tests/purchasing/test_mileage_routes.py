"""Ports of the /mileage route tests (purchasing.api.01):

- src/app/api/mileage/trips/__tests__/route.test.ts (7): GET and POST /mileage/trips
- src/app/api/mileage/trips/[id]/__tests__/route.test.ts (10): PATCH and DELETE /mileage/trips/{id}
- src/app/api/mileage/book/__tests__/route.test.ts (11): POST /mileage/book
- src/app/api/mileage/salary-push/__tests__/route.test.ts (8): POST /mileage/salary-push
- src/app/api/mileage/distance/__tests__/route.test.ts (4): GET /mileage/distance

The TS mocked the mileage service (listTrips, createTrip, bookMileagePeriod) and the Supabase chain; here the service
runs for real (ported early by purchasing.api.01) against trip rows, so a mocked service answer is the state that
produces it (no trips, two employees' trips, a locked period, a trip claimed by another booking). The distance
lookup's fetchDistanceSuggestion stays mocked, as the TS mocked it (no OSM traffic from tests). The salary owner stubs
(loadPayrollConfig, baseLineItemAccount) are faked with their TS behavior (purchasing_fakes)."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.expenses import mileage_distance, mileage_service
from api.expenses.mileage_service import PushToSalaryRunResult
from api.models.user import User
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.ledger.conftest import anonymous, insert_period
from api.tests.purchasing.conftest import fetch_row
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

VALID_TRIP = {"trip_date": "2026-05-10", "distance_km": 32, "from_location": "Kontoret", "to_location": "Kunden", "purpose": "Kundbesök"}
VALID_BOOK = {"from": "2026-05-01", "to": "2026-05-31", "entry_date": "2026-05-31", "counter_account": "2820"}


async def insert_trip(session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
  values: dict[str, Any] = {
    "id": uuid4(),
    "company_id": company,
    "user_id": user.id,
    "trip_date": date(2026, 5, 10),
    "vehicle_type": "own_car",
    "distance_km": 32,
    "from_location": "Kontoret",
    "to_location": "Kunden",
    "purpose": "Kundbesök",
    **columns,
  }
  cols = ", ".join(values)
  params = ", ".join(f":{k}" for k in values)
  await session.execute(text(f"INSERT INTO mileage_trips ({cols}) VALUES ({params})"), values)
  return values["id"]


async def insert_employee(session: AsyncSession, company: UUID, user: User, first: str = "Anna", last: str = "Andersson") -> UUID:
  employee_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO employees (id, user_id, company_id, first_name, last_name, personnummer, personnummer_last4, employment_start)
      VALUES (:id, :u, :c, :f, :l, 'enc', '1234', '2026-01-01')
    """),
    {"id": employee_id, "u": user.id, "c": company, "f": first, "l": last},
  )
  return employee_id


# ── GET/POST /mileage/trips ────────────────────────────────────────────────────────────────────────────────────────


async def test_list_returns_401_when_unauthenticated(app: FastAPI) -> None:
  assert (await anonymous(app, "GET", "/mileage/trips")).status_code == 401


async def test_list_returns_the_trip_list_and_forwards_filters(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  inside = await insert_trip(session, company, user, trip_date=date(2026, 5, 12))
  await insert_trip(session, company, user, trip_date=date(2026, 6, 1))
  await insert_trip(session, company, user, trip_date=date(2026, 5, 13), status="booked")
  res = await client.get("/mileage/trips", params={"from": "2026-05-01", "to": "2026-05-31", "status": "draft"})
  assert res.status_code == 200
  assert [t["id"] for t in res.json()["data"]] == [str(inside)]


async def test_create_returns_401_when_unauthenticated(app: FastAPI) -> None:
  assert (await anonymous(app, "POST", "/mileage/trips", json=VALID_TRIP)).status_code == 401


async def test_create_returns_400_on_invalid_body_missing_purpose_negative_km(client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
  res = await client.post("/mileage/trips", json={"trip_date": "2026-05-10", "distance_km": -5, "from_location": "A", "to_location": "B"})
  assert res.status_code == 400
  assert (await session.execute(text("SELECT count(*) FROM mileage_trips WHERE company_id = :c"), {"c": company})).scalar_one() == 0


async def test_create_rejects_a_formansbil_trip_without_vehicle_registration(client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
  res = await client.post("/mileage/trips", json={**VALID_TRIP, "vehicle_type": "company_car_fossil"})
  assert res.status_code == 400
  assert (await session.execute(text("SELECT count(*) FROM mileage_trips WHERE company_id = :c"), {"c": company})).scalar_one() == 0


async def test_create_rejects_odometer_end_not_above_odometer_start(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.post("/mileage/trips", json={**VALID_TRIP, "odometer_start": 1032, "odometer_end": 1000})
  assert res.status_code == 400


async def test_create_creates_the_trip_and_returns_201(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  res = await client.post("/mileage/trips", json=VALID_TRIP)
  assert res.status_code == 201
  data = res.json()["data"]
  assert data["status"] == "draft"
  row = await fetch_row(session, "mileage_trips", data["id"])
  assert row is not None
  assert (row["company_id"], row["user_id"], row["purpose"], row["created_via"]) == (company, user.id, "Kundbesök", "manual")


# ── PATCH/DELETE /mileage/trips/{id} ───────────────────────────────────────────────────────────────────────────────


async def test_patch_returns_401_when_unauthenticated(app: FastAPI) -> None:
  assert (await anonymous(app, "PATCH", f"/mileage/trips/{uuid4()}", json={"purpose": "Nytt ärende"})).status_code == 401


async def test_patch_returns_404_for_a_trip_outside_the_company(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  other = await make_company(session, user, name="Other AB", active=False)
  trip = await insert_trip(session, other, user)
  res = await client.patch(f"/mileage/trips/{trip}", json={"purpose": "Nytt ärende"})
  assert res.status_code == 404


async def test_patch_returns_409_for_a_booked_trip(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  trip = await insert_trip(session, company, user, status="booked")
  res = await client.patch(f"/mileage/trips/{trip}", json={"purpose": "Nytt ärende"})
  assert res.status_code == 409


async def test_patch_rejects_assigning_an_employee_outside_the_company(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  trip = await insert_trip(session, company, user)
  other = await make_company(session, user, name="Other AB", active=False)
  stranger = await insert_employee(session, other, user)
  res = await client.patch(f"/mileage/trips/{trip}", json={"employee_id": str(stranger)})
  assert res.status_code == 400
  assert "anställda" in res.json()["error"]


async def test_patch_rejects_switching_to_formansbil_when_neither_patch_nor_row_has_a_regnr(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  trip = await insert_trip(session, company, user)
  res = await client.patch(f"/mileage/trips/{trip}", json={"vehicle_type": "company_car_fossil"})
  assert res.status_code == 400


async def test_patch_allows_switching_to_formansbil_when_the_stored_row_already_has_a_regnr(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  trip = await insert_trip(session, company, user, vehicle_registration="ABC123")
  res = await client.patch(f"/mileage/trips/{trip}", json={"vehicle_type": "company_car_fossil"})
  assert res.status_code == 200
  assert res.json()["data"]["vehicle_type"] == "company_car_fossil"


async def test_patch_updates_a_draft_trip(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  trip = await insert_trip(session, company, user)
  res = await client.patch(f"/mileage/trips/{trip}", json={"purpose": "Nytt ärende"})
  assert res.status_code == 200
  assert res.json()["data"]["purpose"] == "Nytt ärende"
  row = await fetch_row(session, "mileage_trips", trip)
  assert row is not None
  assert (row["purpose"], row["from_location"]) == ("Nytt ärende", "Kontoret")


async def test_delete_returns_404_for_a_trip_outside_the_company(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  other = await make_company(session, user, name="Other AB", active=False)
  trip = await insert_trip(session, other, user)
  assert (await client.delete(f"/mileage/trips/{trip}")).status_code == 404
  assert await fetch_row(session, "mileage_trips", trip) is not None


async def test_delete_returns_409_for_a_booked_trip(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  trip = await insert_trip(session, company, user, status="booked")
  assert (await client.delete(f"/mileage/trips/{trip}")).status_code == 409


async def test_delete_deletes_a_draft_trip(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  trip = await insert_trip(session, company, user)
  res = await client.delete(f"/mileage/trips/{trip}")
  assert res.status_code == 200
  assert res.json()["data"]["deleted"] is True
  assert await fetch_row(session, "mileage_trips", trip) is None


# ── POST /mileage/book ─────────────────────────────────────────────────────────────────────────────────────────────


async def bookable(session: AsyncSession, company: UUID, user: User) -> None:
  await insert_period(session, company, user.id)
  await insert_accounts(session, company, user.id, "7331", "2820", "2893", "1930")


async def test_book_returns_401_when_unauthenticated(app: FastAPI) -> None:
  assert (await anonymous(app, "POST", "/mileage/book", json=VALID_BOOK)).status_code == 401


async def test_book_returns_400_on_an_inverted_date_range(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await bookable(session, company, user)
  trip = await insert_trip(session, company, user)
  res = await client.post("/mileage/book", json={**VALID_BOOK, "from": "2026-06-01"})
  assert res.status_code == 400
  assert (await fetch_row(session, "mileage_trips", trip))["status"] == "draft"  # type: ignore[index]


async def test_book_returns_400_when_the_period_has_no_unbooked_trips(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await bookable(session, company, user)
  res = await client.post("/mileage/book", json=VALID_BOOK)
  assert res.status_code == 400
  assert res.json() == {"error": "Inga obokförda resor i den valda perioden"}


async def test_book_returns_400_for_a_period_spanning_calendar_years(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await bookable(session, company, user)
  trip = await insert_trip(session, company, user, trip_date=date(2026, 1, 5))
  res = await client.post("/mileage/book", json={**VALID_BOOK, "from": "2025-12-20", "to": "2026-01-10", "entry_date": "2026-01-10"})
  assert res.status_code == 400
  assert (await fetch_row(session, "mileage_trips", trip))["status"] == "draft"  # type: ignore[index]


async def test_book_returns_409_when_a_concurrent_booking_claimed_the_trips_first(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await bookable(session, company, user)
  first = await insert_trip(session, company, user)
  await insert_trip(session, company, user, trip_date=date(2026, 5, 11))
  real_list = mileage_service.list_trips

  async def list_then_lose_one(*args: Any, **kwargs: Any) -> Any:
    trips = await real_list(*args, **kwargs)
    # Another booking claims one trip between the read and this booking's claim.
    await session.execute(text("UPDATE mileage_trips SET status = 'booked' WHERE id = :id"), {"id": first})
    return trips

  monkeypatch.setattr(mileage_service, "list_trips", list_then_lose_one)
  res = await client.post("/mileage/book", json=VALID_BOOK)
  assert res.status_code == 409
  assert res.json()["error"] == "Körjournalen ändrades samtidigt av en annan bokning. Ladda om och försök igen."
  # The partial claim was reverted: the second trip is a draft again, no verifikat exists.
  assert (await session.execute(text("SELECT count(*) FROM mileage_trips WHERE company_id = :c AND status = 'draft'"), {"c": company})).scalar_one() == 1
  assert (await session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": company})).scalar_one() == 0


async def test_book_returns_400_when_the_period_spans_several_employees(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await bookable(session, company, user)
  anna = await insert_employee(session, company, user)
  await insert_trip(session, company, user, employee_id=anna)
  await insert_trip(session, company, user)
  res = await client.post("/mileage/book", json=VALID_BOOK)
  assert res.status_code == 400
  assert "per anställd" in res.json()["error"]


async def test_book_returns_400_when_the_entry_date_is_in_a_locked_period(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await bookable(session, company, user)
  await insert_trip(session, company, user)
  await session.execute(
    text(
      "INSERT INTO company_settings (company_id, bookkeeping_locked_through) VALUES (:c, '2026-06-30')"
      + " ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = EXCLUDED.bookkeeping_locked_through"
    ),
    {"c": company},
  )
  res = await client.post("/mileage/book", json=VALID_BOOK)
  assert res.status_code == 400
  assert res.json() == {"error": "Bokföringsdatumet ligger i en stängd eller låst period"}


async def test_book_returns_400_for_a_counter_account_outside_the_request_enum(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await bookable(session, company, user)
  trip = await insert_trip(session, company, user)
  assert (await client.post("/mileage/book", json={**VALID_BOOK, "counter_account": "2440"})).status_code == 400
  assert (await fetch_row(session, "mileage_trips", trip))["status"] == "draft"  # type: ignore[index]


async def test_book_returns_400_with_the_allowed_accounts_when_the_legal_form_refuses_the_choice(
  client: httpx.AsyncClient, session: AsyncSession, user: User
) -> None:
  firm = await make_company(session, user, entity_type="enskild_firma")
  await bookable(session, firm, user)
  trip = await insert_trip(session, firm, user)
  res = await client.post("/mileage/book", json=VALID_BOOK)
  assert res.status_code == 400
  assert res.json() == {"error": "Motkontot passar inte resorna. Välj 2018 eller 1930.", "allowed": ["2018", "1930"]}
  # Refused before the trips are claimed.
  assert (await fetch_row(session, "mileage_trips", trip))["status"] == "draft"  # type: ignore[index]


@pytest.mark.parametrize(
  ("entity_type", "account", "line_text"),
  [("enskild_firma", "2018", "Milersättning, egen insättning"), ("aktiebolag", "2820", "Milersättning att utbetala")],
)
async def test_book_leaves_the_counter_account_to_the_legal_form_when_omitted(
  client: httpx.AsyncClient, session: AsyncSession, user: User, entity_type: str, account: str, line_text: str
) -> None:
  firm = await make_company(session, user, entity_type=entity_type)
  await bookable(session, firm, user)
  await insert_accounts(session, firm, user.id, "2018")
  await insert_trip(session, firm, user)
  res = await client.post("/mileage/book", json={k: v for k, v in VALID_BOOK.items() if k != "counter_account"})
  assert res.status_code == 200
  credit = (
    await session.execute(
      text("SELECT account_number, credit_amount, line_description FROM journal_entry_lines WHERE journal_entry_id = :je AND credit_amount > 0"),
      {"je": res.json()["data"]["journal_entry_id"]},
    )
  ).one()
  assert (credit[0], float(credit[1]), credit[2]) == (account, 80.0, line_text)


async def test_book_returns_the_verifikat_summary_on_success(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await bookable(session, company, user)
  trips = [await insert_trip(session, company, user, trip_date=date(2026, 5, d), distance_km=km) for d, km in ((10, 32), (12, 45.5), (20, 41.5))]
  res = await client.post("/mileage/book", json=VALID_BOOK)
  assert res.status_code == 200
  data = res.json()["data"]
  assert data["voucher_series"] == "A"
  assert isinstance(data["voucher_number"], int)
  assert data["trip_count"] == 3
  assert data["total_amount"] == 297.5
  assert data["summaries"] == [{"vehicle_type": "own_car", "trip_count": 3, "total_km": 119, "total_mil": 11.9, "rate_per_mil": 25, "amount": 297.5}]
  lines = (
    await session.execute(
      text("SELECT account_number, debit_amount, credit_amount, line_description FROM journal_entry_lines WHERE journal_entry_id = :je ORDER BY sort_order"),
      {"je": data["journal_entry_id"]},
    )
  ).all()
  assert [(a, float(d), float(c), t) for a, d, c, t in lines] == [
    ("7331", 297.5, 0.0, "Milersättning egen bil: 11.9 mil × 25 kr"),
    ("2820", 0.0, 297.5, "Milersättning att utbetala"),
  ]
  description = (await session.execute(text("SELECT description FROM journal_entries WHERE id = :je"), {"je": data["journal_entry_id"]})).scalar_one()
  assert description == "Milersättning 2026-05-01 till 2026-05-31 (3 resor, 11.9 mil)"
  for trip in trips:
    row = await fetch_row(session, "mileage_trips", trip)
    assert row is not None
    assert (row["status"], str(row["journal_entry_id"])) == ("booked", data["journal_entry_id"])


# ── GET /mileage/distance ──────────────────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def suggestions(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  """fetchDistanceSuggestion mocked: calls[0] is the answer; the rest are the (from, to) it was asked."""
  calls: list[Any] = [None]

  async def fake(from_: str, to: str) -> Any:
    calls.append((from_, to))
    return calls[0]

  monkeypatch.setattr(mileage_distance, "fetch_distance_suggestion", fake)
  return calls


async def test_distance_returns_401_when_unauthenticated(app: FastAPI, suggestions: list[Any]) -> None:
  assert (await anonymous(app, "GET", "/mileage/distance?from=A%20stad&to=B%20stad")).status_code == 401
  assert suggestions[1:] == []


async def test_distance_returns_400_when_from_or_to_is_missing_or_too_short(client: httpx.AsyncClient, company: UUID, suggestions: list[Any]) -> None:
  assert (await client.get("/mileage/distance?from=Storgatan")).status_code == 400
  assert (await client.get("/mileage/distance?from=A&to=B")).status_code == 400
  assert suggestions[1:] == []


async def test_distance_returns_the_suggestion_on_a_resolvable_route(client: httpx.AsyncClient, company: UUID, suggestions: list[Any]) -> None:
  suggestions[0] = {"distance_km": 47.3, "from_label": "Växjö, Sverige", "to_label": "Alvesta, Sverige"}
  res = await client.get("/mileage/distance?from=V%C3%A4xj%C3%B6&to=Alvesta")
  assert res.status_code == 200
  assert res.json()["data"]["distance_km"] == 47.3
  assert suggestions[1:] == [("Växjö", "Alvesta")]


async def test_distance_returns_data_null_when_no_suggestion_could_be_resolved(client: httpx.AsyncClient, company: UUID, suggestions: list[Any]) -> None:
  res = await client.get("/mileage/distance?from=hemma&to=jobbet")
  assert res.status_code == 200
  assert res.json()["data"] is None


# ── GET /mileage/export (no TS route test; Fortknox cases) ─────────────────────────────────────────────────────────


async def test_export_refuses_a_malformed_date(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.get("/mileage/export", params={"from": "2026-5-1"})
  assert res.status_code == 400
  assert res.json() == {"error": "Ogiltigt datum (ÅÅÅÅ-MM-DD)"}


async def test_export_serves_the_korjournal_oldest_first_with_driver_and_bom(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  anna = await insert_employee(session, company, user)
  await insert_trip(session, company, user, trip_date=date(2026, 5, 12), distance_km=45.5, employee_id=anna, purpose="=SUM(A1)")
  await insert_trip(session, company, user, trip_date=date(2026, 5, 10))
  res = await client.get("/mileage/export", params={"from": "2026-05-01", "to": "2026-05-31"})
  assert res.status_code == 200
  assert res.headers["content-type"] == "text/csv; charset=utf-8"
  assert (
    res.headers["content-disposition"] == "attachment; filename=\"korjournal_2026-05-01_2026-05-31.csv\"; filename*=UTF-8''korjournal_2026-05-01_2026-05-31.csv"
  )
  body = res.content.decode("utf-8")
  assert body.startswith("﻿Datum;Förare;Fordon;")
  lines = body.split("\r\n")
  assert lines[1] == "2026-05-10;;Egen bil;;;;32;Kontoret;Kunden;Kundbesök;;Nej;Utkast;"
  assert lines[2] == "2026-05-12;Anna Andersson;Egen bil;;;;45,5;Kontoret;Kunden;'=SUM(A1);;Nej;Utkast;"


async def test_export_names_the_verifikat_with_the_shared_voucher_format(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await bookable(session, company, user)
  await insert_trip(session, company, user)
  booked = (await client.post("/mileage/book", json=VALID_BOOK)).json()["data"]
  res = await client.get("/mileage/export")
  assert res.headers["content-disposition"] == "attachment; filename=\"korjournal.csv\"; filename*=UTF-8''korjournal.csv"
  assert res.content.decode("utf-8").split("\r\n")[1].endswith(f";Bokförd;A{booked['voucher_number']}")


# ── POST /mileage/salary-push ──────────────────────────────────────────────────────────────────────────────────────

RUN_ID = "11111111-1111-4111-8111-111111111111"
EMPLOYEE_ID = "22222222-2222-4222-8222-222222222222"
VALID_PUSH = {"run_id": RUN_ID, "employee_id": EMPLOYEE_ID, "from": "2026-05-01", "to": "2026-05-31"}


class _Push:
  def __init__(self) -> None:
    self.result = PushToSalaryRunResult(ok=True, trip_count=4, total_amount=500)
    self.calls: list[Any] = []


@pytest.fixture
def push(monkeypatch: pytest.MonkeyPatch) -> _Push:
  """pushMileageToSalaryRun mocked, as the TS mocked it: the service's own answers are test_mileage_service.py's."""
  fake = _Push()

  async def run(_session: Any, company_id: Any, **params: Any) -> PushToSalaryRunResult:
    fake.calls.append((company_id, params))
    return fake.result

  monkeypatch.setattr(mileage_service, "push_mileage_to_salary_run", run)
  return fake


async def test_salary_push_returns_401_when_unauthenticated(app: FastAPI, push: _Push) -> None:
  assert (await anonymous(app, "POST", "/mileage/salary-push", json=VALID_PUSH)).status_code == 401
  assert push.calls == []


@pytest.mark.parametrize(
  "body",
  [{k: v for k, v in VALID_PUSH.items() if k != "run_id"}, {**VALID_PUSH, "from": "2025-12-20", "to": "2026-01-10"}],
  ids=["without a payroll run", "for a period spanning calendar years"],
)
async def test_salary_push_returns_400(client: httpx.AsyncClient, company: UUID, push: _Push, body: dict[str, str]) -> None:
  assert (await client.post("/mileage/salary-push", json=body)).status_code == 400
  assert push.calls == []


@pytest.mark.parametrize(
  ("code", "status", "message"),
  [
    ("RUN_NOT_FOUND", 404, "Lönekörningen hittades inte"),
    ("EMPLOYEE_NOT_IN_RUN", 404, "Den anställda ingår inte i lönekörningen"),
    ("RUN_NOT_EDITABLE", 409, "Lönekörningen kan inte längre ändras"),
    ("NO_TRIPS", 400, "Inga obokförda resor i den valda perioden"),
  ],
)
async def test_salary_push_maps_the_service_refusals(client: httpx.AsyncClient, company: UUID, push: _Push, code: str, status: int, message: str) -> None:
  push.result = PushToSalaryRunResult(ok=False, code=code)
  res = await client.post("/mileage/salary-push", json=VALID_PUSH)
  assert res.status_code == status
  assert res.json() == {"error": message}


async def test_salary_push_adds_the_trips_and_returns_the_summary_unassigned_included_by_default(client: httpx.AsyncClient, company: UUID, push: _Push) -> None:
  res = await client.post("/mileage/salary-push", json=VALID_PUSH)
  assert res.status_code == 200
  assert res.json()["data"] == {"trip_count": 4, "total_amount": 500, "summaries": []}
  assert push.calls == [(company, {"run_id": RUN_ID, "employee_id": EMPLOYEE_ID, "from_": "2026-05-01", "to": "2026-05-31", "include_unassigned": True})]


async def test_salary_push_answers_404_for_an_unknown_run(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.post("/mileage/salary-push", json={"run_id": str(uuid4()), "employee_id": str(uuid4()), "from": "2026-05-01", "to": "2026-05-31"})
  assert res.status_code == 404
  assert res.json() == {"error": "Lönekörningen hittades inte"}
