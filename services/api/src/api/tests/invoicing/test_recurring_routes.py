"""Ports of src/app/api/invoices/recurring/__tests__/route.test.ts (GET/POST /invoices/recurring, 16 of 17 cases:
the retry without article_id on an unmigrated database has no counterpart, code and schema ship together) and
recurring/[id]/__tests__/route.test.ts (PATCH /invoices/recurring/{id}, 30 cases) over real schedule rows. A queued
row is a row the test inserts; what the TS read off the captured .insert/.update payloads is read back from the
table. The clock is pinned through recurring_endpoints.now_utc, as vi.setSystemTime did."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.invoices import recurring_endpoints
from api.models.user import User
from api.tests.invoicing.conftest import insert_customer
from api.tests.ledger.conftest import anonymous
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ITEM = {"description": "Service", "quantity": 1, "unit": "st", "unit_price": 1000}


def pin_now(monkeypatch: pytest.MonkeyPatch, instant: str) -> None:
  monkeypatch.setattr(recurring_endpoints, "now_utc", lambda: datetime.fromisoformat(instant).replace(tzinfo=UTC))


async def insert_schedule(session: AsyncSession, company: UUID, user: User, customer: UUID, items: list[dict[str, Any]] | None = None, **columns: Any) -> UUID:
  values: dict[str, Any] = {
    "id": uuid4(),
    "company_id": company,
    "user_id": user.id,
    "customer_id": customer,
    "name": "Månadsavgift",
    "day_of_month": 5,
    "next_run_date": date(2026, 8, 5),
    "status": "active",
    **columns,
  }
  await session.execute(text(f"INSERT INTO recurring_invoice_schedules ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)
  for i, item in enumerate(items if items is not None else [{"description": "Gammal rad", "quantity": 1, "unit": "st", "unit_price": 500, "vat_rate": 25}]):
    row = {"schedule_id": values["id"], "sort_order": i, **item}
    await session.execute(
      text(f"INSERT INTO recurring_invoice_schedule_items ({', '.join(row)}) VALUES ({', '.join(f':{k}' for k in row)})"),
      {k: (json.dumps(v) if isinstance(v, dict) else v) for k, v in row.items()},
    )
  return values["id"]


async def insert_article(session: AsyncSession, company: UUID, user: User) -> UUID:
  article = uuid4()
  await session.execute(
    text("INSERT INTO articles (id, company_id, user_id, article_number, name) VALUES (:id, :c, :u, 'A-1', 'Hosting')"),
    {"id": article, "c": company, "u": user.id},
  )
  return article


async def schedule_row(session: AsyncSession, schedule_id: UUID) -> dict[str, Any]:
  return dict((await session.execute(text("SELECT * FROM recurring_invoice_schedules WHERE id = :id"), {"id": schedule_id})).mappings().one())


async def item_rows(session: AsyncSession, schedule_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM recurring_invoice_schedule_items WHERE schedule_id = :id ORDER BY sort_order"), {"id": schedule_id})
  return [dict(r) for r in rows.mappings().all()]


@asynccontextmanager
async def refuse_items(session: AsyncSession, when: str) -> AsyncIterator[None]:
  """An item INSERT the database refuses with a check violation (23514) when `when` holds for NEW."""
  name = f"refuse_{uuid4().hex[:8]}"
  await session.execute(
    text(f"""
      CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN IF {when} THEN RAISE EXCEPTION 'check violation' USING ERRCODE = '23514'; END IF; RETURN NEW; END $$
    """)
  )
  await session.execute(text(f"CREATE TRIGGER {name} BEFORE INSERT ON recurring_invoice_schedule_items FOR EACH ROW EXECUTE FUNCTION {name}()"))
  try:
    yield
  finally:
    await session.execute(text(f"DROP TRIGGER {name} ON recurring_invoice_schedule_items"))
    await session.execute(text(f"DROP FUNCTION {name}()"))


# ── recurring/__tests__/route.test.ts ────────────────────────────────────────────────────────────────────────────


class TestList:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", "/invoices/recurring")).status_code == 401

  async def test_returns_schedule_list(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id, email="kund@test.se")
    schedule = await insert_schedule(session, company, user, customer)
    res = await client.get("/invoices/recurring")
    assert res.status_code == 200
    data = res.json()["data"]
    assert [s["id"] for s in data] == [str(schedule)]
    assert data[0]["customer"] == {"id": str(customer), "name": "Test AB", "email": "kund@test.se"}
    assert data[0]["items"][0]["description"] == "Gammal rad"


class TestCreate:
  async def _body(self, customer: UUID | str, **overrides: Any) -> dict[str, Any]:
    return {
      "customer_id": str(customer),
      "name": "Test",
      "day_of_month": 15,
      "payment_terms_days": 30,
      "currency": "SEK",
      "auto_send": False,
      "items": [ITEM],
      **overrides,
    }

  async def test_returns_400_on_validation_error_missing_items(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/invoices/recurring", json=await self._body(uuid4(), items=[]))
    assert (res.status_code, res.json()["type"]) == (400, "validation_error")

  async def test_returns_404_when_customer_does_not_exist(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/invoices/recurring", json=await self._body("550e8400-e29b-41d4-a716-446655440000"))
    assert (res.status_code, res.json()["type"]) == (404, "not_found")

  async def test_rejects_auto_send_when_the_customer_has_no_email(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id)
    res = await client.post("/invoices/recurring", json=await self._body(customer, auto_send=True))
    assert (res.status_code, res.json()["type"]) == (400, "validation_error")

  async def test_rejects_a_malformed_dimensions_bag_with_400(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/invoices/recurring", json=await self._body(uuid4(), default_dimensions={"projekt": "P001"}))
    assert (res.status_code, res.json()["type"]) == (400, "validation_error")

  async def test_persists_schedule_and_item_dimension_bags(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id)
    res = await client.post(
      "/invoices/recurring",
      json=await self._body(
        customer,
        name="Acme retainer",
        default_dimensions={"1": "KS1", "6": "P001"},
        items=[
          {"description": "Konsultarvode", "quantity": 10, "unit": "tim", "unit_price": 1200, "dimensions": {"6": "P002"}},
          {"description": "Resor", "quantity": 1, "unit": "st", "unit_price": 500},
        ],
      ),
    )
    assert res.status_code == 201
    schedule_id = UUID(res.json()["data"]["id"])
    assert (await schedule_row(session, schedule_id))["default_dimensions"] == {"1": "KS1", "6": "P001"}
    assert [r["dimensions"] for r in await item_rows(session, schedule_id)] == [{"6": "P002"}, {}]

  async def test_stores_the_article_on_the_product_line_and_never_on_a_text_row(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    """accounted#52."""
    article = await insert_article(session, company, user)
    text_row = {"line_type": "text", "description": "Avser drift", "quantity": 0, "unit": "", "unit_price": 0, "article_id": str(article)}
    body = await self._body(await insert_customer(session, company, user.id), items=[{**ITEM, "article_id": str(article)}, text_row])
    res = await client.post("/invoices/recurring", json=body)
    assert res.status_code == 201
    rows = await item_rows(session, UUID(res.json()["data"]["id"]))
    assert [(r["line_type"], r["article_id"]) for r in rows] == [("product", article), ("text", None)]

  async def test_returns_400_for_an_article_that_is_not_this_companys_before_any_write(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    foreign = await insert_article(session, await make_company(session, user, name="Other AB", active=False), user)
    body = await self._body(await insert_customer(session, company, user.id), items=[{**ITEM, "article_id": str(foreign)}])
    res = await client.post("/invoices/recurring", json=body)
    assert (res.status_code, res.json()["type"]) == (400, "validation_error")
    assert await session.scalar(text("SELECT count(*) FROM recurring_invoice_schedules WHERE company_id = :c"), {"c": company}) == 0

  async def test_rejects_a_start_date_that_is_not_on_the_day_of_month_grid(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id)
    res = await client.post("/invoices/recurring", json=await self._body(customer, name="Årsavgift", interval_months=12, start_date="2999-02-14"))
    assert (res.status_code, res.json()["type"]) == (400, "validation_error")
    assert "day_of_month" in res.json()["error"]
    assert await session.scalar(text("SELECT count(*) FROM recurring_invoice_schedules WHERE company_id = :c"), {"c": company}) == 0

  async def test_rejects_a_start_date_in_the_past(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id)
    res = await client.post("/invoices/recurring", json=await self._body(customer, name="Årsavgift", interval_months=12, start_date="2020-02-15"))
    assert res.status_code == 400
    assert "past" in res.json()["error"]
    assert await session.scalar(text("SELECT count(*) FROM recurring_invoice_schedules WHERE company_id = :c"), {"c": company}) == 0

  async def test_uses_an_explicit_start_date_as_the_first_run_so_a_yearly_schedule_keeps_its_month(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id)
    res = await client.post("/invoices/recurring", json=await self._body(customer, name="Årsavgift", interval_months=12, start_date="2999-02-15"))
    assert res.status_code == 201
    row = await schedule_row(session, UUID(res.json()["data"]["id"]))
    assert (row["next_run_date"], row["interval_months"]) == (date(2999, 2, 15), 12)

  async def test_creates_a_schedule_on_the_happy_path(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id)
    res = await client.post(
      "/invoices/recurring",
      json=await self._body(customer, name="Acme retainer", items=[{"description": "Konsultarvode", "quantity": 10, "unit": "tim", "unit_price": 1200}]),
    )
    assert res.status_code == 201
    data = res.json()["data"]
    assert (data["name"], data["status"], data["customer"]["id"]) == ("Acme retainer", "active", str(customer))
    assert data["items"][0]["description"] == "Konsultarvode"


class TestCreateTextRowsAndBillingPeriod:
  async def test_stores_a_text_row_as_description_only_and_persists_period_start(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    customer = await insert_customer(session, company, user.id)
    res = await client.post(
      "/invoices/recurring",
      json={
        "customer_id": str(customer),
        "name": "Årsavgift",
        "day_of_month": 1,
        "interval_months": 12,
        "period_start": "2026-10-01",
        "notes": "Fakturaperioden avser {periodstart} - {periodslut}",
        "items": [
          {"line_type": "text", "description": "Avser {månad} {år}", "quantity": 99, "unit": "st", "unit_price": 500},
          {"description": "Licens", "quantity": 1, "unit": "st", "unit_price": 12000},
        ],
      },
    )
    assert res.status_code == 201
    schedule_id = UUID(res.json()["data"]["id"])
    assert (await schedule_row(session, schedule_id))["period_start"] == date(2026, 10, 1)
    rows = await item_rows(session, schedule_id)
    assert (rows[0]["line_type"], rows[0]["description"], rows[0]["quantity"], rows[0]["unit"], rows[0]["unit_price"], rows[0]["vat_rate"]) == (
      "text",
      "Avser {månad} {år}",
      0,
      "",
      0,
      None,
    )
    assert (rows[1]["line_type"], rows[1]["description"], rows[1]["quantity"]) == ("product", "Licens", 1)

  async def test_rejects_a_schedule_with_only_text_rows(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id)
    res = await client.post(
      "/invoices/recurring",
      json={
        "customer_id": str(customer),
        "name": "Bara text",
        "day_of_month": 1,
        "items": [{"line_type": "text", "description": "Hej", "quantity": 0, "unit": "", "unit_price": 0}],
      },
    )
    assert res.status_code == 400

  async def test_rejects_period_placeholders_without_a_period_start(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id)
    res = await client.post(
      "/invoices/recurring",
      json={
        "customer_id": str(customer),
        "name": "Period utan start",
        "day_of_month": 1,
        "notes": "Period {periodstart} - {periodslut}",
        "items": [{"description": "Licens", "quantity": 1, "unit": "st", "unit_price": 12000}],
      },
    )
    assert res.status_code == 400
    assert "Periodstart" in res.text


# ── recurring/[id]/__tests__/route.test.ts ───────────────────────────────────────────────────────────────────────


@pytest.fixture
def stockholm_2026_07_06(monkeypatch: pytest.MonkeyPatch) -> None:
  # 08:30 UTC = 10:30 Stockholm (CEST): today is 2026-07-06 in Sweden.
  pin_now(monkeypatch, "2026-07-06T08:30:00")


@pytest.mark.usefixtures("stockholm_2026_07_06")
class TestPatchReactivation:
  async def _schedule(self, session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
    customer = await insert_customer(session, company, user.id, email=columns.pop("email", None))
    return await insert_schedule(session, company, user, customer, last_run_warning="Gammal varning", **columns)

  async def _patch(self, client: httpx.AsyncClient, schedule: UUID | str, body: dict[str, Any]) -> httpx.Response:
    return await client.patch(f"/invoices/recurring/{schedule}", json=body)

  async def test_rolls_a_stale_next_run_date_forward_and_clears_the_warning_on_reactivation(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    s = await self._schedule(session, company, user, next_run_date=date(2026, 7, 5), day_of_month=5, status="paused")
    assert (await self._patch(client, s, {"status": "active"})).status_code == 200
    row = await schedule_row(session, s)
    assert (row["status"], row["next_run_date"], row["last_run_warning"]) == ("active", date(2026, 8, 5), None)

  async def test_rolls_strictly_into_the_future_when_reactivated_on_the_schedule_day_itself(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    s = await self._schedule(session, company, user, next_run_date=date(2026, 7, 6), day_of_month=6, status="paused")
    await self._patch(client, s, {"status": "active"})
    assert (await schedule_row(session, s))["next_run_date"] == date(2026, 8, 6)

  async def test_keeps_a_future_next_run_date_untouched_but_still_clears_the_warning(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    s = await self._schedule(session, company, user, next_run_date=date(2026, 7, 20), day_of_month=20, status="paused")
    await self._patch(client, s, {"status": "active"})
    row = await schedule_row(session, s)
    assert (row["next_run_date"], row["last_run_warning"]) == (date(2026, 7, 20), None)

  async def test_recomputes_next_run_date_to_the_new_day_when_day_of_month_is_edited(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    s = await self._schedule(session, company, user, next_run_date=date(2026, 8, 5), day_of_month=5, status="paused")
    await self._patch(client, s, {"day_of_month": 20})
    row = await schedule_row(session, s)
    assert (row["day_of_month"], row["next_run_date"]) == (20, date(2026, 7, 20))
    # Not a reactivation, so the warning is left as-is.
    assert row["last_run_warning"] == "Gammal varning"

  async def test_leaves_next_run_date_alone_when_the_edited_day_is_unchanged(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    s = await self._schedule(session, company, user, next_run_date=date(2026, 7, 20), day_of_month=20)
    await self._patch(client, s, {"day_of_month": 20, "name": "Renamed"})
    row = await schedule_row(session, s)
    assert (row["next_run_date"], row["day_of_month"], row["name"]) == (date(2026, 7, 20), 20, "Renamed")

  async def test_keeps_a_quarterly_schedule_on_its_month_grid_when_day_of_month_is_edited(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    s = await self._schedule(session, company, user, next_run_date=date(2026, 10, 15), day_of_month=15, interval_months=3)
    await self._patch(client, s, {"day_of_month": 20})
    row = await schedule_row(session, s)
    assert (row["day_of_month"], row["next_run_date"]) == (20, date(2026, 10, 20))

  async def test_rolls_a_stale_quarterly_schedule_forward_by_whole_quarters_on_reactivation(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    s = await self._schedule(session, company, user, next_run_date=date(2026, 4, 5), day_of_month=5, interval_months=3, status="paused")
    await self._patch(client, s, {"status": "active"})
    row = await schedule_row(session, s)
    assert (row["status"], row["next_run_date"], row["last_run_warning"]) == ("active", date(2026, 10, 5), None)

  async def test_reactivating_a_quarterly_schedule_on_its_own_day_rolls_strictly_past_today(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    s = await self._schedule(session, company, user, next_run_date=date(2026, 1, 6), day_of_month=6, interval_months=3, status="paused")
    await self._patch(client, s, {"status": "active"})
    assert (await schedule_row(session, s))["next_run_date"] == date(2026, 10, 6)

  async def test_changing_interval_months_alone_leaves_next_run_date_untouched(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    s = await self._schedule(session, company, user, next_run_date=date(2026, 7, 20), day_of_month=20, interval_months=1)
    await self._patch(client, s, {"interval_months": 3})
    row = await schedule_row(session, s)
    assert (row["interval_months"], row["next_run_date"], row["last_run_warning"]) == (3, date(2026, 7, 20), "Gammal varning")

  async def test_writes_an_explicit_future_next_run_date_verbatim(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    s = await self._schedule(session, company, user, next_run_date=date(2027, 1, 15), day_of_month=15, interval_months=12)
    await self._patch(client, s, {"next_run_date": "2027-02-15"})
    row = await schedule_row(session, s)
    assert (row["next_run_date"], row["last_run_warning"]) == (date(2027, 2, 15), "Gammal varning")

  async def test_an_explicit_next_run_date_wins_over_the_day_of_month_recompute(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    s = await self._schedule(session, company, user, next_run_date=date(2027, 1, 15), day_of_month=15, interval_months=12)
    await self._patch(client, s, {"day_of_month": 20, "next_run_date": "2027-02-20"})
    row = await schedule_row(session, s)
    assert (row["day_of_month"], row["next_run_date"]) == (20, date(2027, 2, 20))

  async def test_an_explicit_next_run_date_on_reactivation_replaces_the_roll_forward_and_clears_the_warning(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    s = await self._schedule(session, company, user, next_run_date=date(2026, 1, 5), day_of_month=5, interval_months=12, status="paused")
    await self._patch(client, s, {"status": "active", "next_run_date": "2026-09-05"})
    row = await schedule_row(session, s)
    assert (row["status"], row["next_run_date"], row["last_run_warning"]) == ("active", date(2026, 9, 5), None)

  async def test_rejects_a_next_run_date_that_is_not_after_today_in_stockholm(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    s = await self._schedule(session, company, user, next_run_date=date(2026, 8, 6), day_of_month=6)
    res = await self._patch(client, s, {"next_run_date": "2026-07-06"})
    assert (res.status_code, res.json()["type"]) == (400, "validation_error")
    assert "after today" in res.json()["error"]
    assert (await schedule_row(session, s))["next_run_date"] == date(2026, 8, 6)

  async def test_rejects_a_next_run_date_off_the_day_of_month_grid(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    s = await self._schedule(session, company, user, next_run_date=date(2027, 1, 15), day_of_month=15, interval_months=12)
    res = await self._patch(client, s, {"next_run_date": "2027-02-14"})
    assert res.status_code == 400
    assert "day_of_month" in res.json()["error"]
    assert (await schedule_row(session, s))["next_run_date"] == date(2027, 1, 15)

  async def test_validates_next_run_date_against_the_edited_day_of_month_not_the_stored_one(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    s = await self._schedule(session, company, user, next_run_date=date(2027, 1, 15), day_of_month=15, interval_months=12)
    res = await self._patch(client, s, {"day_of_month": 20, "next_run_date": "2027-02-15"})
    assert res.status_code == 400
    assert (await schedule_row(session, s))["day_of_month"] == 15

  async def test_returns_404_for_next_run_date_on_a_schedule_that_does_not_exist(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await self._patch(client, uuid4(), {"next_run_date": "2027-02-15"})).status_code == 404

  async def test_does_not_touch_next_run_date_or_warning_when_pausing(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    s = await self._schedule(session, company, user, next_run_date=date(2026, 7, 5), day_of_month=5)
    await self._patch(client, s, {"status": "paused"})
    row = await schedule_row(session, s)
    assert (row["status"], row["next_run_date"], row["last_run_warning"]) == ("paused", date(2026, 7, 5), "Gammal varning")

  async def test_returns_404_when_reactivating_a_schedule_that_does_not_exist(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await self._patch(client, uuid4(), {"status": "active"})
    assert (res.status_code, res.json()["type"]) == (404, "not_found")

  async def test_rejects_enabling_auto_send_when_the_customer_has_no_email(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    s = await self._schedule(session, company, user, auto_send=False)
    res = await self._patch(client, s, {"auto_send": True})
    assert (res.status_code, res.json()["type"]) == (400, "validation_error")
    assert (await schedule_row(session, s))["auto_send"] is False

  async def test_allows_enabling_auto_send_when_the_customer_has_an_email(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    s = await self._schedule(session, company, user, auto_send=False, email="kund@test.se")
    assert (await self._patch(client, s, {"auto_send": True})).status_code == 200
    assert (await schedule_row(session, s))["auto_send"] is True


class TestPatchCombinedEditRollback:
  ITEMS = [{"description": "Rad A", "quantity": 1, "unit": "st", "unit_price": 1000}]

  async def _schedule(self, session: AsyncSession, company: UUID, user: User, **kwargs: Any) -> UUID:
    customer = await insert_customer(session, company, user.id)
    return await insert_schedule(session, company, user, customer, day_of_month=25, next_run_date=date(2026, 8, 25), **kwargs)

  async def test_restores_the_prior_header_fields_when_the_items_insert_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    s = await self._schedule(session, company, user)
    async with refuse_items(session, "NEW.description = 'Rad A'"):
      res = await client.patch(f"/invoices/recurring/{s}", json={"name": "Nytt namn", "items": self.ITEMS})
    assert res.status_code == 400
    # Clean rollback keeps the PG-mapped error, not the partial-state one.
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"
    assert (await schedule_row(session, s))["name"] == "Månadsavgift"
    rows = await item_rows(session, s)
    assert [(r["description"], r["schedule_id"]) for r in rows] == [("Gammal rad", s)]

  async def test_returns_the_partial_state_error_when_the_items_restore_also_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    s = await self._schedule(session, company, user)
    async with refuse_items(session, "true"):
      res = await client.patch(f"/invoices/recurring/{s}", json={"name": "Nytt namn", "items": self.ITEMS})
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "INVOICE_RECURRING_UPDATE_PARTIAL"
    assert "halvsparat" in res.json()["error"]["message"]

  async def test_writes_no_header_row_for_an_item_only_edit(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    s = await self._schedule(session, company, user)
    before = await schedule_row(session, s)
    assert (await client.patch(f"/invoices/recurring/{s}", json={"items": self.ITEMS})).status_code == 200
    assert (await schedule_row(session, s))["updated_at"] == before["updated_at"]
    assert [r["description"] for r in await item_rows(session, s)] == ["Rad A"]

  async def test_keeps_the_dimension_bags_the_editor_sends_back(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    s = await self._schedule(
      session, company, user, items=[{"description": "Gammal rad", "quantity": 1, "unit": "st", "unit_price": 500, "dimensions": {"6": "P001"}}]
    )
    res = await client.patch(
      f"/invoices/recurring/{s}",
      json={
        "default_dimensions": {"1": "KS01"},
        "items": [
          {"description": "Rad A", "quantity": 1, "unit": "st", "unit_price": 1000, "dimensions": {"6": "P001"}},
          {"description": "Rad B", "quantity": 2, "unit": "st", "unit_price": 50},
        ],
      },
    )
    assert res.status_code == 200
    assert (await schedule_row(session, s))["default_dimensions"] == {"1": "KS01"}
    assert [r["dimensions"] for r in await item_rows(session, s)] == [{"6": "P001"}, {}]

  async def test_keeps_the_article_link_on_the_replaced_lines(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    s = await self._schedule(session, company, user)
    article = await insert_article(session, company, user)
    res = await client.patch(f"/invoices/recurring/{s}", json={"items": [{**self.ITEMS[0], "article_id": str(article)}]})
    assert res.status_code == 200
    assert [r["article_id"] for r in await item_rows(session, s)] == [article]

  async def test_returns_400_for_another_companys_article_before_writing_anything(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    s = await self._schedule(session, company, user)
    foreign = await insert_article(session, await make_company(session, user, name="Other AB", active=False), user)
    res = await client.patch(f"/invoices/recurring/{s}", json={"name": "Nytt namn", "items": [{**self.ITEMS[0], "article_id": str(foreign)}]})
    assert (res.status_code, res.json()["type"]) == (400, "validation_error")
    assert (await schedule_row(session, s))["name"] == "Månadsavgift"
    assert [r["description"] for r in await item_rows(session, s)] == ["Gammal rad"]

  async def test_404s_before_writing_the_header_when_the_schedule_does_not_exist(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.patch(f"/invoices/recurring/{uuid4()}", json={"name": "Nytt namn", "items": self.ITEMS})
    assert (res.status_code, res.json()["type"]) == (404, "not_found")


class TestPatchBillingPeriodPlaceholders:
  async def _schedule(self, session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
    customer = await insert_customer(session, company, user.id)
    return await insert_schedule(session, company, user, customer, items=[{"description": "Licens", "quantity": 1, "unit": "st", "unit_price": 500}], **columns)

  async def test_rejects_notes_that_use_a_period_placeholder_when_the_stored_schedule_has_no_period_start(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    s = await self._schedule(session, company, user)
    res = await client.patch(f"/invoices/recurring/{s}", json={"notes": "Period {periodstart}"})
    assert res.status_code == 400
    assert res.json()["errors"][0]["field"] == "period_start"
    assert (await schedule_row(session, s))["notes"] is None

  async def test_accepts_the_same_notes_when_period_start_is_supplied_in_the_same_update(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    s = await self._schedule(session, company, user)
    res = await client.patch(f"/invoices/recurring/{s}", json={"notes": "Period {periodstart}", "period_start": "2026-10-01"})
    assert res.status_code == 200
    row = await schedule_row(session, s)
    assert (row["notes"], row["period_start"]) == ("Period {periodstart}", date(2026, 10, 1))

  async def test_rejects_clearing_period_start_while_the_stored_texts_still_use_it(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    s = await self._schedule(session, company, user, notes="Period {periodslut}", period_start=date(2026, 10, 1))
    assert (await client.patch(f"/invoices/recurring/{s}", json={"period_start": None})).status_code == 400


class TestGetAndDelete:
  async def test_get_returns_404_for_an_unknown_schedule(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get(f"/invoices/recurring/{uuid4()}")
    assert (res.status_code, res.json()) == (404, {"error": "Schedule not found", "type": "not_found"})

  async def test_get_returns_the_schedule_with_its_full_customer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id)
    s = await insert_schedule(session, company, user, customer)
    data = (await client.get(f"/invoices/recurring/{s}")).json()["data"]
    assert (data["id"], data["customer"]["id"], data["customer"]["company_id"]) == (str(s), str(customer), str(company))

  async def test_delete_removes_the_schedule_and_its_items(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id)
    s = await insert_schedule(session, company, user, customer)
    res = await client.delete(f"/invoices/recurring/{s}")
    assert (res.status_code, res.json()) == (200, {"success": True})
    assert await session.scalar(text("SELECT count(*) FROM recurring_invoice_schedule_items WHERE schedule_id = :s"), {"s": s}) == 0
