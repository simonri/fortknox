"""Port of tests/pg/booking-template-hidden.pg.test.ts: booking_template_hidden (migration 20260828100000), the
per-company hiding of system templates.

Accounted wrote the rows through the authenticated role so the RLS policies were under test: bth_insert (the active
company, a writer, an active system template), bth_delete (the active company, a writer) and bth_select (the
caller's companies). Fortknox has no RLS (PLAN 4.1 step 4); the hide and unhide routes
(api.companies.settings_endpoints, /settings/booking-templates/{id}/hide) carry those conditions: the row goes to the
request's active company, `require_write=True` refuses a viewer, and a non-system template is refused. The write
cases go through the routes; the read isolation runs inside api.companies.scoping.company_scope (PLAN 4.2); the
unique key is the database's.
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.companies.scoping import company_scope
from api.models.bookkeeping import BookingTemplateHidden
from api.models.user import User
from api.tests.fixtures.pg import insert_company_member, refused, seed_company, set_active_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INSERT_HIDE = "INSERT INTO booking_template_hidden (template_id, company_id, hidden_by) VALUES (:t, :c, :u)"


async def system_template_id(session: AsyncSession) -> UUID:
  return (await session.execute(text("SELECT id FROM booking_template_library WHERE is_system AND is_active LIMIT 1"))).scalar_one()


async def hidden_rows(session: AsyncSession, company_id: UUID) -> list[Any]:
  return list((await session.execute(text("SELECT template_id FROM booking_template_hidden WHERE company_id = :c"), {"c": company_id})).scalars())


class TestBookingTemplateHidden:
  async def test_lets_a_write_role_member_hide_and_unhide_for_the_active_company(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    template_id = await system_template_id(session)
    assert (await client.post(f"/settings/booking-templates/{template_id}/hide")).status_code == 200
    assert await hidden_rows(session, company) == [template_id]

    assert (await client.delete(f"/settings/booking-templates/{template_id}/hide")).status_code == 200
    assert await hidden_rows(session, company) == []

  async def test_blocks_hiding_for_a_company_that_is_not_the_active_one(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    # Member of both, but acting in their own company: the hide lands on the active company, never the other.
    other = await seed_company(session)
    await insert_company_member(session, other.company_id, user.id, "owner")
    template_id = await system_template_id(session)
    assert (await client.post(f"/settings/booking-templates/{template_id}/hide")).status_code == 200
    assert await hidden_rows(session, other.company_id) == []
    assert await hidden_rows(session, company) == [template_id]

  async def test_blocks_a_viewer_from_hiding(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    owner = await seed_company(session)
    await insert_company_member(session, owner.company_id, user.id, "viewer")
    await set_active_company(session, user.id, owner.company_id)
    template_id = await system_template_id(session)
    assert (await client.post(f"/settings/booking-templates/{template_id}/hide")).status_code == 403
    assert await hidden_rows(session, owner.company_id) == []

  async def test_does_not_leak_another_companys_hide_rows(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    template_id = await system_template_id(session)
    await session.execute(text(INSERT_HIDE + " ON CONFLICT DO NOTHING"), {"t": template_id, "c": a.company_id, "u": a.user_id})
    await set_active_company(session, b.user_id, b.company_id)

    async with company_scope(session, b.user_id, b.company_id):
      rows = (await session.execute(select(BookingTemplateHidden.template_id))).all()
    assert rows == []

  async def test_re_hide_via_on_conflict_do_nothing_succeeds_despite_no_update_policy(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    # The route upserts with DO NOTHING: a second hide is a no-op success, never an error.
    template_id = await system_template_id(session)
    assert (await client.post(f"/settings/booking-templates/{template_id}/hide")).status_code == 200
    assert len(await hidden_rows(session, company)) == 1
    assert (await client.post(f"/settings/booking-templates/{template_id}/hide")).status_code == 200
    assert len(await hidden_rows(session, company)) == 1

  async def test_blocks_hiding_a_non_system_company_template(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    # A company-scoped template has a real delete path and must not be hideable.
    company_template_id = (
      await session.execute(
        text("""
          INSERT INTO booking_template_library (company_id, created_by, name, description, category, entity_type, is_system, lines)
          VALUES (:c, :u, 'Egen mall', '', 'other', 'all', FALSE, '[]'::jsonb)
          RETURNING id
        """),
        {"c": company, "u": user.id},
      )
    ).scalar_one()
    response = await client.post(f"/settings/booking-templates/{company_template_id}/hide")
    assert response.status_code == 400
    assert response.json() == {"error": "Only system templates can be hidden"}
    assert await hidden_rows(session, company) == []

  async def test_enforces_one_hide_row_per_template_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    template_id = await system_template_id(session)
    params = {"t": template_id, "c": s.company_id, "u": s.user_id}
    await session.execute(text(INSERT_HIDE), params)
    async with refused(session, "duplicate key"):
      await session.execute(text(INSERT_HIDE), params)
