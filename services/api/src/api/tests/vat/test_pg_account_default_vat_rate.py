"""Port of tests/pg/account-default-vat-rate.pg.test.ts: chart_of_accounts.default_vat_rate (migrations 20260709120000 and
20260728120000).

- a CHECK keeps the rate to the sats the app understands (0, 0.06, 0.12, 0.25) or NULL;
- the kept trigger set_known_default_vat_rate ships öresavrundning (3740) as momsfri on every insert path (company seed,
  SIE import, on-demand backfill, manual add), so a rounding line never inherits phantom moms, and the BAS revenue accounts
  whose sats is in their own name with that sats: the momsdeklaration reads default_vat_rate on class 3 to decide ruta 05
  membership (#1261);
- the trigger only fills an unset rate, so an explicit choice wins; other accounts keep NULL.
"""

from decimal import Decimal

import pytest
import pytest_asyncio
from api.tests.fixtures.pg import Seeded, refused, scalar, seed_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def seeded(session: AsyncSession) -> Seeded:
  return await seed_company(session)


async def insert_account(
  session: AsyncSession, s: Seeded, number: str, name: str, account_type: str = "revenue", *, balance: str = "debit", rate: Decimal | None = None
) -> Decimal | None:
  """The rate the row holds after the insert."""
  return await scalar(
    session,
    """
    INSERT INTO chart_of_accounts
      (user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance, plan_type,
       is_system_account, default_vat_rate)
    VALUES (:u, :c, :number, :name, :class, :group, :type, :balance, 'full_bas', false, :rate)
    RETURNING default_vat_rate
    """,
    **{"u": s.user_id, "c": s.company_id, "number": number, "name": name, "class": int(number[0]), "group": number[:2]},
    type=account_type,
    balance=balance,
    rate=rate,
  )


class TestDefaultVatRate:
  async def test_ships_oresavrundning_as_momsfri_when_the_rate_is_unset(self, session: AsyncSession, seeded: Seeded) -> None:
    assert await insert_account(session, seeded, "3740", "Öres- och kronutjämning") == 0

  async def test_keeps_an_explicit_rate_on_3740(self, session: AsyncSession, seeded: Seeded) -> None:
    assert await insert_account(session, seeded, "3740", "Öres- och kronutjämning", rate=Decimal("0.25")) == Decimal("0.25")

  async def test_leaves_other_accounts_with_no_default(self, session: AsyncSession, seeded: Seeded) -> None:
    assert await insert_account(session, seeded, "5010", "Lokalhyra", "expense") is None

  async def test_accepts_every_allowed_sats(self, session: AsyncSession, seeded: Seeded) -> None:
    for i, rate in enumerate(("0", "0.06", "0.12", "0.25")):
      assert await insert_account(session, seeded, f"60{i}0", f"Konto {i}", "expense", rate=Decimal(rate)) == Decimal(rate)

  async def test_rejects_a_rate_outside_the_allowed_set(self, session: AsyncSession, seeded: Seeded) -> None:
    async with refused(session, "chart_of_accounts_default_vat_rate_check"):
      await insert_account(session, seeded, "5020", "Felaktig sats", "expense", rate=Decimal("0.2"))


class TestBasRevenueSeeds:
  async def test_ships_3001_3002_3003_with_their_own_sats_and_3004_as_momsfri(self, session: AsyncSession, seeded: Seeded) -> None:
    rates = {number: await insert_account(session, seeded, number, f"Försäljning {number}", balance="credit") for number in ("3001", "3002", "3003", "3004")}
    assert rates == {"3001": Decimal("0.25"), "3002": Decimal("0.12"), "3003": Decimal("0.06"), "3004": 0}

  async def test_still_fills_3740(self, session: AsyncSession, seeded: Seeded) -> None:
    assert await insert_account(session, seeded, "3740", "Öres- och kronutjämning", balance="credit") == 0

  async def test_keeps_an_explicit_sats_on_a_seeded_account(self, session: AsyncSession, seeded: Seeded) -> None:
    assert await insert_account(session, seeded, "3001", "Försäljning inom Sverige, 25 % moms", balance="credit", rate=Decimal(0)) == 0

  async def test_leaves_user_added_revenue_accounts_unset(self, session: AsyncSession, seeded: Seeded) -> None:
    # 3013 is exactly the #1261 case: no varugrupp accounts are seeded, so the company adds it and chooses the sats itself.
    assert await insert_account(session, seeded, "3013", "Försäljning varugrupp 1, 6 % moms", balance="credit") is None
