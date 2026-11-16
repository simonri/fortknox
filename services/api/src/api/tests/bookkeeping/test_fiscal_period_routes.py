"""Ports of the fiscal-period create and edit route tests:

- src/app/api/bookkeeping/fiscal-periods/__tests__/route.test.ts (25)
- src/app/api/bookkeeping/fiscal-periods/[id]/__tests__/route.test.ts (12)

Accounted's tests queued Supabase results per call; here the periods, company settings and entity type are rows in the
migrated database, and the fiscal-year service runs for real. The overlap cases put the colliding period in the
database (the mock answered the overlap query regardless of dates), so the 409 comes from the same check.
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.bookkeeping.conftest import anonymous, insert_period, period_row
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/bookkeeping/fiscal-periods"


async def create(client: httpx.AsyncClient, name: str, start: str, end: str) -> tuple[int, Any]:
  res = await client.post(URL, json={"name": name, "period_start": start, "period_end": end})
  return res.status_code, res.json()


async def lock_through(session: AsyncSession, company_id: UUID, date: str) -> None:
  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, user_id, bookkeeping_locked_through)
      SELECT :c, created_by, CAST(:d AS text)::date FROM companies WHERE id = :c
      ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = EXCLUDED.bookkeeping_locked_through
    """),
    {"c": company_id, "d": date},
  )


# ── POST /bookkeeping/fiscal-periods ─────────────────────────────────────────────────────────────────────────


