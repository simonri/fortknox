"""chartAccountNamesLoader of src/lib/bookkeeping/chart-vat-treatments.ts (no test of its own upstream; the momskoder
readers are covered by test_rc_basis_reconcile.py)."""

from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.chart_vat_treatments import chart_account_names_loader
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.fixtures.pg import seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestChartAccountNamesLoader:
  async def test_answers_the_companys_own_names_of_the_accounts_asked(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    other = await seed_company(session)
    await insert_accounts(session, s.company_id, s.user_id, "4545", "4056")
    await insert_accounts(session, other.company_id, other.user_id, "4057")
    await session.execute(
      text("UPDATE chart_of_accounts SET account_name = 'Eget namn' WHERE company_id = :c AND account_number = '4545'"), {"c": s.company_id}
    )
    load = chart_account_names_loader(session, s.company_id)
    assert (await load(["4545", "4057", "9999"])) == {"4545": "Eget namn"}

  async def test_reads_nothing_when_no_account_is_asked(self) -> None:
    unread: Any = None
    assert await chart_account_names_loader(unread, UUID(int=0))([]) == {}
