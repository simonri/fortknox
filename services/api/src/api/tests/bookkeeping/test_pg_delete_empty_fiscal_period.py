"""Port of tests/pg/delete-empty-fiscal-period.pg.test.ts (migration 20261028030547, crm#1450).

The case that must work: an aktiebolag has an empty räkenskapsår seeded a year before it existed
(2025-03-01..2026-02-28), then its real first year with verifikat. Removing the empty year succeeds, clears the next
year's previous_period_id, writes audit_log and leaves every verifikat as it was; afterwards the real first year is the
earliest, so the existing first-year rule (BFL 3 kap. 3 §) lets it start mid-month. Everything else refuses with
FISCAL_PERIOD_DELETE_BLOCKED and a named Swedish blocker, FORBIDDEN or PERIOD_NOT_FOUND.

The functions are api.bookkeeping.fiscal_year_service's; the route around them is test_fiscal_period_delete_route.py's.
Dropped: "anon cannot execute it; authenticated and service_role can" (a Python function has no EXECUTE grants).
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.fiscal_period_redate import redate_fiscal_period
from api.bookkeeping.fiscal_year_service import delete_empty_fiscal_period_preview, delete_empty_fiscal_period_rpc
from api.tests.banking.pg_world import rows, scalar
from api.tests.bookkeeping.conftest import insert_period
from api.tests.fixtures.pg import Seeded, insert_company, insert_company_member, insert_draft_journal_entry, insert_posted_journal_entry, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Book:
  """The crm#1450 shape: an empty year before the company (`ghost`), then the real first year (`first`)."""

  def __init__(self, session: AsyncSession, seeded: Seeded, ghost: UUID) -> None:
    self.session, self.ghost, self.first = session, ghost, seeded.fiscal_period_id
    self.user_id, self.company_id, self.seeded = seeded.user_id, seeded.company_id, seeded

  async def remove(self, period_id: UUID, actor: UUID | None = None) -> dict[str, Any]:
    return await delete_empty_fiscal_period_rpc(self.session, self.company_id, str(period_id), actor or self.user_id)

  async def preview(self, period_id: UUID) -> dict[str, Any]:
    return await delete_empty_fiscal_period_preview(self.session, self.company_id, str(period_id), self.user_id)

  async def redate_to_the_registration_day(self) -> bool:
    return (await redate_fiscal_period(self.session, self.company_id, self.first, date(2026, 3, 4), None, user_id=self.user_id))["ok"]

  async def entries(self) -> list[dict[str, Any]]:
    return await rows(self.session, "SELECT id, entry_date, voucher_number, fiscal_period_id FROM journal_entries WHERE company_id = :c", c=self.company_id)


async def seed_book(session: AsyncSession) -> Book:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, entity_type="aktiebolag")
  await insert_company_member(session, company_id, user_id, "owner")
  ghost = await insert_period(session, company_id, user_id, "2025-03-01", "2026-02-28", name="Räkenskapsår 2025/2026")
  first = await insert_period(session, company_id, user_id, "2026-03-01", "2027-04-30", name="Räkenskapsår 2026/2027", previous_period_id=ghost)
  seeded = Seeded(user_id, company_id, first)
  await insert_posted_journal_entry(session, seeded, voucher_number=1, entry_date=date(2026, 3, 5))
  return Book(session, seeded, ghost)


async def period_exists(session: AsyncSession, period_id: UUID) -> bool:
  return await scalar(session, "SELECT EXISTS (SELECT 1 FROM fiscal_periods WHERE id = :id)", id=period_id)


def codes(result: dict[str, Any]) -> list[str]:
  return [b["code"] for b in result.get("blockers", [])]


