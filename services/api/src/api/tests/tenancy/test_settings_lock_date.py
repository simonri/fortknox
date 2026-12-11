"""Port of src/app/api/settings/__tests__/route-lock-date.test.ts (14, new at the f55bc8614 pin; tenancy.delta.01):
PUT /settings and the lock date (company_settings.bookkeeping_locked_through).

Moving the lock date back over a momsperiod whose declaration is filed reopens that period for writes. The settings
page asks now: the save is refused with 409 BOOKKEEPING_LOCK_REOPENS_FILED_VAT naming the periods, and comes again
with acknowledge_filed_vat_periods. A move that reopens no filed period, and every forward move, is saved as before.

The refusal is the head behavior of src/app/api/settings/route.ts, a row of tenancy.delta.02: the cases that need it
are behind_pin until that chunk lands, and required to pass once it does. The filing record
(lib/vat/filing-record-store.ts listVatFilings, vat's) is faked as Accounted mocked it, over vat's PortStub
api.vat.service.list_vat_filings, the name and signature the settings route's port reads it under. The saves reach tax's deadline helpers,
so those cases wait for tax (needs_stub).
"""

from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.common.route_context import request_user
from api.models.user import User
from api.tests.port_manifest import behind_pin
from api.tests.tenancy.conftest import make_company
from api.vat import service as vat_service
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# A save that gets past the refusals reaches tax's deadline helpers, PortStubs until tax lands (RULINGS 14).
needs_tax = pytest.mark.needs_stub("api.deadlines.service.has_tax_relevant_fields")

SETTINGS_ROUTE = ("files", "src/app/api/settings/route.ts", "the filed-VAT lock-date refusal is the head PUT /settings (tenancy.delta.02)")


def filed(tax_period: str, period_start: str, period_end: str, filed_on: str) -> dict[str, Any]:
  return {
    "deadline_id": f"dl-{tax_period}",
    "period_type": "quarterly",
    "year": int(tax_period[:4]),
    "period": int(tax_period[-1]),
    "tax_period": tax_period,
    "period_start": period_start,
    "period_end": period_end,
    "filed_on": filed_on,
    "source": "manual",
    "reference": None,
  }


FILED_Q2 = filed("2026-Q2", "2026-04-01", "2026-06-30", "2026-08-12")
FILED_Q3 = filed("2026-Q3", "2026-07-01", "2026-09-30", "2026-11-12")


@dataclass
class Filings:
  records: list[dict[str, Any]] = field(default_factory=list)
  calls: int = 0


@pytest.fixture
def filings(monkeypatch: pytest.MonkeyPatch) -> Filings:
  fake = Filings()

  async def list_vat_filings(_session: AsyncSession, _company_id: UUID | str) -> list[dict[str, Any]]:
    fake.calls += 1
    return fake.records

  monkeypatch.setattr(vat_service, "list_vat_filings", list_vat_filings)
  return fake


async def lock_date(session: AsyncSession, company_id: UUID) -> Any:
  value = (await session.execute(text("SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = :c"), {"c": company_id})).scalar_one()
  return value.isoformat() if value is not None else None


