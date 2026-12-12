"""Ports of the fiscal-period create and edit route tests:

- src/app/api/bookkeeping/fiscal-periods/__tests__/route.test.ts (33; the pin's 8 long-gap cases wait for createFiscalPeriod at
  the pin, bookkeeping.delta.26)
- src/app/api/bookkeeping/fiscal-periods/[id]/__tests__/route.test.ts (30; the pin's 18 re-date cases wait for
  redate_fiscal_period and fiscal-year-service.ts's delta, bookkeeping.delta.26)

Accounted's tests queued Supabase results per call; here the periods, company settings and entity type are rows in the
migrated database, and the fiscal-year service runs for real. The overlap cases put the colliding period in the
database (the mock answered the overlap query regardless of dates), so the 409 comes from the same check.
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.bookkeeping.conftest import anonymous, insert_period, period_row, refuse_writes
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


# ── POST /bookkeeping/fiscal-periods: a gap longer than one räkenskapsår (crm#1982) ─────────────────────────────
# An SIE import of an old year beside the year onboarding created leaves a hole of several years. One year can never
# close it (the 18 month cap, BFL 3 kap.), so "reach the successor" refused every create. At the pin the rule lives in
# createFiscalPeriod (fiscal-year-service.ts), whose delta is bookkeeping.delta.26: these cases wait for it. The TS ran
# them against an in-memory fiscal_periods table; here the rows are real.

GAP_FILL = "src/lib/core/bookkeeping/fiscal-year-service.ts:createFiscalPeriod (bookkeeping.delta.26)"


async def gap_years(session: AsyncSession, company: UUID, user: User, *, linked: bool = False) -> tuple[UUID, UUID]:
  """A year ending 2023-09-30 and one starting 2026-10-01: a hole of 36 months."""
  old = await insert_period(session, company, user.id, "2022-10-01", "2023-09-30", name="old")
  current = await insert_period(session, company, user.id, "2026-10-01", "2027-09-30", name="current", previous_period_id=old if linked else None)
  return old, current


async def period_count(session: AsyncSession, company: UUID) -> int:
  return (await session.execute(text("SELECT count(*) FROM fiscal_periods WHERE company_id = :c"), {"c": company})).scalar_one()


async def created_id(client: httpx.AsyncClient, start: str, end: str) -> UUID:
  status, body = await create(client, f"FY {start}", start, end)
  assert status == 200, body
  return UUID(body["data"]["id"])


class TestCreateFiscalPeriodAcrossALongGap:
  @pytest.mark.needs_stub(GAP_FILL)
  async def test_accepts_the_first_fill_year_without_it_reaching_the_successor_and_leaves_the_successor_alone(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    old, current = await gap_years(session, company, user)
    fill = await created_id(client, "2023-10-01", "2024-09-30")
    row = await period_row(session, fill)
    assert (str(row["period_start"]), str(row["period_end"]), row["previous_period_id"]) == ("2023-10-01", "2024-09-30", old)
    # 24 months of the hole remain: nothing ends the day before the successor starts, so it gets no previous year yet.
    assert (await period_row(session, current))["previous_period_id"] is None

  @pytest.mark.needs_stub(GAP_FILL)
  async def test_fills_the_hole_year_by_year_and_the_year_that_closes_it_becomes_the_successors_previous_year(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    # The successor still carries a link across the hole (older SIE imports linked the nearest year): it is not
    # followed, and it is replaced only by the year that ends the day before the successor starts.
    old, current = await gap_years(session, company, user, linked=True)
    fill1 = await created_id(client, "2023-10-01", "2024-09-30")
    assert (await period_row(session, fill1))["previous_period_id"] == old
    assert (await period_row(session, current))["previous_period_id"] == old
    fill2 = await created_id(client, "2024-10-01", "2025-09-30")
    assert (await period_row(session, fill2))["previous_period_id"] == fill1
    assert (await period_row(session, current))["previous_period_id"] == old
    fill3 = await created_id(client, "2025-10-01", "2026-09-30")
    assert (await period_row(session, fill3))["previous_period_id"] == fill2
    assert (await period_row(session, current))["previous_period_id"] == fill3
    assert (await period_row(session, old))["previous_period_id"] is None

  @pytest.mark.needs_stub(GAP_FILL)
  async def test_once_18_months_or_less_remain_the_year_must_close_the_hole(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await gap_years(session, company, user)
    await created_id(client, "2023-10-01", "2024-09-30")
    await created_id(client, "2024-10-01", "2025-09-30")
    # 12 months remain: a six month year would leave a new hole.
    status, body = await create(client, "FY short", "2025-10-01", "2026-03-31")
    assert status == 400
    assert body["error"]["code"] == "FISCAL_PERIOD_NOT_CONTIGUOUS"
    assert body["error"]["details"]["expected_end"] == "2026-09-30"
    assert await period_count(session, company) == 4

  @pytest.mark.needs_stub(GAP_FILL)
  async def test_a_hole_of_exactly_18_months_keeps_the_rule_one_year_ending_the_day_before_the_successor(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await insert_period(session, company, user.id, "2024-01-01", "2024-12-31", name="old")
    current = await insert_period(session, company, user.id, "2026-07-01", "2027-06-30", name="current")
    status, body = await create(client, "FY 2025", "2025-01-01", "2025-12-31")
    assert status == 400
    assert body["error"]["code"] == "FISCAL_PERIOD_NOT_CONTIGUOUS"
    assert body["error"]["details"]["expected_end"] == "2026-06-30"
    assert body["error"]["message"] == "Räkenskapsåret måste sluta 2026-06-30, dagen innan nästa räkenskapsår börjar."
    fill = await created_id(client, "2025-01-01", "2026-06-30")
    assert (await period_row(session, current))["previous_period_id"] == fill

  @pytest.mark.needs_stub(GAP_FILL)
  async def test_still_refuses_one_year_over_the_whole_hole_naming_where_to_start(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    _, current = await gap_years(session, company, user)
    status, body = await create(client, "FY all", "2023-10-01", "2026-09-30")
    assert status == 400
    assert body["error"]["code"] == "FISCAL_PERIOD_TOO_LONG"
    details = body["error"]["details"]
    assert {k: details.get(k) for k in ("months", "max_months", "expected_start", "gap_end", "following_period_id")} == {
      "months": 36,
      "max_months": 18,
      "expected_start": "2023-10-01",
      "gap_end": "2026-09-30",
      "following_period_id": str(current),
    }
    assert "högst 18 månader" in body["error"]["message"]
    assert "fylls ett räkenskapsår i taget" in body["error"]["message"]
    assert "börjar 2023-10-01" in body["error"]["message"]
    assert await period_count(session, company) == 2

  @pytest.mark.needs_stub(GAP_FILL)
  async def test_still_refuses_a_fill_year_longer_than_18_months_that_stays_inside_the_hole(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await gap_years(session, company, user)
    status, body = await create(client, "FY long", "2023-10-01", "2025-04-30")
    assert status == 400
    assert body["error"]["code"] == "FISCAL_PERIOD_TOO_LONG"
    assert await period_count(session, company) == 2

  @pytest.mark.needs_stub(GAP_FILL)
  async def test_refuses_a_year_in_the_middle_of_the_hole_saying_which_start_continues_the_chain(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    old, current = await gap_years(session, company, user)
    # The year next to the successor, before the ones in front of it exist.
    status, body = await create(client, "FY mid", "2025-10-01", "2026-09-30")
    assert status == 400
    assert body["error"]["code"] == "FISCAL_PERIOD_NOT_CONTIGUOUS"
    details = body["error"]["details"]
    assert {k: details.get(k) for k in ("expected_start", "preceding_period_id", "gap_end", "following_period_id")} == {
      "expected_start": "2023-10-01",
      "preceding_period_id": str(old),
      "gap_end": "2026-09-30",
      "following_period_id": str(current),
    }
    assert "måste börja 2023-10-01" in body["error"]["message"]
    assert "fylls ett räkenskapsår i taget" in body["error"]["message"]
    assert await period_count(session, company) == 2

  @pytest.mark.needs_stub(GAP_FILL)
  async def test_still_refuses_a_fill_year_that_runs_into_the_successor(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    _, current = await gap_years(session, company, user)
    await created_id(client, "2023-10-01", "2024-09-30")
    # 24 months remain, so an 18 month year is a legal fill: 6 months are left.
    await created_id(client, "2024-10-01", "2026-03-31")
    assert (await period_row(session, current))["previous_period_id"] is None
    # Starts where it should and ends three months into the successor.
    status, body = await create(client, "FY over", "2026-04-01", "2026-12-31")
    assert status == 409
    assert body["error"]["code"] == "FISCAL_PERIOD_OVERLAP"
    assert body["error"]["details"]["overlapping_period_id"] == str(current)
    assert await period_count(session, company) == 4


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


# ── the pin's re-date through redate_fiscal_period (crm#1982, crm#1010, crm#1140) ────────────────────────────
# At the pin a re-date goes through the redate_fiscal_period RPC (python_service, still a stub) and the continuity
# links follow the dates; the rules live in fiscal-year-service.ts, whose delta is bookkeeping.delta.26. These cases are
# written against real rows; where the TS mocked the RPC's verdict, `redate_answers` fakes the service's verdict. It
# patches the module attribute, so it intercepts only if the ported service calls
# `fiscal_period_redate.redate_fiscal_period` through the module: adjust it to the port when the markers are lifted.

REDATE = "api.bookkeeping.fiscal_period_redate.redate_fiscal_period"


def redate_answers(monkeypatch: pytest.MonkeyPatch, verdict: dict[str, Any] | None, *, raises: BaseException | None = None) -> list[tuple[Any, ...]]:
  from api.bookkeeping import fiscal_period_redate

  calls: list[tuple[Any, ...]] = []

  async def run(*args: Any, **kwargs: Any) -> dict[str, Any] | None:
    calls.append((args, kwargs))
    if raises is not None:
      raise raises
    return verdict

  monkeypatch.setattr(fiscal_period_redate, "redate_fiscal_period", run)
  return calls


async def previous_of(session: AsyncSession, period_id: UUID) -> Any:
  return (await period_row(session, period_id))["previous_period_id"]


class TestUpdateFiscalPeriodContinuityLinks:
  @pytest.mark.needs_stub(REDATE)
  async def test_a_year_moved_down_next_to_an_older_year_gets_it_as_its_previous_year(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    old = await insert_period(session, company, user.id, "2022-10-01", "2023-09-30")
    later = await insert_period(session, company, user.id, "2026-10-01", "2027-09-30")
    res = await client.patch(f"{URL}/{later}", json={"period_start": "2023-10-01", "period_end": "2024-09-30"})
    assert res.status_code == 200
    assert res.json()["data"]["period_start"] == "2023-10-01"
    assert res.json()["data"]["previous_period_id"] == str(old)
    assert await previous_of(session, later) == old

  @pytest.mark.needs_stub(REDATE)
  async def test_writes_nothing_when_the_links_already_say_what_the_dates_say(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    # The TS asserted no previous_period_id write at all; here the links are unchanged afterwards.
    old = await insert_period(session, company, user.id, "2022-10-01", "2023-09-30")
    year = await insert_period(session, company, user.id, "2023-10-01", "2024-09-30", previous_period_id=old)
    res = await client.patch(f"{URL}/{year}", json={"period_start": "2023-10-01", "period_end": "2025-03-31"})
    assert res.status_code == 200
    assert await previous_of(session, year) == old
    assert await previous_of(session, old) is None

  @pytest.mark.needs_stub(REDATE)
  async def test_the_year_after_a_re_dated_year_follows_it(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    # The earliest year is moved up to end the day before the next one.
    first = await insert_period(session, company, user.id, "2022-01-01", "2022-12-31")
    following = await insert_period(session, company, user.id, "2025-01-01", "2025-12-31")
    res = await client.patch(f"{URL}/{first}", json={"period_start": "2024-01-01", "period_end": "2024-12-31"})
    assert res.status_code == 200
    assert await previous_of(session, following) == first

  @pytest.mark.needs_stub(REDATE)
  async def test_a_year_left_behind_by_a_moved_year_no_longer_points_at_it(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    # An empty middle year moved past the year after it: that year has no year ending the day before it any more, and
    # the two must not point at each other.
    a = await insert_period(session, company, user.id, "2024-01-01", "2024-12-31")
    middle = await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", previous_period_id=a)
    c = await insert_period(session, company, user.id, "2026-01-01", "2026-12-31", previous_period_id=middle)
    res = await client.patch(f"{URL}/{middle}", json={"period_start": "2027-01-01", "period_end": "2027-12-31"})
    assert res.status_code == 200
    assert await previous_of(session, middle) == c
    assert await previous_of(session, c) is None

  @pytest.mark.needs_stub(REDATE)
  async def test_a_failed_link_write_does_not_fail_the_re_date(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    # The dates have moved. The TS failed the previous_period_id write ('connection reset'); here the database refuses
    # it, whichever code writes it.
    await insert_period(session, company, user.id, "2022-10-01", "2023-09-30")
    later = await insert_period(session, company, user.id, "2026-10-01", "2027-09-30")
    await refuse_writes(session, "fiscal_periods", column="previous_period_id")
    res = await client.patch(f"{URL}/{later}", json={"period_start": "2023-10-01", "period_end": "2024-09-30"})
    assert res.status_code == 200
    assert res.json()["data"]["period_start"] == "2023-10-01"
    assert res.json()["data"]["previous_period_id"] is None

  @pytest.mark.needs_stub(REDATE)
  async def test_a_refused_re_date_writes_no_link(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_period(session, company, user.id, "2022-10-01", "2023-09-30")
    later = await insert_period(session, company, user.id, "2026-10-01", "2027-09-30")
    redate_answers(
      monkeypatch,
      {"ok": False, "code": "FISCAL_PERIOD_DATES_BLOCKED", "blockers": [{"code": "period_locked", "message_sv": "Räkenskapsåret är låst."}]},
    )
    res = await client.patch(f"{URL}/{later}", json={"period_start": "2023-10-01", "period_end": "2024-09-30"})
    assert res.status_code == 409
    assert await previous_of(session, later) is None


# crm#1010: a first year recorded from 2025-04-24 while Bolagsverket registered the company on 2025-04-23, with
# verifikat already posted. What the year holds is decided by redate_fiscal_period; the route maps its verdict.


async def first_year(session: AsyncSession, user: User, company: UUID) -> UUID:
  return await insert_period(session, company, user.id, "2025-04-24", "2026-08-31", name="Räkenskapsår 2025/2026")


class TestUpdateFiscalPeriodHoldingVerifikat:
  @pytest.mark.needs_stub(REDATE)
  async def test_moves_the_start_one_day_earlier_through_redate_fiscal_period(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    period = await first_year(session, user, company)
    res = await client.patch(f"{URL}/{period}", json={"period_start": "2025-04-23"})
    assert res.status_code == 200
    assert res.json()["data"]["period_start"] == "2025-04-23"
    # The TS asserted the RPC call: p_company_id, p_period_id, p_period_start '2025-04-23', p_period_end '2026-08-31',
    # p_name null, p_dry_run false, p_user_id the caller.
    assert res.json()["data"]["period_end"] == "2026-08-31"

  @pytest.mark.needs_stub(REDATE)
  async def test_answers_409_fiscal_period_dates_blocked_naming_every_blocker_in_swedish(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period = await first_year(session, user, company)
    redate_answers(
      monkeypatch,
      {
        "ok": False,
        "code": "FISCAL_PERIOD_DATES_BLOCKED",
        "blockers": [
          {"code": "entries_outside", "message_sv": "En bokförd verifikation ligger utanför de nya datumen: A1 (2025-04-24).", "count": 1},
          {
            "code": "company_lock_date",
            "message_sv": "Bokföringen är låst t.o.m. 2025-06-30 och ändringen rör dagar i den låsta delen. Flytta låsdatumet först.",
          },
        ],
      },
    )
    res = await client.patch(f"{URL}/{period}", json={"period_start": "2025-05-01"})
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "FISCAL_PERIOD_DATES_BLOCKED"
    assert error["message"] == (
      "Datumen kan inte ändras. En bokförd verifikation ligger utanför de nya datumen: A1 (2025-04-24). "
      + "Bokföringen är låst t.o.m. 2025-06-30 och ändringen rör dagar i den låsta delen. Flytta låsdatumet först."
    )
    assert [b["code"] for b in error["details"]["blockers"]] == ["entries_outside", "company_lock_date"]

  @pytest.mark.needs_stub(REDATE)
  async def test_answers_403_when_the_rpc_does_not_recognise_the_caller_as_a_writing_member(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period = await first_year(session, user, company)
    redate_answers(monkeypatch, {"ok": False, "code": "FORBIDDEN"})
    res = await client.patch(f"{URL}/{period}", json={"period_start": "2025-04-23"})
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "FORBIDDEN"

  @pytest.mark.needs_stub(REDATE)
  async def test_answers_500_fiscal_period_update_failed_when_the_rpc_itself_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period = await first_year(session, user, company)
    redate_answers(monkeypatch, None, raises=RuntimeError("connection reset"))
    res = await client.patch(f"{URL}/{period}", json={"period_start": "2025-04-23"})
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "FISCAL_PERIOD_UPDATE_FAILED"

  @pytest.mark.needs_stub(REDATE)
  async def test_a_rename_that_sends_the_unchanged_dates_never_runs_the_re_date(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period = await first_year(session, user, company)
    calls = redate_answers(monkeypatch, {"ok": True, "changed": True})
    res = await client.patch(f"{URL}/{period}", json={"name": "Första räkenskapsåret", "period_start": "2025-04-24", "period_end": "2026-08-31"})
    assert res.status_code == 200
    assert calls == []


# crm#1140: a first year recorded from the 1st of the registration month, closed and locked by its bokslut, gets its
# start moved to the registration day. The service lets exactly that shape through to redate_fiscal_period, which
# re-checks it under the row lock and still refuses on whatever depends on the exact start.


async def closed_first_year(session: AsyncSession, user: User, company: UUID, *, is_closed: bool = True) -> UUID:
  return await insert_period(session, company, user.id, "2025-03-01", "2026-02-28", name="Räkenskapsår 2025/2026", is_closed=is_closed, locked=True)


class TestUpdateFiscalPeriodFirstYearStartCorrection:
  @pytest.mark.needs_stub(REDATE)
  async def test_moves_the_start_within_its_month_through_redate_fiscal_period(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    period = await closed_first_year(session, user, company)
    res = await client.patch(f"{URL}/{period}", json={"period_start": "2025-03-17"})
    assert res.status_code == 200
    assert res.json()["data"]["period_start"] == "2025-03-17"
    # The TS asserted the RPC got p_period_start '2025-03-17', p_period_end '2026-02-28', p_name null.

  @pytest.mark.needs_stub(REDATE)
  async def test_a_locked_not_closed_first_year_takes_the_same_path(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period = await closed_first_year(session, user, company, is_closed=False)
    calls = redate_answers(monkeypatch, {"ok": True, "changed": True, "period": {"id": str(period), "period_start": "2025-03-17"}})
    res = await client.patch(f"{URL}/{period}", json={"period_start": "2025-03-17"})
    assert res.status_code == 200
    assert len(calls) == 1

  @pytest.mark.needs_stub(REDATE)
  async def test_passes_on_the_rpc_refusal_when_something_depends_on_the_start(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period = await closed_first_year(session, user, company)
    redate_answers(
      monkeypatch,
      {
        "ok": False,
        "code": "FISCAL_PERIOD_DATES_BLOCKED",
        "blockers": [
          {"code": "annual_report", "message_sv": "Årsredovisningen för räkenskapsåret är färdigställd, signerad eller inskickad med de nuvarande datumen."}
        ],
      },
    )
    res = await client.patch(f"{URL}/{period}", json={"period_start": "2025-03-17"})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "FISCAL_PERIOD_DATES_BLOCKED"
    assert "Årsredovisningen för räkenskapsåret är färdigställd" in res.json()["error"]["message"]

  @pytest.mark.needs_stub(REDATE)
  async def test_refuses_a_start_in_another_month_naming_the_month_that_is_allowed(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period = await closed_first_year(session, user, company)
    calls = redate_answers(monkeypatch, {"ok": True, "changed": True})
    res = await client.patch(f"{URL}/{period}", json={"period_start": "2025-04-01"})
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "FISCAL_PERIOD_UPDATE_CLOSED"
    assert {k: error["details"][k] for k in ("rule", "allowed_from", "allowed_to")} == {
      "rule": "start_correction_same_month",
      "allowed_from": "2025-03-01",
      "allowed_to": "2025-03-31",
    }
    assert error["message"] == (
      "Startdatumet för ett stängt räkenskapsår kan bara rättas inom samma månad (2025-03-01 till 2025-03-31): "
      + "bokslutet är gjort på årets nuvarande antal månader."
    )
    assert calls == []

  @pytest.mark.needs_stub(REDATE)
  async def test_a_locked_year_in_another_month_is_told_to_unlock_first(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    period = await closed_first_year(session, user, company, is_closed=False)
    res = await client.patch(f"{URL}/{period}", json={"period_start": "2025-02-14"})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "FISCAL_PERIOD_UPDATE_LOCKED"
    assert "Lås upp året först" in res.json()["error"]["message"]

  @pytest.mark.needs_stub(REDATE)
  async def test_refuses_an_end_move_a_rename_and_a_later_year_as_before(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period = await closed_first_year(session, user, company)
    calls = redate_answers(monkeypatch, {"ok": True, "changed": True})
    end = await client.patch(f"{URL}/{period}", json={"period_start": "2025-03-17", "period_end": "2026-01-31"})
    assert end.status_code == 409
    assert end.json()["error"]["code"] == "FISCAL_PERIOD_UPDATE_CLOSED"
    rename = await client.patch(f"{URL}/{period}", json={"name": "Första räkenskapsåret", "period_start": "2025-03-17"})
    assert rename.status_code == 409
    assert rename.json()["error"]["code"] == "FISCAL_PERIOD_UPDATE_CLOSED"
    # A year that is not the company's first.
    await insert_period(session, company, user.id, "2024-03-01", "2025-02-28", is_closed=True)
    later = await client.patch(f"{URL}/{period}", json={"period_start": "2025-03-17"})
    assert later.status_code == 409
    assert later.json()["error"]["code"] == "FISCAL_PERIOD_UPDATE_CLOSED"
    assert "details" not in later.json()["error"]
    assert calls == []

  @pytest.mark.needs_stub(REDATE)
  async def test_a_name_only_edit_of_a_closed_year_is_still_refused(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    period = await closed_first_year(session, user, company)
    res = await client.patch(f"{URL}/{period}", json={"name": "Nytt namn"})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "FISCAL_PERIOD_UPDATE_CLOSED"
