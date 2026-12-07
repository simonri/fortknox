"""Should Hem hint that the user may be signed in to the wrong account? (port of
src/lib/company/other-account-hint.ts; #1231)

True only when every company the caller can see has zero journal entries, and a company with one of the same org
numbers, in an account they are NOT a member of, has at least one. The cross-account probe reduces to one boolean:
nothing about the other account is revealed beyond "your bookkeeping may live elsewhere". Fails soft to False.
"""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.common.port_stub import PortStub

log = create_logger("company.other-account-hint")

# Ids per existence probe (Accounted's PostgREST query-string ceiling; kept so a probe stays an index probe on
# idx_journal_entries_company_id and stops at the first chunk that finds a row).
PROBE_CHUNK_SIZE = 100


async def has_any_journal_entry(session: AsyncSession, company_ids: list[str]) -> bool:
  """Does any of these companies have at least one journal entry? Raises on a query error."""
  for i in range(0, len(company_ids), PROBE_CHUNK_SIZE):
    chunk = company_ids[i : i + PROBE_CHUNK_SIZE]
    found = (await session.execute(text("SELECT 1 FROM journal_entries WHERE company_id = ANY(CAST(:ids AS uuid[])) LIMIT 1"), {"ids": chunk})).first()
    if found is not None:
      return True
  return False


async def should_show_other_account_hint(session: AsyncSession, user_id: UUID | str) -> bool:
  try:
    async with session.begin_nested():
      # The caller's own non-archived companies, read through their own memberships by user_id (one index probe of
      # company_members and one companies_pkey lookup per membership): the same rows as Accounted's RLS scope,
      # user_company_ids() or invoicer_company_ids(), without walking every active company.
      own = (
        await session.execute(
          text("""
            SELECT c.id::text AS id, c.org_number
            FROM companies c JOIN company_members cm ON cm.company_id = c.id AND cm.user_id = :u
            WHERE c.archived_at IS NULL
            ORDER BY cm.company_id
          """),
          {"u": user_id},
        )
      ).all()
      if not own:
        return False

      own_ids = [row.id for row in own]
      if await has_any_journal_entry(session, own_ids):
        return False

      org_numbers = list(dict.fromkeys(row.org_number for row in own if row.org_number))
      if not org_numbers:
        return False

      # Cross-account read: every company with one of these org numbers, whoever's it is (Accounted's service client).
      same_org = (
        await session.execute(
          text("SELECT id::text AS id FROM companies WHERE org_number = ANY(CAST(:orgs AS text[])) AND archived_at IS NULL ORDER BY id"),
          {"orgs": org_numbers},
        )
      ).all()
      own_set = set(own_ids)
      other_ids = [row.id for row in same_org if row.id not in own_set]
      if not other_ids:
        return False
      return await has_any_journal_entry(session, other_ids)
  except PortStub:
    raise
  except Exception:
    return False
