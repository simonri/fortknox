"""Port of tests/pg/entries-with-account-lines.pg.test.ts: get_entries_with_account_lines (migration 20261023094040).

The verifikat of a period with a line on given accounts, with their lines, in one call. The periodisk sammanställning
reads its EU sales with it and the reverse-charge basis scan its fiktiv moms.

Pinned against a plain query of the definition (every posted/reversed verifikat of the company dated in the period,
with the given status, that has a line on the accounts; its lines on them or all of them; ordered by id, the lines by
account, sort_order and id), for many periods and account sets, for a built company (the days come from
ledger_account_days) and one the build cron has not reached, and scoped to the caller. The RPC is the Python service
api.common.gl_lines.get_entries_with_account_lines; RLS on journal_entries is its membership filter.

Dropped under PLAN 4.1 step 4: 'is not executable by anon' (an EXECUTE grant; no SQL function or roles in Fortknox).
"""

import json
from datetime import date, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.common.gl_lines import get_entries_with_account_lines
from api.tests.fixtures.kontantmetod_carry import CashCompany, next_seq, storno_entry
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_draft_journal_entry, insert_lines, insert_posted_journal_entry, scalar, seed_company
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Text

pytestmark = pytest.mark.asyncio

ACCOUNT_SETS: list[list[str]] = [
  ["3308", "3108", "3107"],
  ["2614", "2624", "2634"],
  ["3308"],
  ["2611"],
  ["1930", "3308"],
  [],
]

PERIODS: list[tuple[date, date]] = [
  (date(2026, 1, 1), date(2026, 1, 31)),
  (date(2026, 2, 1), date(2026, 2, 28)),
  (date(2026, 3, 1), date(2026, 3, 31)),
  (date(2026, 1, 1), date(2026, 3, 31)),
  (date(2026, 4, 1), date(2026, 6, 30)),
  (date(2026, 1, 1), date(2026, 12, 31)),
  (date(2026, 2, 14), date(2026, 2, 14)),
  (date(2025, 12, 1), date(2026, 1, 15)),
]

KINDS: list[list[tuple[str, int, int]]] = [
  [("1510", 10000, 0), ("3308", 0, 10000)],
  [("1510", 12500, 0), ("3108", 0, 2500), ("3308", 0, 7500), ("3308", 0, 2500)],
  [("1930", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250)],
  [("6540", 100, 0), ("2645", 25, 0), ("2614", 0, 25), ("2440", 0, 100)],
  [("4536", 500, 0), ("2645", 60, 0), ("2624", 0, 60), ("2440", 0, 500)],
  [("1510", 300, 0), ("3107", 0, 300)],
]

# The definition, as a plain query: what the function must return.
_EXPECTED = text("""
  SELECT COALESCE(jsonb_agg(jsonb_build_object(
           'id', e.id, 'voucher_series', e.voucher_series, 'voucher_number', e.voucher_number,
           'entry_date', e.entry_date, 'description', e.description, 'status', e.status,
           'source_type', e.source_type, 'source_id', e.source_id, 'reverses_id', e.reverses_id,
           'correction_of_id', e.correction_of_id,
           'lines', (
             SELECT jsonb_agg(jsonb_build_object('id', l.id, 'account_number', l.account_number,
                      'debit_amount', l.debit_amount, 'credit_amount', l.credit_amount)
                    ORDER BY l.account_number, l.sort_order, l.id)
             FROM public.journal_entry_lines l
             WHERE l.journal_entry_id = e.id AND (CAST(:all_lines AS boolean) OR l.account_number = ANY (:accounts))
           )) ORDER BY e.id), '[]'::jsonb)::text
  FROM public.journal_entries e
  WHERE e.company_id = :company_id AND e.status = ANY (:statuses) AND e.entry_date BETWEEN :start AND :end
    AND EXISTS (SELECT 1 FROM public.journal_entry_lines a WHERE a.journal_entry_id = e.id AND a.account_number = ANY (:accounts))
""").bindparams(bindparam("accounts", type_=ARRAY(Text())), bindparam("statuses", type_=ARRAY(Text())))


async def expected(session: AsyncSession, company_id: UUID, start: date, end: date, accounts: list[str], statuses: list[str], all_lines: bool) -> Any:
  raw = await session.scalar(
    _EXPECTED,
    {"company_id": company_id, "start": start, "end": end, "accounts": accounts, "statuses": statuses, "all_lines": all_lines},
  )
  return json.loads(raw, parse_float=Decimal)