async def save(client: httpx.AsyncClient, session: AsyncSession, user: User, before: str | None, body: dict[str, Any]) -> tuple[int, Any, UUID]:
  """One save of the page, on a company whose stored lock date is `before`."""
  company_id = await make_company(session, user, name="Test AB")
  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, user_id, company_name, entity_type, bookkeeping_locked_through)
      VALUES (:c, :u, 'Test AB', 'aktiebolag', :d)
    """),
    {"c": company_id, "u": user.id, "d": date.fromisoformat(before) if before else None},
  )
  response = await client.put("/settings", json=body)
  return response.status_code, response.json(), company_id


class TestLockDateOverAFiledMomsperiod:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, filings: Filings) -> None:
    override = app.dependency_overrides.pop(request_user)
    try:
      async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
        response = await anon.put("/settings", json={"bookkeeping_locked_through": "2026-03-31"})
    finally:
      app.dependency_overrides[request_user] = override
    assert response.status_code == 401

  @behind_pin(*SETTINGS_ROUTE)
  async def test_refuses_with_409_naming_the_filed_periods_and_writes_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, filings: Filings
  ) -> None:
    filings.records = [FILED_Q3, FILED_Q2]
    status, answer, company = await save(client, session, user, "2026-09-30", {"bookkeeping_locked_through": "2026-03-31"})
    assert status == 409
    assert answer["error"]["code"] == "BOOKKEEPING_LOCK_REOPENS_FILED_VAT"
    # Earliest period first, each with the range it declares and when it was filed.
    assert answer["error"]["details"] == {
      "filed_periods": [
        {"tax_period": "2026-Q2", "period_start": "2026-04-01", "period_end": "2026-06-30", "filed_on": "2026-08-12"},
        {"tax_period": "2026-Q3", "period_start": "2026-07-01", "period_end": "2026-09-30", "filed_on": "2026-11-12"},
      ],
      "acknowledge_with": "acknowledge_filed_vat_periods",
    }
    assert await lock_date(session, company) == "2026-09-30"

  @behind_pin(*SETTINGS_ROUTE)
  async def test_names_only_the_periods_the_move_reopens(self, client: httpx.AsyncClient, session: AsyncSession, user: User, filings: Filings) -> None:
    filings.records = [FILED_Q3, FILED_Q2]
    status, answer, _ = await save(client, session, user, "2026-09-30", {"bookkeeping_locked_through": "2026-06-30"})
    assert status == 409
    assert [p["tax_period"] for p in answer["error"]["details"]["filed_periods"]] == ["2026-Q3"]

  @behind_pin(*SETTINGS_ROUTE)
  async def test_refuses_removing_the_lock_date_over_a_filed_period_the_same_way(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, filings: Filings
  ) -> None:
    filings.records = [FILED_Q2]
    status, answer, company = await save(client, session, user, "2026-09-30", {"bookkeeping_locked_through": None})
    assert status == 409
    assert answer["error"]["code"] == "BOOKKEEPING_LOCK_REOPENS_FILED_VAT"
    assert await lock_date(session, company) == "2026-09-30"

  @behind_pin(*SETTINGS_ROUTE)
  async def test_an_acknowledgment_that_is_false_is_no_acknowledgment(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, filings: Filings
  ) -> None:
    filings.records = [FILED_Q2]
    status, _, company = await save(client, session, user, "2026-09-30", {"bookkeeping_locked_through": "2026-03-31", "acknowledge_filed_vat_periods": False})
    assert status == 409
    assert await lock_date(session, company) == "2026-09-30"

  @needs_tax
  async def test_saves_with_the_acknowledgment_which_never_reaches_the_table(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, filings: Filings
  ) -> None:
    filings.records = [FILED_Q3, FILED_Q2]
    status, answer, company = await save(
      client, session, user, "2026-09-30", {"bookkeeping_locked_through": "2026-03-31", "acknowledge_filed_vat_periods": True}
    )
    assert status == 200
    assert answer["data"]["bookkeeping_locked_through"] == "2026-03-31"
    assert "acknowledge_filed_vat_periods" not in answer["data"]
    assert await lock_date(session, company) == "2026-03-31"

  @behind_pin(*SETTINGS_ROUTE)
  async def test_refuses_the_rest_of_the_form_with_it_nothing_is_half_saved(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, filings: Filings
  ) -> None:
    filings.records = [FILED_Q2]
    status, _, company = await save(client, session, user, "2026-09-30", {"bookkeeping_locked_through": "2026-03-31", "default_voucher_series": "B"})
    assert status == 409
    assert await lock_date(session, company) == "2026-09-30"
    assert await session.scalar(text("SELECT default_voucher_series FROM company_settings WHERE company_id = :c"), {"c": company}) != "B"

  @behind_pin(*SETTINGS_ROUTE)
  async def test_rejects_an_acknowledgment_that_is_not_a_boolean(self, client: httpx.AsyncClient, session: AsyncSession, user: User, filings: Filings) -> None:
    status, _, company = await save(client, session, user, "2026-09-30", {"bookkeeping_locked_through": "2026-03-31", "acknowledge_filed_vat_periods": "yes"})
    assert status == 400
    assert await lock_date(session, company) == "2026-09-30"


class TestLockDateMovesThatReopenNoFiledMomsperiod:
  @needs_tax
  async def test_saves_a_move_back_that_reopens_only_dates_outside_every_filed_period(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, filings: Filings
  ) -> None:
    # Q2 is filed and stays behind the new lock date; July to September is not filed.
    filings.records = [FILED_Q2]
    status, answer, company = await save(client, session, user, "2026-09-30", {"bookkeeping_locked_through": "2026-06-30"})
    assert status == 200
    assert answer["data"]["bookkeeping_locked_through"] == "2026-06-30"
    assert await lock_date(session, company) == "2026-06-30"

  @needs_tax
  async def test_saves_a_move_back_when_nothing_is_filed_at_all(self, client: httpx.AsyncClient, session: AsyncSession, user: User, filings: Filings) -> None:
    status, _, company = await save(client, session, user, "2026-09-30", {"bookkeeping_locked_through": None})
    assert status == 200
    assert await lock_date(session, company) is None

  @needs_tax
  async def test_saves_a_forward_move_without_reading_the_filing_record(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, filings: Filings
  ) -> None:
    filings.records = [FILED_Q3, FILED_Q2]
    status, answer, _ = await save(client, session, user, "2026-09-30", {"bookkeeping_locked_through": "2026-10-31"})
    assert status == 200
    assert answer["data"]["bookkeeping_locked_through"] == "2026-10-31"
    assert filings.calls == 0

  @needs_tax
  async def test_saves_a_first_lock_date(self, client: httpx.AsyncClient, session: AsyncSession, user: User, filings: Filings) -> None:
    # The Moms page offers it on a filed period.
    filings.records = [FILED_Q3]
    status, answer, _ = await save(client, session, user, None, {"bookkeeping_locked_through": "2026-09-30"})
    assert status == 200
    assert answer["data"]["bookkeeping_locked_through"] == "2026-09-30"
    assert filings.calls == 0

  @needs_tax
  async def test_saves_the_form_when_it_resends_the_stored_lock_date(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, filings: Filings
  ) -> None:
    filings.records = [FILED_Q3, FILED_Q2]
    status, _, _ = await save(client, session, user, "2026-09-30", {"bookkeeping_locked_through": "2026-09-30", "default_voucher_series": "B"})
    assert status == 200
    assert filings.calls == 0

  @needs_tax
  async def test_saves_settings_that_leave_the_lock_date_alone(self, client: httpx.AsyncClient, session: AsyncSession, user: User, filings: Filings) -> None:
    filings.records = [FILED_Q3, FILED_Q2]
    status, answer, _ = await save(client, session, user, "2026-09-30", {"default_voucher_series": "B"})
    assert status == 200
    assert (answer["data"]["bookkeeping_locked_through"], answer["data"]["default_voucher_series"]) == ("2026-09-30", "B")
    assert filings.calls == 0
