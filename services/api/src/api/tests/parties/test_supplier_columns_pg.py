"""Ports of the pg suites that pin two columns of the supplier card:

- tests/pg/suppliers-default-purchase-category-port-children.pg.test.ts (2 cases and a 6-row table):
  TestDefaultPurchaseCategory
- tests/pg/suppliers-org-number-canonical.pg.test.ts (4 cases, 2 ported): TestCanonicalOrgNumber

The second suite replayed the one-time backfill 20260908094409 over cards written before every door stored
suppliers.org_number as the 10-digit key. Fortknox starts fresh (PLAN 1 Data) and ships no counterpart of that UPDATE;
what it left behind is the doors' rule and the kept suppliers_link_party trigger, so its spellings and its party link
are held against the register's own create and update. Dropped: 'skips a migration-reset source company' and
'is idempotent', properties of the UPDATE statement alone.
"""

from uuid import UUID

import pytest
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.api_schemas.parties import CreateSupplierSchema, UpdateSupplierSchema
from api.common.zod import parse, zod_output
from api.models.user import User
from api.supplier_invoices.purchase_categories import PURCHASE_CATEGORY_CODES
from api.suppliers.commands import create_supplier, update_supplier
from api.tests.fixtures.pg import refused, scalar, seed_company
from api.tests.parties.conftest import insert_supplier, row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CATEGORY_CHECK = "suppliers_default_purchase_category_check"


class TestDefaultPurchaseCategory:
  """A purchase-category code is a child of a posting-port key ('<port key>.<item>', expense.software.saas)."""

  async def insert_with(self, session: AsyncSession, codes: list[str | None]) -> list[str | None]:
    c = await seed_company(session)
    stored = []
    for code in codes:
      stored.append(
        await scalar(
          session,
          """INSERT INTO suppliers (user_id, company_id, name, default_purchase_category)
             VALUES (:u, :c, 'Programvaru AB', :code) RETURNING default_purchase_category""",
          u=c.user_id,
          c=c.company_id,
          code=code,
        )
      )
    return stored

  async def test_stores_every_code_of_the_taxonomy_and_no_instruction_at_all(self, session: AsyncSession) -> None:
    codes = [*PURCHASE_CATEGORY_CODES, None]
    assert len(codes) > 1
    assert await self.insert_with(session, codes) == codes

  @pytest.mark.parametrize(
    "code",
    [
      pytest.param("expense.software", id="a port key on its own"),
      pytest.param("software.saas", id="an old two-segment code"),
      pytest.param("Expense.Software.Saas", id="upper case"),
      pytest.param("expense.software.", id="an empty segment"),
      pytest.param("expense.software.9saas", id="a leading digit in a segment"),
      pytest.param(f"expense.software.{'a' * 48}", id="more than 64 characters"),
    ],
  )
  async def test_refuses(self, session: AsyncSession, code: str) -> None:
    async with refused(session) as refusal:
      await self.insert_with(session, [code])
    assert (refusal.sqlstate, refusal.constraint) == ("23514", CATEGORY_CHECK)

  async def test_leaves_the_constraint_validated(self, session: AsyncSession) -> None:
    rows = await session.execute(
      text("SELECT convalidated FROM pg_constraint WHERE conrelid = 'public.suppliers'::regclass AND conname = :name"), {"name": CATEGORY_CHECK}
    )
    assert rows.scalars().all() == [True]


@pytest.fixture
def ctx(session: AsyncSession, company: UUID, user: User) -> OperationContext:
  return OperationContext(session=session, company_id=company, user_id=user.id, log=structlog.get_logger("test"))


class TestCanonicalOrgNumber:
  @pytest.mark.parametrize(
    ("typed", "stored"),
    [
      ("556012-5790", "5560125790"),
      ("556012 5790", "5560125790"),
      ("165560125790", "5560125790"),
      ("19800101-1231", "8001011231"),
      ("5560125790", "5560125790"),
      ("DK12345678", "DK12345678"),
      # A VAT number in the org field: orgnr + 01, last 10 digits are somebody else. Stays as typed.
      ("556012579001", "556012579001"),
      ("SE556012579001", "SE556012579001"),
      # Foreign 10-digit registration: the letters are the identity.
      ("BE0123456789", "BE0123456789"),
      ("12345", "12345"),
      (None, None),
    ],
  )
  async def test_stores_swedish_shaped_numbers_as_the_10_digit_key_and_the_rest_as_typed(
    self, session: AsyncSession, ctx: OperationContext, typed: str | None, stored: str | None
  ) -> None:
    fields = {"name": f"Leverantör {typed}"} | ({} if typed is None else {"org_number": typed})
    outcome = await create_supplier(ctx, zod_output(parse(CreateSupplierSchema, fields)))
    assert outcome.ok, outcome
    assert await scalar(session, "SELECT org_number FROM suppliers WHERE company_id = :c", c=ctx.company_id) == stored

  async def test_keeps_the_party_link_on_a_rewritten_row(self, session: AsyncSession, ctx: OperationContext) -> None:
    supplier_id = await insert_supplier(session, ctx.company_id, ctx.user_id, org_number="556012-5790")
    before = await row(session, "suppliers", supplier_id)
    assert (before["org_number"], before["party_id"] is not None) == ("556012-5790", True)

    outcome = await update_supplier(ctx, str(supplier_id), zod_output(parse(UpdateSupplierSchema, {"org_number": "556012-5790"})))

    assert outcome.ok, outcome
    after = await row(session, "suppliers", supplier_id)
    assert (after["org_number"], after["party_id"]) == ("5560125790", before["party_id"])
