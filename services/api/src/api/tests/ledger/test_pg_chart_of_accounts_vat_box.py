"""Port of tests/pg/chart-of-accounts-vat-box.pg.test.ts: chart_of_accounts.vat_box, the per-account momsruta override
for 26xx VAT accounts (20260918153000). The CHECK mirrors ACCOUNT_VAT_BOXES and isVatBoxAccount in
lib/vat/account-vat-box.ts.
"""

from uuid import UUID

import pytest
from api.tests.fixtures.pg import Seeded, refused, seed_company
from api.tests.ledger.conftest import insert_account
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

REFUSED = "chart_of_accounts_vat_box_check"


async def account(session: AsyncSession, seeded: Seeded, number: str) -> None:
  await insert_account(
    session,
    seeded.company_id,
    seeded.user_id,
    number,
    account_name=f"Test account {number}",
    account_type="liability" if number.startswith("2") else "expense",
    plan_type="full_bas",
  )


async def set_vat_box(session: AsyncSession, company_id: UUID, number: str, box: str | None) -> None:
  await session.execute(
    text("UPDATE chart_of_accounts SET vat_box = :box WHERE company_id = :c AND account_number = :n"), {"c": company_id, "box": box, "n": number}
  )


async def test_accepts_every_box_code_and_null_on_a_26xx_account(session: AsyncSession) -> None:
  seeded = await seed_company(session)
  await account(session, seeded, "2617")
  for box in ("10", "11", "12", "30", "31", "32", "60", "61", "62", "48", None):
    async with session.begin_nested():
      await set_vat_box(session, seeded.company_id, "2617", box)


async def test_refuses_boxes_outside_the_set(session: AsyncSession) -> None:
  seeded = await seed_company(session)
  await account(session, seeded, "2616")
  for box in ("49", "50", "05", "20", "ruta30", "none", ""):
    async with refused(session, REFUSED):
      await set_vat_box(session, seeded.company_id, "2616", box)


async def test_refuses_an_override_on_2650_and_on_non_26xx_accounts(session: AsyncSession) -> None:
  seeded = await seed_company(session)
  for number in ("2650", "2440", "4545"):
    await account(session, seeded, number)
  for number in ("2650", "2440", "4545"):
    async with refused(session, REFUSED):
      await set_vat_box(session, seeded.company_id, number, "30")
    async with session.begin_nested():
      await set_vat_box(session, seeded.company_id, number, None)
