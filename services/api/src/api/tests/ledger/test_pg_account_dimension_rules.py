"""Port of tests/pg/account-dimension-rules.pg.test.ts: account_dimension_rules (20260703200000, and the composite value
key of 20260928200100): the tenant scope on all four operations, the adr_value_presence CHECK (required <=> no value),
UNIQUE (company_id, account_number, dimension_id), value_id ON DELETE CASCADE, the composite (dimension_id, company_id)
FK that pins a rule's dimension to the same company, and the (value_id, dimension_id, company_id) FK that pins a rule's
value to the rule's own dimension and company under the constraint name the rules DTO embeds on.

Translated: the registry is seeded by api.dimensions.ensure.ensure_company_dimensions (the RPC is a Python service).
Accounted's RLS cases run inside tenancy's company_scope (PLAN 4.2): ORM statements are scoped to the member's company,
and an ORM write of another company's row is refused before it reaches the database (CrossTenantWriteError), where the
policy's WITH CHECK refused it.
"""

import re
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import CrossTenantWriteError, company_scope
from api.dimensions.ensure import ensure_company_dimensions
from api.models.ledger import AccountDimensionRule, AccountDimensionRuleType
from api.tests.fixtures.pg import Seeded, refused, scalar, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def seed_with_dimensions(session: AsyncSession) -> Seeded:
  seeded = await seed_company(session)
  await ensure_company_dimensions(session, seeded.company_id)
  return seeded


async def dimension_id(session: AsyncSession, company_id: UUID, sie_dim_no: int) -> UUID:
  return await scalar(session, "SELECT id FROM dimensions WHERE company_id = :c AND sie_dim_no = :n", c=company_id, n=sie_dim_no)


async def insert_value(session: AsyncSession, company_id: UUID, dim_id: UUID, code: str, name: str | None = None) -> UUID:
  value_id = uuid4()
  await session.execute(
    text("INSERT INTO dimension_values (id, company_id, dimension_id, code, name) VALUES (:id, :c, :d, :code, :name)"),
    {"id": value_id, "c": company_id, "d": dim_id, "code": code, "name": name or code},
  )
  return value_id


