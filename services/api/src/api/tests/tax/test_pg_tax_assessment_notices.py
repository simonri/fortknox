"""Port of tests/pg/tax-assessment-notices.pg.test.ts (5): a slutskattebesked belongs to its company, and its rows keep their
constraints. The policies bound company membership; here the routes take the company from the signed-in user's membership."""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, refused, scalar, seed_company, set_active_company
from api.tests.tax.conftest import Database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/tax-assessment-notices"
DECISION = {"decision_type": "final", "decision_date": "2026-07-01", "payment_due_date": "2026-10-12"}


async def insert_notice(db: Database, tenant: Seeded, **over: Any) -> str:
  values = {"company_id": tenant.company_id, "user_id": tenant.user_id, "fiscal_period_id": tenant.fiscal_period_id, **DECISION, **over}
  return await db.insert("tax_assessment_notices", **values)


class TestTheNotices:
  async def test_are_read_and_changed_by_members_only(self, client: httpx.AsyncClient, session: AsyncSession, db: Database, user: User, company: UUID) -> None:
    own = await insert_notice(db, Seeded(user.id, company, await insert_fiscal_period(session, user.id, company)))
    foreign = await seed_company(session)
    foreign_notice = await insert_notice(db, foreign)
    # Even with the foreign company stored as the active one: the membership decides.
    for active in (company, foreign.company_id):
      await set_active_company(session, user.id, active)
      assert [row["id"] for row in (await client.get(URL)).json()["data"]] == [own]
      assert (await client.patch(f"{URL}/{foreign_notice}", json={"archived": True})).status_code == 404
    assert await scalar(session, "SELECT archived_at FROM tax_assessment_notices WHERE id = :id", id=foreign_notice) is None

  async def test_are_not_recorded_in_another_company(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    foreign = await seed_company(session)
    await set_active_company(session, user.id, foreign.company_id)
    response = await client.post(URL, json={"company_id": str(foreign.company_id), "fiscal_period_id": str(foreign.fiscal_period_id), **DECISION})
    assert (response.status_code, response.json()["error"]["code"]) == (404, "FISCAL_PERIOD_NOT_FOUND")
    assert await scalar(session, "SELECT count(*) FROM tax_assessment_notices") == 0

  async def test_are_due_on_or_after_the_decision(self, session: AsyncSession, db: Database) -> None:
    owner = await seed_company(session)
    async with refused(session, match="due_after_decision") as refusal:
      await insert_notice(db, owner, payment_due_date="2026-06-30")
    assert refusal.sqlstate == "23514"
    assert await insert_notice(db, owner, payment_due_date="2026-07-01")

  async def test_are_not_deleted_under_a_generated_deadline(self, session: AsyncSession, db: Database) -> None:
    owner = await seed_company(session)
    notice_id = await insert_notice(db, owner)
    await db.insert(
      "deadlines",
      user_id=owner.user_id,
      company_id=owner.company_id,
      title="Kvarskatt",
      due_date="2026-10-12",
      deadline_type="tax",
      source="system",
      tax_deadline_type="kvarskatt",
      tax_period=f"notice:{notice_id}",
      tax_assessment_notice_id=notice_id,
    )
    async with refused(session) as refusal:
      await session.execute(text("DELETE FROM tax_assessment_notices WHERE id = :id"), {"id": notice_id})
    assert (refusal.sqlstate, refusal.constraint) == ("23503", "deadlines_tax_assessment_notice_company_fkey")


async def test_the_initial_setup_path_is_a_closed_list(session: AsyncSession) -> None:
  owner = await seed_company(session)
  await session.execute(
    text("INSERT INTO company_settings (user_id, company_id, onboarding_complete, initial_setup_path) VALUES (:u, :c, true, 'migration')"),
    {"u": owner.user_id, "c": owner.company_id},
  )
  async with refused(session, match="initial_setup_path_check") as refusal:
    await session.execute(text("UPDATE company_settings SET initial_setup_path = 'unknown' WHERE company_id = :c"), {"c": owner.company_id})
  assert refusal.sqlstate == "23514"
