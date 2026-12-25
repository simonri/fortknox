"""Port of src/lib/receipt-hunt/__tests__/candidate-sek-floor.test.ts (6) and candidate-window.test.ts (1, it.each of 2):
which bank rows the nightly hunt reads. The TS answered from rows through a stand-in applying the query's own filters; here
the rows are real and open_bank_rows filters them.

The 100 kr floor is in kronor whatever the row's currency (crm#1785), and the candidates reach twelve months back from the
Swedish calendar day (accounted#18).
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from api.common.dates import today_iso_stockholm
from api.expenses.receipt_hunt import hunt
from api.models.user import User
from api.tests.banking.conftest import insert_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

type BankRow = tuple[str, str, str, str | None]  # description, amount, currency, amount_sek


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, datetime]:
  now = {"now": datetime(2026, 11, 11, 10, 0, tzinfo=UTC)}
  monkeypatch.setattr(hunt, "today_iso_stockholm", lambda: today_iso_stockholm(now["now"]))
  return now


@pytest.mark.usefixtures("clock")
class TestTheFloorIsInKronor:
  async def hunted(self, session: AsyncSession, company: UUID, user: User, rows: list[BankRow]) -> list[str]:
    for description, amount, currency, amount_sek in rows:
      await insert_transaction(
        session,
        company,
        user.id,
        amount=Decimal(amount),
        tx_date=date(2026, 11, 1),
        description=description,
        currency=currency,
        amount_sek=None if amount_sek is None else Decimal(amount_sek),
      )
    return sorted(row["description"] for row in await hunt.fetch_candidate_transactions(session, str(company)))

  async def test_hunts_a_foreign_row_worth_100_kr_or_more_although_its_own_amount_is_under_100(self, session: AsyncSession, company: UUID, user: User) -> None:
    rows: list[BankRow] = [("usd-50", "-50", "USD", "-512.4"), ("eur-9", "-9", "EUR", "-100")]
    assert await self.hunted(session, company, user, rows) == ["eur-9", "usd-50"]

  async def test_skips_a_foreign_row_under_100_kr_although_its_own_amount_is_over_100(self, session: AsyncSession, company: UUID, user: User) -> None:
    rows: list[BankRow] = [("jpy-150", "-150", "JPY", "-9.8"), ("eur-120", "-120", "EUR", "-99.99")]
    assert await self.hunted(session, company, user, rows) == []

  async def test_weighs_a_sek_row_by_its_amount_as_before(self, session: AsyncSession, company: UUID, user: User) -> None:
    rows: list[BankRow] = [
      ("sek-100", "-100", "SEK", None),
      ("sek-99", "-99.99", "SEK", None),
      ("sek-250-twin", "-250", "SEK", "-250"),
      ("sek-50-twin", "-50", "SEK", "-50"),
    ]
    assert await self.hunted(session, company, user, rows) == ["sek-100", "sek-250-twin"]

  async def test_keeps_the_old_comparison_for_a_foreign_row_without_amount_sek(self, session: AsyncSession, company: UUID, user: User) -> None:
    rows: list[BankRow] = [("eur-150-no-sek", "-150", "EUR", None), ("eur-50-no-sek", "-50", "EUR", None)]
    assert await self.hunted(session, company, user, rows) == ["eur-150-no-sek"]

  async def test_never_hunts_money_in_whatever_its_kronor(self, session: AsyncSession, company: UUID, user: User) -> None:
    # The TS row was USD 50 worth +512.40 kr; a negative kronor value is what only the sign of `amount` keeps out.
    rows: list[BankRow] = [("usd-in", "50", "USD", "512.4"), ("sek-in", "500", "SEK", None), ("usd-in-odd", "50", "USD", "-512.4")]
    assert await self.hunted(session, company, user, rows) == []

  async def test_reads_past_1000_rows_with_the_floor_applied_to_every_one(self, session: AsyncSession, company: UUID, user: User) -> None:
    # Every other row is a USD charge worth over 100 kr; the rest are worth under 100 kr though their own number is over.
    await session.execute(
      text("""
        INSERT INTO transactions (id, user_id, company_id, date, description, amount, currency, amount_sek)
        SELECT gen_random_uuid(), :u, :c, DATE '2026-11-01', 'tx-' || lpad(i::text, 4, '0'),
               CASE WHEN i % 2 = 0 THEN -40 ELSE -400 END, CASE WHEN i % 2 = 0 THEN 'USD' ELSE 'JPY' END, CASE WHEN i % 2 = 0 THEN -410 ELSE -26 END
          FROM generate_series(0, 2399) i
      """),
      {"u": user.id, "c": company},
    )
    names = await self.hunted(session, company, user, [])
    assert len(names) == len(set(names)) == 1200
    assert all(int(name[3:]) % 2 == 0 for name in names)


class TestTheWindowFromTheSwedishDay:
  # 23:30 UTC is already the next day in Stockholm, in summer (UTC+2) and in winter (UTC+1).
  @pytest.mark.parametrize(
    ("instant", "since"),
    [(datetime(2026, 7, 1, 23, 30, tzinfo=UTC), date(2025, 7, 2)), (datetime(2026, 1, 15, 23, 30, tzinfo=UTC), date(2025, 1, 16))],
    ids=["summer", "winter"],
  )
  async def test_reads_from(self, session: AsyncSession, company: UUID, user: User, clock: dict[str, datetime], instant: datetime, since: date) -> None:
    clock["now"] = instant
    first = await insert_transaction(session, company, user.id, amount=-500, tx_date=since)
    await insert_transaction(session, company, user.id, amount=-500, tx_date=since - timedelta(days=1))
    assert [row["id"] for row in await hunt.fetch_candidate_transactions(session, str(company))] == [str(first)]
