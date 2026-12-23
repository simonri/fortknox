"""api.bookkeeping.ledger_balance (src/lib/bookkeeping/ledger-balance.ts) on real verifikat. Accounted's cases of it are
src/lib/reconciliation/__tests__/gl-balance.test.ts (reconciliation.api.02); these pin the ledger kernel's own reads."""

from datetime import date
from decimal import Decimal

import pytest
from api.bookkeeping import ledger_balance
from api.bookkeeping.ledger_balance import OpeningBalanceFloor, find_opening_balance_floor, sum_account_balance
from api.tests.bookkeeping.journal_fixtures import replace
from api.tests.events.conftest import capture_log
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.reconciliation.rows import L, entry, reverse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def on_1630(debit: str, credit: str = "0") -> tuple[L, L]:
  return (L("1630", debit_amount=Decimal(debit), credit_amount=Decimal(credit)), L("2710", debit_amount=Decimal(credit), credit_amount=Decimal(debit)))


async def booked(session: AsyncSession) -> Seeded:
  s = await seed_company(session)
  await entry(session, s, 1, on_1630("1000"), on=date(2026, 3, 1))
  original = await entry(session, s, 2, on_1630("0", "250.5"), on=date(2026, 8, 1))
  await reverse(session, s, original, 3, on_1630("250.5"), on=date(2026, 9, 1))
  await entry(session, s, 0, on_1630("77"), on=date(2026, 8, 2), status="draft")
  return s


class TestSumAccountBalance:
  async def test_sums_posted_and_reversed_entries_within_the_bounds(self, session: AsyncSession) -> None:
    s = await booked(session)
    assert await sum_account_balance(session, s.company_id, "1630") == 1000
    assert await sum_account_balance(session, s.company_id, "1630", cutoff_date="2026-08-01") == Decimal("749.5")
    assert await sum_account_balance(session, s.company_id, "1630", before_date="2026-08-01") == 1000
    assert await sum_account_balance(session, s.company_id, "1630", from_date="2026-08-01") == 0
    assert await sum_account_balance(session, s.company_id, "1930") == 0

  async def test_is_none_never_0_when_the_read_fails(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    log = capture_log(monkeypatch, ledger_balance)
    replace(monkeypatch, ledger_balance.entry_lines, "fetch_entry_lines", raises=RuntimeError("statement timeout"))
    assert await sum_account_balance(session, "00000000-0000-0000-0000-000000000001", "1630") is None
    assert log.messages("warn") == ["sumAccountBalance failed"]


class TestFindOpeningBalanceFloor:
  async def test_is_the_latest_ib_on_a_fiscal_years_first_day(self, session: AsyncSession) -> None:
    s = await booked(session)
    assert await find_opening_balance_floor(session, s.company_id, "1630", "2026-09-27") is None
    ib = await entry(session, s, 4, on_1630("0", "2768"), on=date(2026, 1, 1), source_type="opening_balance")
    await entry(session, s, 5, on_1630("3026"), on=date(2026, 5, 12), source_type="opening_balance")
    assert await find_opening_balance_floor(session, s.company_id, "1630", "2026-09-27") == OpeningBalanceFloor("2026-01-01", Decimal(-2768), [str(ib)])

  async def test_raises_when_the_floor_cannot_be_read(self, session: AsyncSession) -> None:
    s = await booked(session)
    await session.execute(text("ALTER TABLE fiscal_periods RENAME TO fiscal_periods_gone"))
    with pytest.raises(RuntimeError, match="^Kunde inte läsa ingående balans: "):
      await find_opening_balance_floor(session, s.company_id, "1630", "2026-09-27")
