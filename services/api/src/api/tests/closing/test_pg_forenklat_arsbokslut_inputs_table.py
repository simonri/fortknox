"""Port of tests/pg/forenklat-arsbokslut-inputs.pg.test.ts (migration 20261015180300_forenklat_arsbokslut_inputs): who reads and
writes the row, its constraints, and the audit trail of every change.

RLS (members read, writing members write in their own name, viewers and strangers do not) is the company scope for reads, and
the service's own-name check and the kept writer role trigger for writes (PLAN 4.2). There was no DELETE grant or policy, and no
code deletes the row."""

import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from api.closing.forenklat_arsbokslut.inputs_service import save_forenklat_arsbokslut_inputs
from api.companies.scoping import company_scope
from api.models.closing import ForenklatArsbokslutInput
from api.parties.rpc import RpcError
from api.tests.closing.write_paths import files_that
from api.tests.fixtures.pg import Seeded, insert_company_member, insert_user, refused, scalar, seed_company, step
from sqlalchemy import delete, select, text
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CONFIRMED_AT = datetime(2027, 3, 1, 10, tzinfo=UTC)
CHAIR = [{"name": "Ledamot A", "role": "ordförande"}]


async def _insert(session: AsyncSession, seed: Seeded, *, signatories: Any = CHAIR, confirmed_at: datetime | None = CONFIRMED_AT) -> None:
  await step(
    session,
    text("""
      INSERT INTO forenklat_arsbokslut_inputs
        (company_id, fiscal_period_id, eligibility_confirmed_at, eligibility_confirmed_by, notes, signatories, updated_by)
      VALUES (:c, :p, :at, :u, 'Not 1 Eget kapital', CAST(:signatories AS jsonb), :u)
    """),
    {"c": seed.company_id, "p": seed.fiscal_period_id, "u": seed.user_id, "at": confirmed_at, "signatories": json.dumps(signatories)},
  )


async def _notes(session: AsyncSession, user_id: UUID, seed: Seeded) -> list[str | None]:
  """What the user reads."""
  async with company_scope(session, user_id, seed.company_id):
    return list(await session.scalars(select(ForenklatArsbokslutInput.notes).where(ForenklatArsbokslutInput.fiscal_period_id == seed.fiscal_period_id)))


async def _save(session: AsyncSession, seed: Seeded, user_id: UUID, notes: str) -> None:
  await save_forenklat_arsbokslut_inputs(session, seed.company_id, user_id, seed.fiscal_period_id, {"notes": notes})


async def _member(session: AsyncSession, seed: Seeded, role: str) -> UUID:
  user_id = await insert_user(session)
  await insert_company_member(session, seed.company_id, user_id, role)
  return user_id


async def _rows(session: AsyncSession, seed: Seeded) -> int:
  count: int = await scalar(session, "SELECT count(*) FROM forenklat_arsbokslut_inputs WHERE company_id = :c", c=seed.company_id)
  return count


class TestAccess:
  async def test_lets_company_members_read_strangers_see_nothing(self, session: AsyncSession) -> None:
    seed, stranger = await seed_company(session), await insert_user(session)
    await _insert(session, seed)
    assert await _notes(session, seed.user_id, seed) == ["Not 1 Eget kapital"]
    assert await _notes(session, stranger, seed) == []

  async def test_lets_a_member_write_in_their_own_name_upserting_the_one_row_per_period(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    member = await _member(session, seed, "member")
    async with company_scope(session, member, seed.company_id):
      for notes in ("Första", "Andra"):
        await _save(session, seed, member, notes)
    assert await _notes(session, member, seed) == ["Andra"]

  async def test_refuses_a_write_in_someone_elses_name_and_a_viewers_write(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    member, viewer = await _member(session, seed, "member"), await _member(session, seed, "viewer")
    async with company_scope(session, member, seed.company_id):
      with pytest.raises(RpcError, match="row-level security"):
        await _save(session, seed, seed.user_id, "Not 1")
    async with company_scope(session, viewer, seed.company_id):
      async with refused(session, "row-level security") as refusal:
        await _save(session, seed, viewer, "Not 1")
    assert refusal.sqlstate == "42501"
    assert await _rows(session, seed) == 0

  async def test_no_code_deletes_the_row_and_another_companys_delete_touches_nothing(self, session: AsyncSession) -> None:
    seed, other = await seed_company(session), await seed_company(session)
    await _insert(session, seed)
    assert files_that("delete", ForenklatArsbokslutInput) == set()
    async with company_scope(session, other.user_id, other.company_id):
      deleted = await session.execute(delete(ForenklatArsbokslutInput).where(ForenklatArsbokslutInput.fiscal_period_id == seed.fiscal_period_id))
    assert isinstance(deleted, CursorResult)
    assert deleted.rowcount == 0
    assert await _rows(session, seed) == 1


class TestConstraintsAndAudit:
  async def test_rejects_a_second_row_signatories_that_are_no_list_or_too_many_and_a_confirmer_without_a_time(self, session: AsyncSession) -> None:
    seed, other = await seed_company(session), await seed_company(session)
    await _insert(session, seed)
    async with refused(session, "period_key"):
      await _insert(session, seed)
    for signatories in ({"name": "A"}, [{"name": f"Ledamot {i}", "role": None} for i in range(31)]):
      async with refused(session, "signatories_check"):
        await _insert(session, other, signatories=signatories)
    async with refused(session, "confirmation_pair"):
      await _insert(session, other, confirmed_at=None)

  async def test_writes_every_change_to_audit_log_with_the_company(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    await _insert(session, seed)
    row_id = await scalar(session, "SELECT id FROM forenklat_arsbokslut_inputs WHERE company_id = :c", c=seed.company_id)
    withdrawn = text("UPDATE forenklat_arsbokslut_inputs SET eligibility_confirmed_at = NULL, eligibility_confirmed_by = NULL WHERE id = :id")
    await step(session, withdrawn, {"id": row_id})
    logged = await session.execute(
      text("""
        SELECT action, company_id FROM audit_log WHERE table_name = 'forenklat_arsbokslut_inputs' AND record_id = :id
        ORDER BY created_at, xmin::text::bigint
      """),
      {"id": row_id},
    )
    assert [tuple(row) for row in logged] == [("INSERT", seed.company_id), ("UPDATE", seed.company_id)]
