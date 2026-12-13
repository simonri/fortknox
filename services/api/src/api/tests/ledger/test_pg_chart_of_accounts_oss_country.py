"""Port of tests/pg/chart-of-accounts-oss-country.pg.test.ts: chart_of_accounts.oss_country and oss_vat_rate, the EU
country an OSS account is for (20261123141500). The CHECKs rest on the account's class and number; which countries
are member states, and which account is a sales account, is decided in lib/vat/oss-accounts.ts.
"""

from decimal import Decimal
from uuid import UUID

import pytest
from api.tests.fixtures.pg import Seeded, refused, seed_company
from api.tests.ledger.conftest import insert_account
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

REFUSED = "chart_of_accounts_oss_(country|vat_rate)_check"

Rate = Decimal | int | None


async def account(session: AsyncSession, seeded: Seeded, number: str) -> None:
  await insert_account(session, seeded.company_id, seeded.user_id, number, account_name=f"Test account {number}", plan_type="full_bas")


async def set_oss(session: AsyncSession, company_id: UUID, number: str, country: str | None, rate: Rate) -> None:
  await session.execute(
    text("UPDATE chart_of_accounts SET oss_country = :country, oss_vat_rate = :rate WHERE company_id = :c AND account_number = :n"),
    {"c": company_id, "country": country, "rate": rate, "n": number},
  )


async def accepted(session: AsyncSession, company_id: UUID, number: str, country: str | None, rate: Rate) -> None:
  async with session.begin_nested():
    await set_oss(session, company_id, number, country, rate)


async def refuses(session: AsyncSession, company_id: UUID, number: str, country: str | None, rate: Rate) -> None:
  async with refused(session, REFUSED):
    await set_oss(session, company_id, number, country, rate)


async def test_takes_a_country_with_its_rate_on_a_class_3_account_and_clears_again(session: AsyncSession) -> None:
  seeded = await seed_company(session)
  await account(session, seeded, "3149")
  await accepted(session, seeded.company_id, "3149", "DE", 19)
  await accepted(session, seeded.company_id, "3149", "FI", Decimal("25.5"))
  await accepted(session, seeded.company_id, "3149", None, None)


async def test_takes_a_country_alone_on_a_26xx_account_eu_included(session: AsyncSession) -> None:
  seeded = await seed_company(session)
  await account(session, seeded, "2671")
  await accepted(session, seeded.company_id, "2671", "DE", None)
  await accepted(session, seeded.company_id, "2671", "EU", None)
  await accepted(session, seeded.company_id, "2671", None, None)


async def test_refuses_a_class_3_account_a_country_without_a_rate_and_a_vat_account_a_rate(session: AsyncSession) -> None:
  seeded = await seed_company(session)
  await account(session, seeded, "3149")
  await account(session, seeded, "2671")
  await refuses(session, seeded.company_id, "3149", "DE", None)
  await refuses(session, seeded.company_id, "2671", "DE", 19)


async def test_refuses_sweden_and_anything_that_is_not_two_capital_letters(session: AsyncSession) -> None:
  seeded = await seed_company(session)
  await account(session, seeded, "3149")
  for country in ("SE", "de", "DEU", "D", "", "Tyskland"):
    await refuses(session, seeded.company_id, "3149", country, 19)


async def test_refuses_a_rate_without_a_country_and_a_rate_of_0_100_or_below_0(session: AsyncSession) -> None:
  seeded = await seed_company(session)
  await account(session, seeded, "3149")
  await refuses(session, seeded.company_id, "3149", None, 19)
  for rate in (0, 100, -7):
    await refuses(session, seeded.company_id, "3149", "DE", rate)


async def test_refuses_2650_and_every_account_outside_class_3_and_26xx(session: AsyncSession) -> None:
  seeded = await seed_company(session)
  for number in ("2650", "2440", "1930", "4010"):
    await account(session, seeded, number)
    await refuses(session, seeded.company_id, number, "DE", None)
    await refuses(session, seeded.company_id, number, "DE", 19)
    await accepted(session, seeded.company_id, number, None, None)
