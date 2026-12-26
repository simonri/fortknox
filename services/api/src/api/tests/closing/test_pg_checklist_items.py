"""Port of tests/pg/bokslut-checklist-items.pg.test.ts (migration 20260824210000_bokslut_checklist_items).

RLS (members read, owner/admin/member write as themselves, viewers read only) is the company scope for reads and
set_checklist_item's own check for writes (PLAN 4.2); there was no DELETE policy, and no code deletes an item. The item_key
and state CHECKs, the done pair CHECK and the primary key are the kept schema's."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.journal_rpc import RpcError
from api.closing.checklist import set_checklist_item
from api.companies.scoping import company_scope
from api.models.closing import BokslutChecklistItem
from api.tests.closing.write_paths import files_that
from api.tests.fixtures.pg import Seeded, insert_company_member, insert_user, refused, scalar, seed_company
from sqlalchemy import delete, select, text
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NOW = datetime(2027, 1, 15, 9, tzinfo=UTC)


async def tick(session: AsyncSession, seed: Seeded, item_key: str = "inventory_valued", state: str = "done", done_at: datetime | None = NOW) -> None:
  await session.execute(
    text("""
      INSERT INTO bokslut_checklist_items (company_id, fiscal_period_id, item_key, state, done_by, done_at, updated_by)
      VALUES (:c, :p, :key, :state, :u, :done_at, :u)
    """),
    {"c": seed.company_id, "p": seed.fiscal_period_id, "u": seed.user_id, "key": item_key, "state": state, "done_at": done_at},
  )


async def visible_items(session: AsyncSession, user_id: UUID, seed: Seeded) -> list[str]:
  async with company_scope(session, user_id, seed.company_id):
    return list(await session.scalars(select(BokslutChecklistItem.item_key).where(BokslutChecklistItem.fiscal_period_id == seed.fiscal_period_id)))


async def put(session: AsyncSession, acting: UUID, signing: UUID, seed: Seeded, item_key: str) -> dict[str, Any]:
  async with company_scope(session, acting, seed.company_id):
    return await set_checklist_item(session, seed.company_id, signing, str(seed.fiscal_period_id), {"item_key": item_key, "state": "done"})


class TestAccess:
  async def test_lets_company_members_read_strangers_see_nothing(self, session: AsyncSession) -> None:
    seed, stranger = await seed_company(session), await insert_user(session)
    await tick(session, seed)
    assert await visible_items(session, seed.user_id, seed) == ["inventory_valued"]
    assert await visible_items(session, stranger, seed) == []

  async def test_lets_viewers_read_but_not_tick(self, session: AsyncSession) -> None:
    seed, viewer = await seed_company(session), await insert_user(session)
    await tick(session, seed)
    await insert_company_member(session, seed.company_id, viewer, "viewer")
    assert await visible_items(session, viewer, seed) == ["inventory_valued"]
    with pytest.raises(RpcError, match="row-level security"):
      await put(session, viewer, viewer, seed, "accruals_posted")

  async def test_lets_members_tick_as_themselves_upsert_their_own_rows_but_not_sign_as_someone_else(self, session: AsyncSession) -> None:
    seed, member = await seed_company(session), await insert_user(session)
    await insert_company_member(session, seed.company_id, member, "member")
    for _ in range(2):
      assert (await put(session, member, member, seed, "accruals_posted"))["state"] == "done"
    assert await visible_items(session, member, seed) == ["accruals_posted"]
    with pytest.raises(RpcError, match="row-level security"):
      await put(session, member, seed.user_id, seed, "tax_provision")

  async def test_no_code_deletes_an_item_and_another_companys_delete_touches_nothing(self, session: AsyncSession) -> None:
    seed, other = await seed_company(session), await seed_company(session)
    await tick(session, seed)
    assert files_that("delete", BokslutChecklistItem) == set()
    async with company_scope(session, other.user_id, other.company_id):
      deleted = await session.execute(delete(BokslutChecklistItem).where(BokslutChecklistItem.fiscal_period_id == seed.fiscal_period_id))
    assert isinstance(deleted, CursorResult)
    assert deleted.rowcount == 0
    assert await scalar(session, "SELECT count(*) FROM bokslut_checklist_items WHERE company_id = :c", c=seed.company_id) == 1


class TestConstraints:
  @pytest.mark.parametrize(
    ("item", "constraint"),
    [
      ({"item_key": "Not Valid"}, "item_key"),
      ({"state": "maybe"}, "state"),
      ({"state": "open"}, "done_pair"),
      ({"done_at": None}, "done_pair"),
    ],
    ids=["malformed key", "unknown state", "open with done_at", "done without done_at"],
  )
  async def test_rejects_a_row_the_checks_forbid(self, session: AsyncSession, item: dict[str, Any], constraint: str) -> None:
    seed = await seed_company(session)
    async with refused(session) as refusal:
      await tick(session, seed, **item)
    assert refusal.sqlstate == "23514"
    assert constraint in (refusal.constraint or "")

  async def test_rejects_a_second_row_of_an_item(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    await tick(session, seed, "no_drafts", "not_applicable")
    async with refused(session, "duplicate key"):
      await tick(session, seed, "no_drafts")