class TestCreateFiscalPeriod:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "POST", URL, json={"name": "FY 2025", "period_start": "2025-01-01", "period_end": "2025-12-31"})
    assert res.status_code == 401

  async def test_creates_first_period_successfully(self, client: httpx.AsyncClient, company: UUID) -> None:
    status, body = await create(client, "FY 2025", "2025-01-01", "2025-12-31")
    assert status == 200
    assert body["data"]["name"] == "FY 2025"
    assert body["data"]["company_id"] == str(company)
    # Nothing precedes the first period, so there is nothing to advise about.
    assert "warnings" not in body

  async def test_rejects_overlapping_periods(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await insert_period(session, company, user.id, "2024-01-01", "2024-12-31", is_closed=True)
    # Reaches back over FY 2024: no predecessor to chain onto, so the overlap check answers.
    status, body = await create(client, "FY 2025", "2024-07-01", "2025-06-30")
    assert status == 409
    assert body["error"]["code"] == "FISCAL_PERIOD_OVERLAP"

  async def test_rejects_an_overlapping_period_even_when_the_prior_year_is_still_open(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", name="FY 2025")
    # Starts inside FY 2025.
    status, body = await create(client, "FY 2025 dup", "2025-07-01", "2026-06-30")
    assert status == 409
    assert body["error"]["code"] == "FISCAL_PERIOD_OVERLAP"

  async def test_rejects_forward_period_with_wrong_start_date(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", is_closed=True)
    status, body = await create(client, "FY 2026", "2026-02-01", "2026-12-31")
    assert status == 400
    assert body["error"]["code"] == "FISCAL_PERIOD_NOT_CONTIGUOUS"
    assert body["error"]["details"]["expected_start"] == "2026-01-01"

  async def test_creates_the_new_rakenskapsar_while_the_prior_year_is_still_fully_open(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    # Regression (BFL 5 kap 2 §): the new räkenskapsår must be creatable with the prior one still fully open.
    await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", name="Räkenskapsår 2025")
    status, body = await create(client, "Räkenskapsår 2026", "2026-01-01", "2026-12-31")
    assert status == 200
    assert body["data"]["name"] == "Räkenskapsår 2026"
    assert len(body["warnings"]) == 1
    assert body["warnings"][0]["code"] == "PRIOR_FISCAL_YEAR_STILL_OPEN"
    assert "Räkenskapsår 2025" in body["warnings"][0]["message"]

  async def test_advisory_tells_the_user_booking_may_continue_and_that_ib_follows_the_bokslut(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", name="Räkenskapsår 2025")
    _, body = await create(client, "Räkenskapsår 2026", "2026-01-01", "2026-12-31")
    message = body["warnings"][0]["message"]
    assert "bokföra i det direkt" in message
    assert "Ingående balanser bokförs automatiskt" in message
    assert "måste låsa" not in message

  async def test_names_every_still_open_prior_rakenskapsar_in_the_single_advisory(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await insert_period(session, company, user.id, "2024-01-01", "2024-12-31", name="Räkenskapsår 2024")
    await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", name="Räkenskapsår 2025")
    status, body = await create(client, "Räkenskapsår 2026", "2026-01-01", "2026-12-31")
    assert status == 200
    assert len(body["warnings"]) == 1
    assert "Räkenskapsår 2024" in body["warnings"][0]["message"]
    assert "Räkenskapsår 2025" in body["warnings"][0]["message"]

  async def test_allows_forward_period_creation_when_prior_period_is_locked_but_not_closed(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await insert_period(session, company, user.id, "2024-01-01", "2024-12-31", locked=True)
    status, body = await create(client, "FY 2025", "2025-01-01", "2025-12-31")
    assert status == 200
    assert body["data"]["period_start"] == "2025-01-01"
    assert "warnings" not in body

  async def test_allows_forward_period_creation_when_prior_period_is_covered_by_company_wide_lock_through(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await insert_period(session, company, user.id, "2024-01-01", "2024-12-31", name="Räkenskapsår 2024")
    await lock_through(session, company, "2024-12-31")
    status, body = await create(client, "Räkenskapsår 2025", "2025-01-01", "2025-12-31")
    assert status == 200
    assert body["data"]["name"] == "Räkenskapsår 2025"
    # Effectively locked: nothing to advise about.
    assert "warnings" not in body

  async def test_advises_but_does_not_block_when_company_wide_lock_only_partially_covers_prior_period(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await insert_period(session, company, user.id, "2024-01-01", "2024-12-31", name="FY 2024")
    await lock_through(session, company, "2024-06-30")
    status, body = await create(client, "FY 2025", "2025-01-01", "2025-12-31")
    assert status == 200
    assert len(body["warnings"]) == 1
    assert body["warnings"][0]["code"] == "PRIOR_FISCAL_YEAR_STILL_OPEN"
    assert "FY 2024" in body["warnings"][0]["message"]

  async def test_allows_backward_period_creation(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await insert_period(session, company, user.id, "2026-01-01", "2026-12-31")
    status, _ = await create(client, "FY 2025", "2025-01-01", "2025-12-31")
    assert status == 200

  async def test_rejects_backward_period_with_wrong_end_date(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await insert_period(session, company, user.id, "2026-01-01", "2026-12-31")
    status, body = await create(client, "FY 2025", "2025-01-01", "2025-11-30")
    assert status == 400
    assert body["error"]["code"] == "FISCAL_PERIOD_NOT_CONTIGUOUS"
    assert body["error"]["details"]["expected_end"] == "2025-12-31"

  async def test_backward_chaining_skips_unclosed_period_constraint(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await insert_period(session, company, user.id, "2026-01-01", "2026-12-31", name="FY 2026")
    status, body = await create(client, "FY 2025", "2025-01-01", "2025-12-31")
    assert status == 200
    # The advisory belongs to appends only.
    assert "warnings" not in body

  async def test_allows_a_mid_month_start_when_the_new_period_becomes_the_earliest(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    # Regression (issue #2237): the first räkenskapsår backfilled after an import may start mid-month.
    await insert_period(session, company, user.id, "2024-01-01", "2024-12-31")
    await insert_period(session, company, user.id, "2025-01-01", "2025-12-31")
    status, _ = await create(client, "2022/2023", "2022-07-22", "2023-12-31")
    assert status == 200

  async def test_still_rejects_a_mid_month_start_for_a_period_that_is_not_the_earliest(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await insert_period(session, company, user.id, "2024-01-01", "2024-12-31")
    status, body = await create(client, "FY 2025", "2025-01-15", "2025-12-31")
    assert status == 400
    assert body["error"]["code"] == "FISCAL_PERIOD_START_NOT_FIRST_OF_MONTH"
    assert "första räkenskapsår får börja mitt i en månad" in body["error"]["message"]
    assert "first fiscal year may start mid-month" in body["error"]["message_en"]

  async def test_allows_filling_a_gap_between_two_existing_periods(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await insert_period(session, company, user.id, "2024-01-01", "2024-12-31", is_closed=True)
    await insert_period(session, company, user.id, "2026-01-01", "2026-12-31")
    status, body = await create(client, "FY 2025", "2025-01-01", "2025-12-31")
    assert status == 200
    assert body["data"]["name"] == "FY 2025"

  async def test_rejects_a_gap_fill_period_that_is_not_adjacent_to_the_preceding_period(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await insert_period(session, company, user.id, "2024-01-01", "2024-12-31", is_closed=True)
    await insert_period(session, company, user.id, "2026-01-01", "2026-12-31")
    status, body = await create(client, "FY 2025", "2025-02-01", "2025-12-31")
    assert status == 400
    assert body["error"]["code"] == "FISCAL_PERIOD_NOT_CONTIGUOUS"
    assert body["error"]["details"]["expected_start"] == "2025-01-01"

  async def test_rejects_a_gap_fill_period_that_does_not_end_the_day_before_the_successor(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await insert_period(session, company, user.id, "2024-01-01", "2024-12-31", is_closed=True)
    await insert_period(session, company, user.id, "2026-01-01", "2026-12-31")
    status, body = await create(client, "FY 2025", "2025-01-01", "2025-11-30")
    assert status == 400
    assert body["error"]["code"] == "FISCAL_PERIOD_NOT_CONTIGUOUS"
    assert body["error"]["details"]["expected_end"] == "2025-12-31"

  async def test_allows_a_gap_fill_even_when_both_neighbouring_years_are_open(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await insert_period(session, company, user.id, "2024-01-01", "2024-12-31", name="FY 2024")
    await insert_period(session, company, user.id, "2026-01-01", "2026-12-31", name="FY 2026")
    status, body = await create(client, "FY 2025", "2025-01-01", "2025-12-31")
    assert status == 200
    # Gap fill is a backfill too: no IB advisory.
    assert "warnings" not in body

  async def test_rejects_invalid_period_duration_over_18_months(self, client: httpx.AsyncClient, company: UUID) -> None:
    status, body = await create(client, "Long period", "2025-01-01", "2026-12-31")
    assert status == 400
    assert body["error"]["code"] == "FISCAL_PERIOD_TOO_LONG"

  async def test_rejects_invalid_body(self, client: httpx.AsyncClient, company: UUID) -> None:
    status, _ = await create(client, "", "bad", "2025-12-31")
    assert status == 400

  async def test_sets_previous_period_id_when_chaining_forward(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    prior = await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", is_closed=True)
    status, body = await create(client, "FY 2026", "2026-01-01", "2026-12-31")
    assert status == 200
    created = await period_row(session, body["data"]["id"])
    assert created["previous_period_id"] == prior
    assert created["period_start"].isoformat() == "2026-01-01"

  async def test_does_not_set_previous_period_id_for_the_first_period(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    status, body = await create(client, "FY 2025", "2025-01-01", "2025-12-31")
    assert status == 200
    assert (await period_row(session, body["data"]["id"]))["previous_period_id"] is None

  async def test_gap_fill_chains_to_the_predecessor_and_relinks_the_successor(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    p2024 = await insert_period(session, company, user.id, "2024-01-01", "2024-12-31")
    p2026 = await insert_period(session, company, user.id, "2026-01-01", "2026-12-31", previous_period_id=p2024)
    status, body = await create(client, "FY 2025", "2025-01-01", "2025-12-31")
    assert status == 200
    created_id = UUID(body["data"]["id"])
    assert (await period_row(session, created_id))["previous_period_id"] == p2024
    assert (await period_row(session, p2026))["previous_period_id"] == created_id


# ── GET /bookkeeping/fiscal-periods (no TS test file; the list the settings page reads) ──────────────────────


class TestListFiscalPeriods:
  async def test_lists_the_company_periods_newest_first(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await insert_period(session, company, user.id, "2025-01-01", "2025-12-31")
    await insert_period(session, company, user.id, "2026-01-01", "2026-12-31")
    res = await client.get(URL)
    assert res.status_code == 200
    assert [p["period_start"] for p in res.json()["data"]] == ["2026-01-01", "2025-01-01"]


# ── PATCH /bookkeeping/fiscal-periods/{id} ───────────────────────────────────────────────────────────────────


async def ef_company(session: AsyncSession, user: User) -> UUID:
  return await make_company(session, user, entity_type="enskild_firma")


class TestUpdateFiscalPeriodGuards:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "PATCH", f"{URL}/p1", json={"period_end": "2020-12-31"})).status_code == 401

  async def test_returns_400_when_body_is_malformed(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company = await ef_company(session, user)
    period = await insert_period(session, company, user.id, "2020-01-01", "2020-12-31")
    assert (await client.patch(f"{URL}/{period}", json={"period_start": "not-a-date"})).status_code == 400

  async def test_returns_404_when_period_does_not_exist(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await ef_company(session, user)
    assert (await client.patch(f"{URL}/missing", json={"period_end": "2020-12-31"})).status_code == 404


class TestUpdateFiscalPeriodEnskildFirma:
  async def test_allows_forlangt_rakenskapsar_on_the_first_period(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    # 15 months, 4 okt 2020 → 31 dec 2021.
    company = await ef_company(session, user)
    period = await insert_period(session, company, user.id, "2020-01-01", "2020-12-31")
    res = await client.patch(f"{URL}/{period}", json={"period_start": "2020-10-04", "period_end": "2021-12-31"})
    assert res.status_code == 200

  async def test_rejects_ef_first_period_when_slutdatum_is_not_31_december(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company = await ef_company(session, user)
    period = await insert_period(session, company, user.id, "2020-01-01", "2020-12-31")
    res = await client.patch(f"{URL}/{period}", json={"period_start": "2020-10-04", "period_end": "2021-11-30"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "FISCAL_PERIOD_ENSKILD_FIRMA_CALENDAR_YEAR"
    assert "31 december" in res.json()["error"]["message"]

  async def test_rejects_ef_subsequent_period_when_startdatum_is_not_1_januari(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company = await ef_company(session, user)
    await insert_period(session, company, user.id, "2025-01-01", "2025-12-31")
    period = await insert_period(session, company, user.id, "2026-01-01", "2026-12-31")
    res = await client.patch(f"{URL}/{period}", json={"period_start": "2026-02-01", "period_end": "2026-12-31"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "FISCAL_PERIOD_ENSKILD_FIRMA_CALENDAR_YEAR"
    assert "kalenderår" in res.json()["error"]["message"]

  async def test_accepts_ef_subsequent_period_running_1_jan_to_31_dec(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company = await ef_company(session, user)
    await insert_period(session, company, user.id, "2025-01-01", "2025-12-31")
    period = await insert_period(session, company, user.id, "2026-01-01", "2026-12-31")
    res = await client.patch(f"{URL}/{period}", json={"period_start": "2026-01-01", "period_end": "2026-12-31"})
    assert res.status_code == 200

  async def test_rejects_ef_subsequent_period_when_slutdatum_is_not_31_december(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company = await ef_company(session, user)
    await insert_period(session, company, user.id, "2025-01-01", "2025-12-31")
    period = await insert_period(session, company, user.id, "2026-01-01", "2026-12-31")
    res = await client.patch(f"{URL}/{period}", json={"period_start": "2026-01-01", "period_end": "2027-01-31"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "FISCAL_PERIOD_ENSKILD_FIRMA_CALENDAR_YEAR"
    assert "31 december" in res.json()["error"]["message"]

  async def test_rejects_a_24_month_first_period_via_the_duration_cap(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company = await ef_company(session, user)
    period = await insert_period(session, company, user.id, "2020-01-01", "2020-12-31")
    res = await client.patch(f"{URL}/{period}", json={"period_start": "2020-01-01", "period_end": "2021-12-31"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "FISCAL_PERIOD_TOO_LONG"
    assert res.json()["error"]["details"]["months"] == 24


class TestUpdateFiscalPeriodContiguity:
  async def test_refuses_re_dating_that_opens_a_gap_after_the_preceding_year(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await insert_period(session, company, user.id, "2025-01-01", "2025-12-31")
    latest = await insert_period(session, company, user.id, "2026-01-01", "2026-12-31")
    res = await client.patch(f"{URL}/{latest}", json={"period_start": "2026-02-01", "period_end": "2026-12-31"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "FISCAL_PERIOD_NOT_CONTIGUOUS"
    assert res.json()["error"]["details"]["expected_start"] == "2026-01-01"

  async def test_lets_the_latest_year_move_its_end_date(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await insert_period(session, company, user.id, "2025-01-01", "2025-12-31")
    latest = await insert_period(session, company, user.id, "2026-01-01", "2026-12-31")
    res = await client.patch(f"{URL}/{latest}", json={"period_start": "2026-01-01", "period_end": "2027-06-30"})
    assert res.status_code == 200
    assert res.json()["data"]["period_end"] == "2027-06-30"

  async def test_refuses_moving_an_end_date_away_from_the_following_year(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    first = await insert_period(session, company, user.id, "2025-01-01", "2025-12-31")
    await insert_period(session, company, user.id, "2026-01-01", "2026-12-31")
    res = await client.patch(f"{URL}/{first}", json={"period_start": "2025-01-01", "period_end": "2025-11-30"})
    assert res.status_code == 400
    assert res.json()["error"]["details"]["expected_end"] == "2025-12-31"
