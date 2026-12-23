"""Port of src/lib/core/audit/__tests__/audit-service.test.ts (4 cases): api.bookkeeping.audit_service.get_audit_log.

Accounted asserted the PostgREST builder calls on a mock (select('*', {count: 'exact'}) vs select('*'), the two
order() calls). Here the same scenarios run against real Postgres: the audit rows come from the write_audit_log
triggers (every draft insert writes one), the exact count is the number of matching rows, and with the count skipped
the result carries 0. Inside one test transaction now() is constant, so every row shares created_at and the
`id DESC` tiebreak decides the order.
"""

from uuid import UUID

import pytest
import structlog
from api.bookkeeping.audit_service import AuditLogCursor, AuditLogFilters, AuditLogPageFilters, get_audit_log, list_audit_log_page
from api.bookkeeping.fiscal_year_service import OperationContext
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _audited(session: AsyncSession, n: int) -> tuple[Seeded, int]:
  s = await seed_company(session)
  for i in range(n):
    await insert_draft_journal_entry(session, s, description=f"Audit {i}")
  total = (await session.execute(text("SELECT count(*) FROM audit_log WHERE company_id = :c"), {"c": s.company_id})).scalar_one()
  return s, int(total)


async def test_requests_an_exact_count_for_interactive_pagination(session: AsyncSession) -> None:
  s, total = await _audited(session, 12)
  assert total >= 12
  rows, count = await get_audit_log(session, s.company_id)
  assert count == total
  assert len(rows) == min(total, 50)
  assert all(row["company_id"] == str(s.company_id) for row in rows)


async def test_skips_the_exact_count_for_full_archive_exports(session: AsyncSession) -> None:
  s, total = await _audited(session, 3)
  rows, count = await get_audit_log(session, s.company_id, AuditLogFilters(include_count=False, page_size=500))
  assert count == 0
  assert len(rows) == total
  # Ordered created_at DESC, then id DESC.
  keys = [(row["created_at"], UUID(row["id"])) for row in rows]
  expected = (
    await session.execute(text("SELECT created_at, id FROM audit_log WHERE company_id = :c ORDER BY created_at DESC, id DESC"), {"c": s.company_id})
  ).all()
  assert [k[1] for k in keys] == [row[1] for row in expected]


async def _newest_first(session: AsyncSession, s: Seeded) -> list[str]:
  rows = await session.execute(text("SELECT id::text FROM audit_log WHERE company_id = :c ORDER BY created_at DESC, id DESC"), {"c": s.company_id})
  return list(rows.scalars())


async def test_pages_by_offset_when_no_cursor_is_given(session: AsyncSession) -> None:
  s, _ = await _audited(session, 8)
  expected = await _newest_first(session, s)
  rows, _ = await get_audit_log(session, s.company_id, AuditLogFilters(page=3, page_size=2, include_count=False))
  assert [row["id"] for row in rows] == expected[4:6]


async def test_starts_after_the_cursor_row_from_an_index_bound_instead_of_an_offset(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  s, total = await _audited(session, 6)
  # A second timestamp: the rows written so far are older than the ones below, all sharing now() among themselves.
  await session.execute(text("ALTER TABLE audit_log DISABLE TRIGGER USER"))
  await session.execute(text("UPDATE audit_log SET created_at = created_at - interval '1 day' WHERE company_id = :c"), {"c": s.company_id})
  await session.execute(text("ALTER TABLE audit_log ENABLE TRIGGER USER"))
  for i in range(3):
    await insert_draft_journal_entry(session, s, description=f"Later {i}")
  expected = await _newest_first(session, s)
  assert len(expected) > total + 2

  statements: list[str] = []
  execute = session.execute

  async def spy(statement: object, *args: object, **kwargs: object) -> object:
    statements.append(str(statement))
    return await execute(statement, *args, **kwargs)  # type: ignore[call-overload]

  # Walk the log three rows at a time from each page's last row; `page` is ignored.
  walked: list[str] = []
  after: AuditLogCursor | None = None
  with monkeypatch.context() as patch:
    patch.setattr(session, "execute", spy)
    while True:
      filters = AuditLogFilters(
        page=400 if after else 1, page_size=3, include_count=False, from_date="2000-01-01", to_date="2999-12-31T23:59:59.999Z", after=after
      )
      rows, _ = await get_audit_log(session, s.company_id, filters)
      walked += [row["id"] for row in rows]
      if len(rows) < 3:
        break
      after = AuditLogCursor(created_at=rows[-1]["created_at"], id=rows[-1]["id"])
  assert walked == expected
  # The bound the (company_id, created_at DESC, id DESC) index starts from, next to the caller's own to_date bound.
  assert all("created_at <= CAST(CAST(:cursor_ts" in sql and "created_at <= CAST(CAST(:to_date" in sql for sql in statements[1:])


@pytest.mark.needs_stub("api.public_v1.service.decode_default_cursor")
async def test_list_audit_log_page_pages_newest_first(session: AsyncSession) -> None:
  s, total = await _audited(session, 3)
  ctx = OperationContext(session=session, company_id=s.company_id, user_id=s.user_id, log=structlog.get_logger("test"))
  outcome = await list_audit_log_page(ctx, AuditLogPageFilters(limit=total))
  assert outcome.ok and len(outcome.data["entries"]) == total and outcome.data["next_cursor"] is None
