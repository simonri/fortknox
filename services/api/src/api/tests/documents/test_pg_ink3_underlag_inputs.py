"""Port of tests/pg/ink3-underlag-inputs.pg.test.ts (20261015180400_ink3_underlag_inputs.sql): who reads and writes the
row, the shape CHECKs on the two jsonb maps, the one row per räkenskapsår, the period belonging to the same company, and
the audit trail.

Accounted's RLS is the company scope here (PLAN 4.1 step 4, 4.2), and the kept writer-role trigger refuses a viewer.
"In someone else's name" (updated_by = auth.uid() in the write policies) is checked where updated_by is set: the route
writes the caller, whatever the body says. Not ported, as a missing DELETE grant and policy with no counterpart (no code
deletes the row): "is never deleted by a member".
"""

import json
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.companies.scoping import CrossTenantWriteError, company_scope
from api.models.documents import Ink3UnderlagInput
from api.models.user import User
from api.tests.fixtures.pg import as_user, insert_company_member, insert_fiscal_period, insert_user, refused, scalar, seed_company, step
from api.tests.tenancy.conftest import make_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TREATMENTS = '{"3010":"taxable","3901":"exempt","6110":"shared"}'
OVERRIDES = '{"8671":12000,"8822":true,"8620":"Kulturarv","8787":-5}'

_INSERT = text("""
  INSERT INTO ink3_underlag_inputs (company_id, fiscal_period_id, allmannyttig, account_treatments, field_overrides, updated_by)
  VALUES (:c, :p, true, CAST(:treatments AS jsonb), CAST(:overrides AS jsonb), :u) RETURNING id
""")


async def insert_inputs(
  session: AsyncSession, company_id: UUID, period_id: UUID, user_id: UUID, *, treatments: str = TREATMENTS, overrides: str = OVERRIDES
) -> UUID:
  row = await session.execute(_INSERT, {"c": company_id, "p": period_id, "u": user_id, "treatments": treatments, "overrides": overrides})
  return row.scalar_one()  # type: ignore[no-any-return]


async def visible(session: AsyncSession, period_id: UUID) -> list[tuple[Any, ...]]:
  rows = await session.execute(
    select(Ink3UnderlagInput.allmannyttig, Ink3UnderlagInput.account_treatments, Ink3UnderlagInput.field_overrides).where(
      Ink3UnderlagInput.fiscal_period_id == period_id
    )
  )
  return [tuple(r) for r in rows]