async def insert_rule(
  session: AsyncSession, company_id: UUID, dim_id: UUID, rule_type: str, *, account_number: str = "4010", value_id: UUID | None = None
) -> UUID:
  rule_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO account_dimension_rules (id, company_id, account_number, dimension_id, rule_type, value_id)
      VALUES (:id, :c, :n, :d, :t, :v)
    """),
    {"id": rule_id, "c": company_id, "n": account_number, "d": dim_id, "t": rule_type, "v": value_id},
  )
  return rule_id


class TestAccountDimensionRulesTenantScope:
  async def test_lets_a_member_insert_and_read_an_own_company_rule(self, session: AsyncSession) -> None:
    seeded = await seed_with_dimensions(session)
    dim_id = await dimension_id(session, seeded.company_id, 6)

    async with company_scope(session, seeded.user_id, seeded.company_id):
      session.add(AccountDimensionRule(company_id=seeded.company_id, account_number="4010", dimension_id=dim_id, rule_type=AccountDimensionRuleType.REQUIRED))
      await session.flush()
      rows = (
        await session.execute(
          select(AccountDimensionRule.account_number, AccountDimensionRule.rule_type, AccountDimensionRule.value_id, AccountDimensionRule.is_active).where(
            AccountDimensionRule.company_id == seeded.company_id
          )
        )
      ).all()

    assert [(r[0], str(r[1]), r[2], r[3]) for r in rows] == [("4010", "required", None, True)]

  async def test_hides_other_companies_rules_and_blocks_cross_company_inserts(self, session: AsyncSession) -> None:
    a = await seed_with_dimensions(session)
    b = await seed_with_dimensions(session)
    a_dim_id = await dimension_id(session, a.company_id, 6)
    await insert_rule(session, a.company_id, a_dim_id, "required")

    async with company_scope(session, b.user_id, b.company_id):
      # The outsider sees none of A's rules (and has none of their own).
      assert (await session.execute(select(AccountDimensionRule.id))).all() == []

      foreign = AccountDimensionRule(company_id=a.company_id, account_number="5010", dimension_id=a_dim_id, rule_type=AccountDimensionRuleType.REQUIRED)
      session.add(foreign)
      with pytest.raises(CrossTenantWriteError):
        await session.flush()
      session.expunge(foreign)


class TestAdrValuePresenceCheck:
  async def test_rejects_a_required_rule_that_carries_a_value(self, session: AsyncSession) -> None:
    seeded = await seed_with_dimensions(session)
    dim_id = await dimension_id(session, seeded.company_id, 6)
    value_id = await insert_value(session, seeded.company_id, dim_id, "P001")

    async with refused(session, "adr_value_presence"):
      await insert_rule(session, seeded.company_id, dim_id, "required", value_id=value_id)

  async def test_rejects_a_default_rule_without_a_value(self, session: AsyncSession) -> None:
    seeded = await seed_with_dimensions(session)
    dim_id = await dimension_id(session, seeded.company_id, 6)

    async with refused(session, "adr_value_presence"):
      await insert_rule(session, seeded.company_id, dim_id, "default", value_id=None)


class TestUniqueCompanyAccountDimension:
  async def test_rejects_a_second_rule_for_the_same_account_and_dimension(self, session: AsyncSession) -> None:
    seeded = await seed_with_dimensions(session)
    dim_id = await dimension_id(session, seeded.company_id, 6)
    value_id = await insert_value(session, seeded.company_id, dim_id, "P001")
    await insert_rule(session, seeded.company_id, dim_id, "default", value_id=value_id)

    # Different rule_type, same (company, account, dimension): still one slot.
    async with refused(session, "duplicate|unique"):
      await insert_rule(session, seeded.company_id, dim_id, "required")


class TestCascadeBehavior:
  async def test_deleting_the_dimension_value_removes_rules_pinned_to_it(self, session: AsyncSession) -> None:
    seeded = await seed_with_dimensions(session)
    dim_id = await dimension_id(session, seeded.company_id, 6)
    value_id = await insert_value(session, seeded.company_id, dim_id, "P001")
    rule_id = await insert_rule(session, seeded.company_id, dim_id, "fixed", value_id=value_id)

    # The value is unreferenced by posted lines, so the retention trigger allows the delete, and the rule must ride the
    # cascade.
    await session.execute(text("DELETE FROM dimension_values WHERE id = :id"), {"id": value_id})

    assert (await session.execute(text("SELECT id FROM account_dimension_rules WHERE id = :id"), {"id": rule_id})).all() == []


class TestCompositeDimensionCompanyFk:
  async def test_rejects_a_rule_whose_dimension_belongs_to_another_company(self, session: AsyncSession) -> None:
    a = await seed_with_dimensions(session)
    b = await seed_with_dimensions(session)
    a_dim_id = await dimension_id(session, a.company_id, 6)

    async with refused(session, "foreign key"):
      await insert_rule(session, b.company_id, a_dim_id, "required")


class TestCompositeValueDimensionCompanyFk:
  async def test_rejects_a_rule_whose_value_belongs_to_another_company(self, session: AsyncSession) -> None:
    a = await seed_with_dimensions(session)
    b = await seed_with_dimensions(session)
    a_dim_id = await dimension_id(session, a.company_id, 6)
    b_dim_id = await dimension_id(session, b.company_id, 6)
    b_value_id = await insert_value(session, b.company_id, b_dim_id, "P001")

    async with refused(session, "account_dimension_rules_value_id_fkey"):
      await insert_rule(session, a.company_id, a_dim_id, "default", value_id=b_value_id)

  async def test_rejects_a_rule_whose_value_belongs_to_another_dimension_on_insert_and_on_repointing(self, session: AsyncSession) -> None:
    seeded = await seed_with_dimensions(session)
    dim1 = await dimension_id(session, seeded.company_id, 1)
    dim6 = await dimension_id(session, seeded.company_id, 6)
    cost_center_value_id = await insert_value(session, seeded.company_id, dim1, "KS01")
    project_value_id = await insert_value(session, seeded.company_id, dim6, "P001")

    # A projekt rule that would stamp a kostnadsställe code.
    async with refused(session, "account_dimension_rules_value_id_fkey"):
      await insert_rule(session, seeded.company_id, dim6, "fixed", value_id=cost_center_value_id)

    rule_id = await insert_rule(session, seeded.company_id, dim6, "fixed", value_id=project_value_id)
    async with refused(session, "account_dimension_rules_value_id_fkey"):
      await session.execute(text("UPDATE account_dimension_rules SET value_id = :v WHERE id = :id"), {"id": rule_id, "v": cost_center_value_id})

  async def test_stays_the_one_rules_to_values_key_under_the_name_the_embeds_hint_on(self, session: AsyncSession) -> None:
    # The rules DTO and fetch_active_dimension_rules embed through account_dimension_rules_value_id_fkey (Accounted's
    # PostgREST hint): a renamed key breaks both, and a second key would make an unhinted embed ambiguous.
    rows = (
      await session.execute(
        text("""
          SELECT conname, pg_get_constraintdef(oid) AS definition
            FROM pg_constraint
           WHERE conrelid = 'public.account_dimension_rules'::regclass
             AND confrelid = 'public.dimension_values'::regclass
        """)
      )
    ).all()
    assert len(rows) == 1
    assert rows[0].conname == "account_dimension_rules_value_id_fkey"
    assert re.fullmatch(
      r"FOREIGN KEY \(value_id, dimension_id, company_id\) REFERENCES (public\.)?dimension_values\(id, dimension_id, company_id\) ON DELETE CASCADE",
      rows[0].definition,
    )
