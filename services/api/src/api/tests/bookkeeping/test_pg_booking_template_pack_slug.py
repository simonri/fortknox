"""Port of tests/pg/booking-template-pack-slug.pg.test.ts: booking_template_library.pack_slug (migration
20260803230000), the stable upsert key of the pack sync, and its three guards (btl_pack_slug_unique,
btl_pack_slug_format, btl_pack_slug_system_only). The seeded system templates come from 0002_reference_data."""

from uuid import uuid4

import pytest
from api.tests.fixtures.pg import refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INSERT_SYSTEM = """
  INSERT INTO booking_template_library (name, description, category, entity_type, is_system, lines, pack_slug)
  VALUES (:name, '', 'other', 'all', TRUE, '[]'::jsonb, :slug)
"""


class TestBookingTemplateLibraryPackSlug:
  async def test_backfilled_every_seeded_system_template(self, session: AsyncSession) -> None:
    missing, total = (
      await session.execute(text("SELECT count(*) FILTER (WHERE pack_slug IS NULL), count(*) FROM booking_template_library WHERE is_system"))
    ).one()
    # A system template without a slug would be invisible to the sync and would silently persist as a duplicate of
    # whatever pack replaced it.
    assert missing == 0
    assert total > 0

  async def test_holds_a_unique_slug_per_system_template(self, session: AsyncSession) -> None:
    rows = (
      await session.execute(text("SELECT pack_slug, count(*) FROM booking_template_library WHERE pack_slug IS NOT NULL GROUP BY pack_slug HAVING count(*) > 1"))
    ).all()
    assert rows == []

  async def test_rejects_a_second_row_claiming_an_existing_slug(self, session: AsyncSession) -> None:
    slug = (await session.execute(text("SELECT pack_slug FROM booking_template_library WHERE pack_slug IS NOT NULL LIMIT 1"))).scalar_one()
    async with refused(session, "btl_pack_slug_unique"):
      await session.execute(text(INSERT_SYSTEM), {"name": "Dubblett", "slug": slug})

  async def test_rejects_a_slug_that_the_pack_loader_would_refuse(self, session: AsyncSession) -> None:
    for bad in ["Bad_Slug", "trailing-", "-leading", "double--dash", "ÅÄÖ"]:
      async with refused(session, "btl_pack_slug_format"):
        await session.execute(text(INSERT_SYSTEM), {"name": "Ogiltig", "slug": bad})

  async def test_refuses_a_pack_slug_on_a_company_template_which_would_shadow_the_pack(self, session: AsyncSession) -> None:
    # Scoped to a real company so the pre-existing "company or team or system" CHECK is satisfied and pack_slug is
    # genuinely the constraint under test.
    s = await seed_company(session)
    async with refused(session, "btl_pack_slug_system_only"):
      await session.execute(
        text("""
          INSERT INTO booking_template_library (id, company_id, created_by, name, description, category, entity_type, is_system, lines, pack_slug)
          VALUES (:id, :c, :u, 'Kapad mall', '', 'other', 'all', FALSE, '[]'::jsonb, 'kapad-mall')
        """),
        {"id": uuid4(), "c": s.company_id, "u": s.user_id},
      )

  async def test_still_allows_a_company_template_with_no_slug(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    template_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO booking_template_library (id, company_id, created_by, name, description, category, entity_type, is_system, lines)
        VALUES (:id, :c, :u, 'Egen mall', '', 'other', 'all', FALSE, '[]'::jsonb)
      """),
      {"id": template_id, "c": s.company_id, "u": s.user_id},
    )
    slug = (await session.execute(text("SELECT pack_slug FROM booking_template_library WHERE id = :id"), {"id": template_id})).scalar_one()
    assert slug is None
