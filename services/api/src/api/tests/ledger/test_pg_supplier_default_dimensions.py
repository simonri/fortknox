"""Port of tests/pg/supplier-default-dimensions.pg.test.ts: suppliers.default_dimensions (20261031203517), the bag a
new supplier invoice takes when it names none (accounted#144). Every existing and new supplier reads {}; the object
CHECK and the bag contract of jel_dimensions_well_formed refuse a bag no journal line could carry.

Translated: Accounted's RLS case runs inside tenancy's company_scope (PLAN 4.2): ORM statements are scoped to the
member's company, so a member of another company updates no row, as the policy made it.
"""

from uuid import UUID

import pytest
from api.companies.scoping import company_scope
from api.models.parties import Supplier
from api.tests.fixtures.pg import insert_company_member, insert_user, refused, scalar, seed_company
from sqlalchemy import CursorResult, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_supplier(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  return await scalar(session, "INSERT INTO suppliers (user_id, company_id, name) VALUES (:u, :c, 'Elnät AB') RETURNING id", u=user_id, c=company_id)


async def set_bag(session: AsyncSession, supplier_id: UUID, bag: dict[str, str]) -> int:
  result = await session.execute(update(Supplier).where(Supplier.id == supplier_id).values(default_dimensions=bag))
  assert isinstance(result, CursorResult)
  return result.rowcount


class TestSuppliersDefaultDimensions:
  async def test_reads_an_empty_bag_on_a_supplier_inserted_without_it(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    supplier_id = await insert_supplier(session, seeded.company_id, seeded.user_id)

    assert await scalar(session, "SELECT default_dimensions FROM suppliers WHERE id = :id", id=supplier_id) == {}

  @pytest.mark.parametrize(
    ("value", "message"),
    [
      pytest.param("""'["1","FAST01"]'""", "suppliers_default_dimensions_is_object", id="an array"),
      pytest.param("""'"FAST01"'""", "suppliers_default_dimensions_is_object", id="a string"),
      pytest.param("""'{"x":"FAST01"}'""", "suppliers_default_dimensions_well_formed", id="a key that is no SIE dimension number"),
      pytest.param("""'{"01":"FAST01"}'""", "suppliers_default_dimensions_well_formed", id="a zero-padded key"),
      pytest.param("""'{"1":5}'""", "suppliers_default_dimensions_well_formed", id="a number for a code"),
      pytest.param("""'{"1":""}'""", "suppliers_default_dimensions_well_formed", id="an empty code"),
      pytest.param("jsonb_build_object('1', repeat('A', 41))", "suppliers_default_dimensions_well_formed", id="a code over 40 characters"),
      pytest.param("""'{"1":"FAST{01}"}'""", "suppliers_default_dimensions_well_formed", id="a code with a brace"),
      pytest.param("NULL", "default_dimensions", id="NULL"),
    ],
  )
  async def test_refuses(self, session: AsyncSession, value: str, message: str) -> None:
    seeded = await seed_company(session)
    supplier_id = await insert_supplier(session, seeded.company_id, seeded.user_id)

    async with refused(session, message):
      literal = value.replace(":", "\\:")
      await session.execute(text(f"UPDATE suppliers SET default_dimensions = {literal} WHERE id = :id"), {"id": supplier_id})

  async def test_stores_a_well_formed_bag_set_by_a_member_and_another_company_cannot_touch_it(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    supplier_id = await insert_supplier(session, seeded.company_id, seeded.user_id)

    async with company_scope(session, seeded.user_id, seeded.company_id):
      assert await set_bag(session, supplier_id, {"1": "FAST01", "6": "P 2026/7"}) == 1
      stored = (await session.execute(select(Supplier.default_dimensions).where(Supplier.id == supplier_id))).scalar_one()
    assert stored == {"1": "FAST01", "6": "P 2026/7"}

    # A member of another company sees no row and changes none.
    outsider = await insert_user(session)
    other = await seed_company(session)
    await insert_company_member(session, other.company_id, outsider)
    async with company_scope(session, outsider, other.company_id):
      assert await set_bag(session, supplier_id, {"1": "X"}) == 0
    assert await scalar(session, "SELECT default_dimensions FROM suppliers WHERE id = :id", id=supplier_id) == {"1": "FAST01", "6": "P 2026/7"}
