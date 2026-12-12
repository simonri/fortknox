"""Port of tests/pg/account-usage-counts-rpc.pg.test.ts: get_account_usage_counts, now the Python service
api.accounts.usage.get_account_usage_counts (db_objects: ledger, python_service).

It backs the kontoplan cleanup flow ("Rensa oanvända konton"): per-account posting counts, so the prune endpoint can
compute the safe-to-delete set (an absent account was never posted to). Covers the aggregation, the company scope, and
that draft entries count as usage: a draft line still references the account. The TS compared String(usage_count);
the service returns ints, so the same numbers are compared as ints.

The RPC's member/stranger case read through RLS. The service has none: its tenant boundary is the route, which passes
only the caller's active company (a membership RouteContext resolved), so that case runs through
GET /bookkeeping/accounts/usage as the member and as an unrelated user with a company of their own.
"""

from decimal import Decimal
from uuid import UUID

import httpx
import pytest
from api.accounts.usage import get_account_usage_counts
from api.models.user import User
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  insert_company,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_lines,
  insert_posted_journal_entry,
  insert_user,
)
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def tenant(session: AsyncSession, name: str = "Test AB") -> Seeded:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, name=name)
  return Seeded(user_id, company_id, await insert_fiscal_period(session, user_id, company_id))


async def entry(session: AsyncSession, seeded: Seeded, voucher_number: int, status: str, lines: list[tuple[str, int, int]]) -> UUID:
  rows = [Line(account, debit_amount=Decimal(debit), credit_amount=Decimal(credit)) for account, debit, credit in lines]
  if status == "posted":
    return await insert_posted_journal_entry(session, seeded, voucher_number=voucher_number, lines=rows, description="Usage test")
  # A draft straight into the table, bypassing the engine's voucher sequencing: fine for a read that only aggregates
  # line/account references.
  entry_id = await insert_draft_journal_entry(session, seeded, voucher_number=voucher_number, description="Usage test")
  await insert_lines(session, entry_id, rows)
  return entry_id


async def counts(session: AsyncSession, company_id: UUID) -> dict[str, int]:
  return {row["account_number"]: row["usage_count"] for row in await get_account_usage_counts(session, company_id)}


async def test_aggregates_line_counts_per_account_across_entries(session: AsyncSession) -> None:
  seeded = await tenant(session)
  # 1930 appears in both entries, 3001/2611 once, 4010 once.
  await entry(session, seeded, 1, "posted", [("1930", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250)])
  await entry(session, seeded, 2, "posted", [("4010", 500, 0), ("1930", 0, 500)])

  by_account = await counts(session, seeded.company_id)
  assert by_account["1930"] == 2
  assert by_account["3001"] == 1
  assert by_account["2611"] == 1
  assert by_account["4010"] == 1
  # Never-posted accounts are simply absent: that absence IS the "unused" signal the prune endpoint keys on.
  assert "5410" not in by_account


async def test_counts_draft_entries_as_usage(session: AsyncSession) -> None:
  seeded = await tenant(session)
  await entry(session, seeded, 1, "draft", [("6110", 100, 0), ("1930", 0, 100)])

  accounts = set(await counts(session, seeded.company_id))
  assert "6110" in accounts
  assert "1930" in accounts


async def test_scopes_counts_to_the_requested_company(session: AsyncSession) -> None:
  a = await tenant(session, "A")
  b = await tenant(session, "B")
  await entry(session, a, 1, "posted", [("1930", 100, 0), ("3001", 0, 100)])
  await entry(session, b, 1, "posted", [("5410", 100, 0), ("1930", 0, 100)])

  counts_a = await counts(session, a.company_id)
  assert "3001" in counts_a
  assert "5410" not in counts_a
  # Company B's 1930 line must not inflate A's count.
  assert counts_a["1930"] == 1


async def test_adds_posted_lines_from_the_ledger_summaries_and_draft_lines_and_answers_the_same_from_the_lines_alone(
  session: AsyncSession,
) -> None:
  # Posted and reversed verifikat are counted from ledger_account_days, the rest from their lines (reading every line
  # of a large company is too slow for this call). A company whose summaries are not built keeps the line path; both
  # must give the same counts.
  seeded = await tenant(session)
  await entry(session, seeded, 1, "posted", [("1930", 300, 0), ("3001", 0, 300)])
  await entry(session, seeded, 2, "posted", [("6110", 40, 0), ("1930", 0, 40)])
  await entry(session, seeded, 3, "draft", [("6110", 10, 0), ("6570", 5, 0), ("1930", 0, 15)])

  async def read() -> list[tuple[str, int]]:
    return sorted((row["account_number"], row["usage_count"]) for row in await get_account_usage_counts(session, seeded.company_id))

  from_summaries = await read()
  assert from_summaries == [("1930", 3), ("3001", 1), ("6110", 2), ("6570", 1)]

  listed = (await session.execute(text("SELECT 1 FROM ledger_account_days_companies WHERE company_id = :c"), {"c": seeded.company_id})).all()
  assert len(listed) == 1
  await session.execute(text("DELETE FROM ledger_account_days_companies WHERE company_id = :c"), {"c": seeded.company_id})
  assert await read() == from_summaries


async def test_counts_for_a_member_and_shows_a_stranger_nothing(
  client: httpx.AsyncClient, other_client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, other_user: User
) -> None:
  seeded = Seeded(user.id, company, await insert_fiscal_period(session, user.id, company))
  await entry(session, seeded, 1, "posted", [("1930", 100, 0), ("3001", 0, 100)])
  await make_company(session, other_user, name="Stranger AB")

  own = await client.get("/bookkeeping/accounts/usage")
  assert own.status_code == 200
  assert sorted(row["account_number"] for row in own.json()["data"]) == ["1930", "3001"]

  other = await other_client.get("/bookkeeping/accounts/usage")
  assert other.status_code == 200
  assert other.json()["data"] == []


async def test_returns_no_rows_for_a_company_without_entries(session: AsyncSession) -> None:
  seeded = await tenant(session)
  assert await get_account_usage_counts(session, seeded.company_id) == []