class TestDeleteEmptyFiscalPeriod:
  async def test_removes_the_empty_first_year_re_roots_the_chain_and_writes_audit_log(self, session: AsyncSession) -> None:
    book = await seed_book(session)
    before = await book.entries()
    assert len(before) == 1

    assert (await book.remove(book.ghost))["ok"] is True

    assert not await period_exists(session, book.ghost)
    assert await rows(session, "SELECT previous_period_id FROM fiscal_periods WHERE id = :id", id=book.first) == [{"previous_period_id": None}]
    assert await book.entries() == before
    audit = await rows(
      session,
      "SELECT actor_id FROM audit_log WHERE company_id = :c AND table_name = 'fiscal_periods' AND record_id = :id AND action = 'DELETE'",
      c=book.company_id,
      id=book.ghost,
    )
    assert book.user_id in [a["actor_id"] for a in audit]

  async def test_removes_an_empty_first_year_together_with_the_framework_row_seeded_with_it(self, session: AsyncSession) -> None:
    book = await seed_book(session)
    framework = "SELECT count(*) FROM fiscal_period_frameworks WHERE fiscal_period_id = :id"
    assert await scalar(session, framework, id=book.ghost) == 1
    assert (await book.preview(book.ghost))["ok"] is True
    assert (await book.remove(book.ghost))["ok"] is True
    assert not await period_exists(session, book.ghost)
    assert await scalar(session, framework, id=book.ghost) == 0

  async def test_lets_the_real_first_year_start_on_the_registration_day_once_the_empty_year_is_gone(self, session: AsyncSession) -> None:
    book = await seed_book(session)
    # While the empty year precedes it, a mid-month start is refused (BFL 3 kap. 1 §).
    assert await book.redate_to_the_registration_day() is False
    assert (await book.remove(book.ghost))["ok"] is True
    # Now it is the earliest year: the registration day is a legal start (BFL 3 kap. 3 §).
    assert await book.redate_to_the_registration_day() is True

  async def test_the_preview_answers_ok_and_writes_nothing(self, session: AsyncSession) -> None:
    book = await seed_book(session)
    # The SQL function was STABLE: here the preview runs in a read-only subtransaction, which refuses any write.
    async with session.begin_nested():
      await session.execute(text("SET LOCAL transaction_read_only = on"))
      assert (await book.preview(book.ghost))["ok"] is True
    assert await period_exists(session, book.ghost)

  async def test_refuses_a_year_that_is_not_the_first_and_names_that_it_holds_verifikat(self, session: AsyncSession) -> None:
    book = await seed_book(session)
    result = await book.remove(book.first)
    assert (result["ok"], result["code"]) == (False, "FISCAL_PERIOD_DELETE_BLOCKED")
    assert {"not_first_year", "has_entries"} <= set(codes(result))
    assert await period_exists(session, book.first)

  async def test_refuses_the_only_year(self, session: AsyncSession) -> None:
    book = await seed_book(session)
    assert (await book.remove(book.ghost))["ok"] is True
    assert "only_year" in codes(await book.remove(book.first))

  async def test_refuses_a_first_year_that_holds_a_draft(self, session: AsyncSession) -> None:
    book = await seed_book(session)
    await insert_draft_journal_entry(session, book.seeded, fiscal_period_id=book.ghost, entry_date=date(2025, 6, 1))
    assert "has_entries" in codes(await book.remove(book.ghost))
    assert await period_exists(session, book.ghost)

  async def test_refuses_a_locked_first_year_and_one_behind_the_company_lock_date(self, session: AsyncSession) -> None:
    book = await seed_book(session)
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": book.ghost})
    assert "period_locked" in codes(await book.remove(book.ghost))

    other = await seed_book(session)
    await session.execute(
      text("""
        INSERT INTO company_settings (company_id, bookkeeping_locked_through) VALUES (:c, '2025-12-31')
        ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = EXCLUDED.bookkeeping_locked_through
      """),
      {"c": other.company_id},
    )
    assert "company_lock_date" in codes(await other.remove(other.ghost))

  async def test_refuses_a_year_with_a_voucher_number_already_issued(self, session: AsyncSession) -> None:
    book = await seed_book(session)
    await session.execute(
      text("INSERT INTO voucher_sequences (user_id, company_id, fiscal_period_id, voucher_series, last_number) VALUES (:u, :c, :p, 'A', 2)"),
      {"u": book.user_id, "c": book.company_id, "p": book.ghost},
    )
    assert "voucher_numbers_issued" in codes(await book.remove(book.ghost))

  async def test_refuses_a_viewer_and_an_outsider(self, session: AsyncSession) -> None:
    book = await seed_book(session)
    viewer = await insert_user(session)
    await insert_company_member(session, book.company_id, viewer, "viewer")
    assert await book.remove(book.ghost, viewer) == {"ok": False, "code": "FORBIDDEN"}
    assert await book.remove(book.ghost, await insert_user(session)) == {"ok": False, "code": "FORBIDDEN"}
    assert await period_exists(session, book.ghost)

  async def test_answers_period_not_found_for_a_year_of_another_company(self, session: AsyncSession) -> None:
    book = await seed_book(session)
    other = await seed_book(session)
    assert await book.remove(other.ghost) == {"ok": False, "code": "PERIOD_NOT_FOUND"}

  async def test_accepts_delete_fiscal_period_as_a_pending_operation_type(self, session: AsyncSession) -> None:
    constraint = await rows(
      session,
      """
      SELECT pg_get_constraintdef(oid) AS def, convalidated AS validated FROM pg_constraint
       WHERE conrelid = 'public.pending_operations'::regclass AND conname = 'pending_operations_operation_type_check'
      """,
    )
    assert "'delete_fiscal_period'" in constraint[0]["def"]
    assert constraint[0]["validated"] is True