async def differing(session: AsyncSession, company_id: UUID) -> list[str]:
  found: list[str] = []
  for start, end in PERIODS:
    for accounts in ACCOUNT_SETS:
      for statuses in (["posted", "reversed"], ["posted"], ["reversed"]):
        for all_lines in (False, True):
          want = await expected(session, company_id, start, end, accounts, statuses, all_lines)
          got = await get_entries_with_account_lines(session, company_id, start, end, accounts, statuses, all_lines)
          if want != got:
            found.append(f"{start}..{end} {accounts} {statuses} {all_lines}")
  return found


class Fixture:
  def __init__(self, seeded: Seeded, other: Seeded, draft_id: UUID) -> None:
    self.seeded = seeded
    self.other = other
    self.draft_id = draft_id


async def build(session: AsyncSession) -> Fixture:
  seeded = await seed_company(session)
  company = CashCompany(seeded.user_id, seeded.company_id, seeded.fiscal_period_id, seeded.fiscal_period_id)
  for i in range(90):
    entry_date = date(2026, 1, 1) + timedelta(days=i * 2)
    entry_id = await insert_posted_journal_entry(
      session,
      seeded,
      voucher_number=next_seq() % 1_000_000_000,
      entry_date=entry_date,
      description=f"account lines {entry_date.isoformat()}",
      lines=[Line(account, debit_amount=debit, credit_amount=credit) for account, debit, credit in KINDS[i % len(KINDS)]],
    )
    # Every 7th is annulled two days later: a reversed original and its storno.
    if i % 7 == 0:
      await storno_entry(session, company, entry_id, on=date(2026, 1, 3) + timedelta(days=i * 2))
  # A draft EU sale never counts.
  draft_id = await insert_draft_journal_entry(session, seeded, entry_date=date(2026, 2, 14), description="draft EU sale")
  await insert_lines(session, draft_id, [Line("1510", debit_amount=999), Line("3308", credit_amount=999)])

  # Another company's EU sale on the same days.
  other = await seed_company(session)
  await insert_posted_journal_entry(
    session,
    other,
    voucher_number=next_seq() % 1_000_000_000,
    entry_date=date(2026, 2, 14),
    lines=[Line("1510", debit_amount=4000), Line("3308", credit_amount=4000)],
  )
  return Fixture(seeded, other, draft_id)


class TestGetEntriesWithAccountLines:
  async def test_returns_the_definition_for_every_period_account_set_status_set_and_line_choice_built(self, session: AsyncSession) -> None:
    fx = await build(session)
    company_id = fx.seeded.company_id
    assert await scalar(session, "SELECT EXISTS (SELECT 1 FROM ledger_account_days_companies WHERE company_id = :c)", c=company_id) is True
    assert await differing(session, company_id) == []
    # The fixtures are not empty: the year holds the EU sales and their stornos.
    year = await get_entries_with_account_lines(
      session, company_id, date(2026, 1, 1), date(2026, 12, 31), ["3308", "3108", "3107"], ["posted", "reversed"], False
    )
    assert len(year) > 40
    assert not any(entry["id"] == str(fx.draft_id) for entry in year)
    assert any(entry["status"] == "reversed" for entry in year)
    # A verifikat with two lines on 3308 and one on 3108 keeps all three, by account.
    split = next(entry for entry in year if len(entry["lines"]) == 3)
    assert [line["account_number"] for line in split["lines"]] == ["3108", "3308", "3308"]

  async def test_returns_the_definition_before_the_build_cron_reaches_the_company(self, session: AsyncSession) -> None:
    fx = await build(session)
    await session.execute(text("DELETE FROM ledger_account_days_companies WHERE company_id = :c"), {"c": fx.seeded.company_id})
    assert await differing(session, fx.seeded.company_id) == []

  async def test_is_scoped_to_the_caller(self, session: AsyncSession) -> None:
    fx = await build(session)
    args = (date(2026, 2, 1), date(2026, 2, 28), ["3308"], ["posted", "reversed"], True)
    async with as_user(session, fx.seeded.user_id, fx.seeded.company_id):
      own = await get_entries_with_account_lines(session, fx.seeded.company_id, *args)
      others = await get_entries_with_account_lines(session, fx.other.company_id, *args)
    assert len(own) > 0
    assert others == []
