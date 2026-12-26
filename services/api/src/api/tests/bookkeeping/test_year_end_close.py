"""GET and POST /bookkeeping/fiscal-periods/{id}/year-end through the ported year-end service, against the database.

Nothing in the bookkeeping module is faked here: the route, validateYearEndReadiness, previewYearEndClosing,
executeYearEndClosing, the engine, createNextPeriod, lock/close, the opening balances and the omföring all run for
real. Only other modules' stubs are faked, with their TS bodies or a small SQL equivalent (year_end_fakes), until
those modules land (RULINGS 14). The cases follow the shape of lib/core/bookkeeping/__tests__/year-end-invariants.pg.test.ts:
after the close class 3-8 nets to zero, the next year's IB mirrors the UB and 2099 starts the year at zero.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping import year_end_service
from api.models.user import User
from api.reports import service as reports
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.bookkeeping.year_end_fakes import install_year_end_fakes
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_posted_journal_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/bookkeeping/fiscal-periods"


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  install_year_end_fakes(monkeypatch)


async def year_2024(session: AsyncSession, user: User, company: UUID) -> Seeded:
  """FY 2024 with a sale (D 1930 / K 3001 10 000) and rent (D 5010 / K 1930 4 000), posted as A1-A2."""
  period_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO fiscal_periods (id, user_id, company_id, name, period_start, period_end)
      VALUES (:id, :u, :c, 'FY 2024', DATE '2024-01-01', DATE '2024-12-31')
    """),
    {"id": period_id, "u": user.id, "c": company},
  )
  s = Seeded(user.id, company, period_id)
  # The closing's currency revaluation reads the accounting method and refuses without it (accounted#58).
  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, user_id, accounting_method) VALUES (:c, :u, 'accrual')
      ON CONFLICT (company_id) DO UPDATE SET accounting_method = EXCLUDED.accounting_method
    """),
    {"c": company, "u": user.id},
  )
  await insert_accounts(session, company, user.id, "1930", "2098", "2099", "3001", "5010")
  await insert_posted_journal_entry(
    session, s, voucher_number=1, entry_date=date(2024, 3, 1), lines=(Line("1930", debit_amount=10000), Line("3001", credit_amount=10000))
  )
  await insert_posted_journal_entry(
    session, s, voucher_number=2, entry_date=date(2024, 4, 1), lines=(Line("5010", debit_amount=4000), Line("1930", credit_amount=4000))
  )
  await session.execute(
    text("INSERT INTO voucher_sequences (company_id, user_id, fiscal_period_id, voucher_series, last_number) VALUES (:c, :u, :p, 'A', 2)"),
    {"c": company, "u": user.id, "p": period_id},
  )
  return s


async def balances(session: AsyncSession, period_id: Any) -> dict[str, float]:
  rows = (
    await session.execute(
      text("""
        SELECT l.account_number, SUM(l.debit_amount - l.credit_amount)
          FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id
         WHERE e.fiscal_period_id = CAST(:p AS uuid) AND e.status = 'posted'
         GROUP BY 1 ORDER BY 1
      """),
      {"p": str(period_id)},
    )
  ).all()
  return {account: float(net) for account, net in rows}


class TestYearEndPreviewRoute:
  async def test_answers_the_readiness_and_the_preview_of_a_real_year(
    self, client: httpx.AsyncClient, user: User, company: UUID, session: AsyncSession
  ) -> None:
    s = await year_2024(session, user, company)
    res = await client.get(f"{URL}/{s.fiscal_period_id}/year-end")
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    validation, preview = data["validation"], data["preview"]
    assert validation["ready"] is True
    assert validation["blockers"] == []
    assert validation["voucherGaps"] == []
    assert validation["trialBalanceBalanced"] is True
    assert validation["unbookedTransactionCount"] == 0
    assert preview["netResult"] == 6000
    assert (preview["closingAccount"], preview["closingAccountName"]) == ("2099", "Årets resultat")
    assert [(l["account_number"], l["debit_amount"], l["credit_amount"]) for l in preview["closingLines"]] == [
      ("3001", 10000, 0),
      ("5010", 0, 4000),
      ("2099", 0, 6000),
    ]
    assert preview["bolagsskattMissing"] is True
    assert preview["resultAppropriation"] == {
      "from_account": "2099",
      "to_account": "2098",
      "amount": 6000,
      "direction": "profit",
      "entry_date": "2025-01-01",
      "skipped_reason": None,
      "disposed_by": [],
    }

  async def test_reports_the_blockers_of_a_year_not_ready_to_close(self, client: httpx.AsyncClient, user: User, company: UUID, session: AsyncSession) -> None:
    s = await year_2024(session, user, company)
    await insert_draft_journal_entry(session, s, entry_date=date(2024, 5, 1))
    res = await client.get(f"{URL}/{s.fiscal_period_id}/year-end")
    assert res.status_code == 200
    validation = res.json()["data"]["validation"]
    assert validation["ready"] is False
    assert [b["code"] for b in validation["blockers"]] == ["DRAFT_ENTRIES"]
    assert validation["errors"] == ["1 utkast måste bokföras eller raderas innan bokslut"]

  async def test_answers_period_not_found_for_another_companys_period(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    # The trial balance of a period outside the company is refused with "Fiscal period not found" (trial-balance.ts).
    async def not_found(*args: Any, **kwargs: Any) -> Any:
      raise ValueError("Fiscal period not found")

    monkeypatch.setattr(reports, "generate_trial_balance", not_found)
    res = await client.get(f"{URL}/{uuid4()}/year-end")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "PERIOD_NOT_FOUND"


class TestYearEndCloseRoute:
  async def test_closes_the_year_books_the_ib_and_moves_the_result_off_2099(
    self, client: httpx.AsyncClient, user: User, company: UUID, session: AsyncSession
  ) -> None:
    s = await year_2024(session, user, company)
    res = await client.post(f"{URL}/{s.fiscal_period_id}/year-end")
    assert res.status_code == 200, res.text
    data = res.json()["data"]

    closing = data["closingEntry"]
    assert (closing["source_type"], closing["status"], closing["entry_date"]) == ("year_end", "posted", "2024-12-31")
    # The company's series for year_end, not a hardcoded A.
    assert (closing["voucher_series"], closing["voucher_number"]) == ("I", 1)
    assert closing["description"] == "Årsbokslut FY 2024"
    next_period = data["nextPeriod"]
    assert (next_period["name"], next_period["period_start"], next_period["period_end"]) == ("Räkenskapsår 2025", "2025-01-01", "2025-12-31")
    assert next_period["previous_period_id"] == str(s.fiscal_period_id)
    assert data["revaluationEntry"] is None
    assert data["resultAppropriationFailed"] is False
    assert data["continuity"] == {
      "valid": True,
      "period_name": "Räkenskapsår 2025",
      "previous_period_name": "FY 2024",
      "discrepancies": [],
      "checked_accounts": 2,
    }

    # The closed year: class 3-8 nets to zero, the result sits on 2099, the period is closed and locked.
    assert await balances(session, s.fiscal_period_id) == {"1930": 6000, "2099": -6000, "3001": 0, "5010": 0}
    period = (await session.execute(text("SELECT * FROM fiscal_periods WHERE id = :p"), {"p": s.fiscal_period_id})).mappings().one()
    assert period["is_closed"] is True
    assert period["locked_at"] is not None
    assert str(period["closing_entry_id"]) == closing["id"]

    # The next year: the IB mirrors the UB and the omföring moves the result to 2098, so 2099 opens at zero.
    ib = data["openingBalanceEntry"]
    assert (ib["source_type"], ib["entry_date"], ib["description"]) == ("opening_balance", "2025-01-01", "Ingående balans Räkenskapsår 2025")
    assert [(l["account_number"], l["debit_amount"], l["credit_amount"]) for l in ib["lines"]] == [("1930", 6000, 0), ("2099", 0, 6000)]
    omforing = data["resultAppropriationEntry"]
    assert omforing["source_type"] == "result_appropriation"
    assert omforing["description"] == "Omföring av föregående års resultat (2099 → 2098)"
    assert [(l["account_number"], l["debit_amount"], l["credit_amount"], l["line_description"]) for l in omforing["lines"]] == [
      ("2099", 6000, 0, "Omföring av föregående års resultat"),
      ("2098", 0, 6000, "Föregående års resultat"),
    ]
    assert await balances(session, next_period["id"]) == {"1930": 6000, "2098": -6000, "2099": 0}
    next_row = (await session.execute(text("SELECT * FROM fiscal_periods WHERE id = CAST(:p AS uuid)"), {"p": next_period["id"]})).mappings().one()
    assert str(next_row["opening_balance_entry_id"]) == ib["id"]
    assert next_row["opening_balances_set"] is True
    assert next_row["continuity_verified"] is True

  async def test_refuses_a_year_that_is_not_ready_and_posts_nothing(self, client: httpx.AsyncClient, user: User, company: UUID, session: AsyncSession) -> None:
    s = await year_2024(session, user, company)
    await insert_draft_journal_entry(session, s, entry_date=date(2024, 5, 1))
    res = await client.post(f"{URL}/{s.fiscal_period_id}/year-end")
    # "Bokslutet kan inte verkställas: ..." matches none of the route's keywords: the generic error envelope.
    assert res.status_code == 500
    count = (await session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c AND source_type = 'year_end'"), {"c": company})).scalar()
    assert count == 0

  async def test_reuses_an_existing_next_period(self, client: httpx.AsyncClient, user: User, company: UUID, session: AsyncSession) -> None:
    s = await year_2024(session, user, company)
    next_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO fiscal_periods (id, user_id, company_id, name, period_start, period_end, previous_period_id)
        VALUES (:id, :u, :c, 'Räkenskapsår 2025', DATE '2025-01-01', DATE '2025-12-31', :prev)
      """),
      {"id": next_id, "u": user.id, "c": company, "prev": s.fiscal_period_id},
    )
    res = await client.post(f"{URL}/{s.fiscal_period_id}/year-end")
    assert res.status_code == 200, res.text
    assert res.json()["data"]["nextPeriod"]["id"] == str(next_id)
    count = (await session.execute(text("SELECT count(*) FROM fiscal_periods WHERE company_id = :c"), {"c": company})).scalar()
    assert count == 2

  async def test_reverses_the_closing_entry_when_the_result_accounts_do_not_net_to_zero(
    self, client: httpx.AsyncClient, user: User, company: UUID, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await year_2024(session, user, company)
    real = reports.generate_trial_balance
    calls = {"n": 0}

    async def drifting(*args: Any, **kwargs: Any) -> dict[str, Any]:
      result = await real(*args, **kwargs)
      calls["n"] += 1
      # The post-close check (the third read): a class 3 öre left behind.
      if calls["n"] == 3:
        result["rows"].append({"account_number": "3999", "account_name": "Drift", "account_class": 3, "closing_debit": 0, "closing_credit": 0.02})
      return result

    monkeypatch.setattr(reports, "generate_trial_balance", drifting)
    with pytest.raises(year_end_service.YearEndError, match=r"^Resultatkonton \(klass 3-8\) saknar nollställning efter bokslut: nettot är -0\.02 SEK$"):
      await year_end_service.execute_year_end_closing(session, company, user.id, str(s.fiscal_period_id))
    storno = (await session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c AND source_type = 'storno'"), {"c": company})).scalar()
    assert storno == 1
