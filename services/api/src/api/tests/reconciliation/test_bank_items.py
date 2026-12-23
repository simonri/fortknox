"""get_bank_reconciliation_items (api.reconciliation.bank_items) on real rows: what the listing tests (test_items.py)
do not tell apart. Accounted's own suite of the read, tests/pg/bank-reconciliation-facts.pg.test.ts, is
reconciliation.tests.02's."""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.reconciliation.bank_items import BankItemRead, get_bank_reconciliation_items
from api.tests.fixtures.pg import Seeded, as_user, seed_company
from api.tests.reconciliation.rows import L, bank_lines, cash_account, entry, fiscal_year, junction, transaction
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def read(session: AsyncSession, s: Seeded, cash: UUID, **options: Any) -> BankItemRead:
  window = {"with_rows": True, "with_ledger": False, "matched_limit": 50, **options}
  return await get_bank_reconciliation_items(session, s.company_id, "1930", "SEK", str(cash), True, None, None, **window)


async def linked_row(session: AsyncSession, s: Seeded, cash: UUID, number: int, on: date, **kwargs: Any) -> str:
  je = await entry(session, s, number, bank_lines(-1), on=on, **kwargs)
  return str(await transaction(session, s, -1, on, journal_entry_id=je, cash_account_id=cash))


class TestGetBankReconciliationItems:
  async def test_names_the_bank_line_verifikat_of_a_split_row_before_an_earlier_supplementary_one(self, session: AsyncSession, tenant: Seeded) -> None:
    cash = await cash_account(session, tenant.company_id, "1930", is_primary=True)
    other = await entry(session, tenant, 1, (L("2440", debit_amount=5), L("5010", credit_amount=5)))
    bank_line = await entry(session, tenant, 2, bank_lines(-100))
    tx = await transaction(session, tenant, -100, cash_account_id=cash, reconciliation_method="manual")
    await junction(session, tenant, tx, other, -5, role="other")
    await junction(session, tenant, tx, bank_line, -100)
    (row,) = (await read(session, tenant, cash))["matched_rows"]
    assert (row["id"], row["journal_entry_id"], row["linked_journal_entry_id"]) == (str(tx), None, str(bank_line))

  async def test_pages_the_matched_rows_newest_first_and_less_the_open_ones_when_they_come_first(self, session: AsyncSession, tenant: Seeded) -> None:
    cash = await cash_account(session, tenant.company_id, "1930", is_primary=True)
    matched = [await linked_row(session, tenant, cash, n, date(2026, 7, 20 - n)) for n in range(1, 5)]
    opened = [str(await transaction(session, tenant, 7, date(2026, 7, n), cash_account_id=cash, is_ignored=n == 1)) for n in (2, 1)]

    page = await read(session, tenant, cash, matched_offset=1, matched_limit=2)
    assert (page["matched_count"], [r["id"] for r in page["matched_rows"]]) == (4, matched[1:3])
    assert [r["id"] for r in page["open_rows"]] == opened

    after_open = await read(session, tenant, cash, matched_limit=3, matched_after_open=True)
    assert [r["id"] for r in after_open["matched_rows"]] == matched[:1]
    assert (await read(session, tenant, cash, matched_limit=1, matched_after_open=True))["matched_rows"] == []

  async def test_starts_the_window_at_an_opening_balance_inside_it(self, session: AsyncSession, tenant: Seeded) -> None:
    cash = await cash_account(session, tenant.company_id, "1930", is_primary=True)
    year_2025 = await fiscal_year(session, tenant, 2025)
    before = await linked_row(session, tenant, cash, 1, date(2025, 6, 1), fiscal_period_id=year_2025)
    await transaction(session, tenant, 7, date(2025, 6, 2), cash_account_id=cash)
    after = await linked_row(session, tenant, cash, 2, date(2026, 6, 1))
    assert [r["id"] for r in (await read(session, tenant, cash))["matched_rows"]] == [after, before]

    await entry(session, tenant, 3, bank_lines(500), on=date(2026, 1, 1), source_type="opening_balance")
    floored = await read(session, tenant, cash, with_ledger=True)
    assert ([r["id"] for r in floored["matched_rows"]], floored["open_rows"]) == ([after], [])
    # The bank's history is where its rows start, whatever the window.
    assert floored["history_start"] == "2025-06-01"

  async def test_answers_nothing_about_a_company_to_a_user_who_is_not_a_member(self, session: AsyncSession, tenant: Seeded) -> None:
    cash = await cash_account(session, tenant.company_id, "1930", is_primary=True)
    await linked_row(session, tenant, cash, 1, date(2026, 6, 1))
    await entry(session, tenant, 2, bank_lines(40), on=date(2026, 6, 2))
    outsider = await seed_company(session)
    async with as_user(session, tenant.user_id):
      own = await read(session, tenant, cash, with_ledger=True)
    assert (own["matched_count"], len(own["ledger_lines"]), own["fiscal_year_starts"]) == (1, 1, ["2026-01-01"])
    async with as_user(session, outsider.user_id):
      foreign = await read(session, tenant, cash, with_ledger=True)
    assert foreign == {"open_rows": [], "matched_count": 0, "matched_rows": [], "history_start": None, "ledger_lines": [], "fiscal_year_starts": []}