class TestAccess:
  async def test_lets_company_members_read_strangers_see_nothing(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_inputs(session, s.company_id, s.fiscal_period_id, s.user_id)
    stranger = await insert_user(session)

    async with company_scope(session, s.user_id, s.company_id):
      assert await visible(session, s.fiscal_period_id) == [(True, json.loads(TREATMENTS), json.loads(OVERRIDES))]
    async with company_scope(session, stranger, s.company_id):
      assert await visible(session, s.fiscal_period_id) == []
      # The write half of the company predicate (the insert and update policies).
      with pytest.raises(CrossTenantWriteError):
        async with session.begin_nested():
          session.add(Ink3UnderlagInput(company_id=s.company_id, fiscal_period_id=s.fiscal_period_id, updated_by=stranger))

  async def test_lets_a_member_write_in_their_own_name_upserting_the_one_row_per_period(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    member = await insert_user(session)
    await insert_company_member(session, s.company_id, member, "member")

    async with company_scope(session, member, s.company_id):
      for statement in (None, False):
        await session.execute(
          text("""
            INSERT INTO ink3_underlag_inputs (company_id, fiscal_period_id, allmannyttig, updated_by) VALUES (:c, :p, :a, :u)
            ON CONFLICT (company_id, fiscal_period_id)
            DO UPDATE SET allmannyttig = EXCLUDED.allmannyttig, updated_by = EXCLUDED.updated_by
          """),
          {"c": s.company_id, "p": s.fiscal_period_id, "a": statement, "u": member},
        )
      assert await visible(session, s.fiscal_period_id) == [(False, {}, {})]

  async def test_refuses_a_viewers_write(self, session: AsyncSession) -> None:
    """One half of "refuses a write in someone else's name and a viewer's write"; the other half is below."""
    s = await seed_company(session)
    viewer = await insert_user(session)
    await insert_company_member(session, s.company_id, viewer, "viewer")
    async with as_user(session, viewer, s.company_id):
      async with refused(session, "row-level security") as refusal:
        await insert_inputs(session, s.company_id, s.fiscal_period_id, viewer)
    assert refusal.sqlstate == "42501"

  @pytest.mark.needs_stub("route:PUT /api/reports/ink3/inputs")
  async def test_never_writes_in_someone_elses_name(self, session: AsyncSession, client: httpx.AsyncClient, user: User) -> None:
    company = await make_company(session, user, role="member", entity_type="ideell_forening")
    owner = await insert_user(session)
    await insert_company_member(session, company, owner, "owner")
    period = await insert_fiscal_period(session, owner, company)

    path = f"/reports/ink3/inputs?period_id={period}"
    body = {"allmannyttig": True, "account_treatments": {}, "field_overrides": {}}

    # The body names no one (Ink3InputsBodySchema is strict): the row is the caller's.
    named = await client.put(path, json={**body, "updated_by": str(owner)})
    own = await client.put(path, json=body)

    assert (named.status_code, own.status_code) == (400, 200), own.text
    assert await scalar(session, "SELECT updated_by FROM ink3_underlag_inputs WHERE fiscal_period_id = :p", p=period) == user.id


class TestConstraintsAndAudit:
  async def test_keeps_one_row_per_rakenskapsar(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_inputs(session, s.company_id, s.fiscal_period_id, s.user_id)
    async with refused(session, "period_key"):
      await insert_inputs(session, s.company_id, s.fiscal_period_id, s.user_id)

  async def test_refuses_a_fiscal_period_of_another_company(self, session: AsyncSession) -> None:
    own, other = await seed_company(session), await seed_company(session)
    async with refused(session, "fiscal_period_fkey"):
      await insert_inputs(session, own.company_id, other.fiscal_period_id, own.user_id)

  @pytest.mark.parametrize(
    "treatments",
    [
      pytest.param('{"1930":"taxable"}', id="a balance sheet account"),
      pytest.param('{"3010":"partly"}', id="an unknown treatment"),
      pytest.param('{"3010":1}', id="a non-string treatment"),
      pytest.param('["3010"]', id="a list instead of an object"),
    ],
  )
  async def test_refuses_account_treatments_with(self, session: AsyncSession, treatments: str) -> None:
    s = await seed_company(session)
    async with refused(session, "account_treatments_check"):
      await insert_inputs(session, s.company_id, s.fiscal_period_id, s.user_id, treatments=treatments)

  @pytest.mark.parametrize(
    "overrides",
    [
      pytest.param('{"86710":1}', id="a code that is not four digits"),
      pytest.param('{"8671":12000.5}', id="ore"),
      pytest.param('{"8671":1000000000000}', id="an amount above the field range"),
      pytest.param('{"8620":"' + "a" * 37 + '"}', id="text longer than 36 characters"),
      pytest.param('{"8620":""}', id="empty text"),
      pytest.param('{"8671":{"value":1}}', id="a nested object"),
      pytest.param('{"8671":null}', id="null"),
    ],
  )
  async def test_refuses_field_overrides_with(self, session: AsyncSession, overrides: str) -> None:
    s = await seed_company(session)
    async with refused(session, "field_overrides_check"):
      await insert_inputs(session, s.company_id, s.fiscal_period_id, s.user_id, overrides=overrides)

  async def test_accepts_negative_whole_kronor_a_ticked_box_and_short_text(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    row_id = await insert_inputs(session, s.company_id, s.fiscal_period_id, s.user_id)
    saved = await scalar(session, "SELECT field_overrides FROM ink3_underlag_inputs WHERE id = :id", id=row_id)
    assert saved == {"8671": 12000, "8822": True, "8620": "Kulturarv", "8787": -5}

  async def test_stays_editable_after_the_rakenskapsar_is_closed(self, session: AsyncSession) -> None:
    s = await seed_company(session, is_closed=True)
    row_id = await insert_inputs(session, s.company_id, s.fiscal_period_id, s.user_id)
    async with as_user(session, s.user_id, s.company_id):
      changed = await session.execute(
        text("UPDATE ink3_underlag_inputs SET allmannyttig = false, updated_by = :u WHERE id = :id"), {"u": s.user_id, "id": row_id}
      )
    assert changed.rowcount == 1  # type: ignore[attr-defined]

  async def test_writes_every_change_to_audit_log_with_the_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await step(session, _INSERT, {"c": s.company_id, "p": s.fiscal_period_id, "u": s.user_id, "treatments": TREATMENTS, "overrides": OVERRIDES})
    row_id = await scalar(session, "SELECT id FROM ink3_underlag_inputs WHERE fiscal_period_id = :p", p=s.fiscal_period_id)
    await step(session, text("UPDATE ink3_underlag_inputs SET allmannyttig = NULL WHERE id = :id"), {"id": row_id})
    rows = await session.execute(
      text("""
        SELECT action, company_id FROM audit_log WHERE table_name = 'ink3_underlag_inputs' AND record_id = :id
         ORDER BY created_at, xmin::text::bigint
      """),
      {"id": row_id},
    )
    assert [tuple(r) for r in rows] == [("INSERT", s.company_id), ("UPDATE", s.company_id)]
