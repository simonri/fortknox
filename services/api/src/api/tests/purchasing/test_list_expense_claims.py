"""Port of src/lib/expenses/__tests__/list-expense-claims.test.ts (2 cases) over api.expenses.claims_service.

The TS counted PostgREST pages; one statement reads the register here, so the first case asserts every claim past 1,000 and
the order the pages were read in."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.expenses.claims_service import list_expense_claims
from api.models.user import User
from api.salary import expense_claim_payout_state as payout_state
from api.tests.integrity.test_pg_utlagg_via_lon import insert_line, insert_run, insert_sre
from api.tests.purchasing.test_expense_claim_routes import insert_claim
from api.tests.purchasing.test_mileage_routes import insert_employee
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestListExpenseClaims:
  async def test_returns_every_claim_past_1000_ordered_on_date_created_at_and_id(self, session: AsyncSession, company: UUID, user: User) -> None:
    await session.execute(
      text("""
        INSERT INTO expense_claims (company_id, user_id, claimant_name, description, expense_date, amount_sek, expense_account, liability_account, created_at)
        SELECT :c, :u, 'Joakim', 'Kvitto', '2026-10-01', 100, '5410', '2893', '2026-10-01T00:00:00Z' FROM generate_series(1, 1001)
      """),
      {"c": company, "u": user.id},
    )
    newest = str(await insert_claim(session, company, user, expense_date=date(2026, 10, 2)))
    ids = [claim["id"] for claim in await list_expense_claims(session, company)]
    assert len(ids) == 1002
    assert ids[0] == newest
    assert ids[1:] == sorted(ids[1:])

  async def test_says_for_each_claim_whether_it_waits_for_a_payout_and_which_salary_run_repays_one_on_a_payslip_crm_1942(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    on_run = await insert_claim(session, company, user, expense_date=date(2026, 9, 3))
    waiting = await insert_claim(session, company, user, expense_date=date(2026, 9, 2))
    paid = await insert_claim(session, company, user, status="paid", expense_date=date(2026, 9, 1))
    employee = await insert_employee(session, company, user)
    run = await insert_run(session, company, user.id, month=10)
    await insert_line(session, await insert_sre(session, run, employee, company), company, amount=Decimal(500), claim_id=on_run)
    asked: list[list[str]] = []
    read = payout_state.read_payslip_lines_for_claims

    async def recorded(session_: Any, company_id: Any, claim_ids: Any) -> Any:
      asked.append(list(claim_ids))
      return await read(session_, company_id, claim_ids)

    monkeypatch.setattr(payout_state, "read_payslip_lines_for_claims", recorded)
    claims = await list_expense_claims(session, company)
    assert [(c["id"], c["awaits_payout"], (c["salary_run"] or {}).get("salary_run_id")) for c in claims] == [
      (str(on_run), False, str(run)),
      (str(waiting), True, None),
      (str(paid), False, None),
    ]
    assert claims[0]["salary_run"] == {
      "salary_run_id": str(run),
      "status": "draft",
      "period_year": 2026,
      "period_month": 10,
      "payment_date": "2026-10-25",
    }
    # The payslip is looked up for registered claims only.
    assert asked == [[str(on_run), str(waiting)]]
