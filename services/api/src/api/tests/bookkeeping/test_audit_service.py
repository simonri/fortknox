"""Port of src/lib/core/audit/__tests__/audit-service.test.ts (2 cases): api.bookkeeping.audit_service.get_audit_log.

Accounted asserted the PostgREST builder calls on a mock (select('*', {count: 'exact'}) vs select('*'), the two
order() calls). Here the same scenarios run against real Postgres: the audit rows come from the write_audit_log
triggers (every draft insert writes one), the exact count is the number of matching rows, and with the count skipped
the result carries 0. Inside one test transaction now() is constant, so every row shares created_at and the
`id DESC` tiebreak decides the order.
"""

from uuid import UUID

import pytest
import structlog
from api.bookkeeping.audit_service import AuditLogFilters, AuditLogPageFilters, get_audit_log, list_audit_log_page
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


@pytest.mark.needs_stub("api.public_v1.service.decode_default_cursor")
async def test_list_audit_log_page_pages_newest_first(session: AsyncSession) -> None:
  s, total = await _audited(session, 3)
  ctx = OperationContext(session=session, company_id=s.company_id, user_id=s.user_id, log=structlog.get_logger("test"))
  outcome = await list_audit_log_page(ctx, AuditLogPageFilters(limit=total))
  assert outcome.ok and len(outcome.data["entries"]) == total and outcome.data["next_cursor"] is None
