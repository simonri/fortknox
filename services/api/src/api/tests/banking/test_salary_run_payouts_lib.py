"""Port of src/lib/transactions/__tests__/salary-run-payouts.test.ts (13): a net-pay bank row a booked salary run
already books is offered the link to the run's verifikat (crm#1462); a row with no run near it is flagged so a
net-salary proposal can say to create the run first. The reads the TS queued are database rows here."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.banking.categorize_fakes import insert_row
from api.tests.banking.conftest import insert_cash_account, insert_transaction, replica
from api.tests.ledger.conftest import anonymous, insert_entry, insert_period
from api.tests.reconciliation.rows import failing_statements
from api.tests.tenancy.conftest import make_company
from api.transactions.salary_run_payouts import SALARY_RUN_MISSING_HINT, find_salary_run_payouts, salary_payout_link_proposal
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NET = Decimal("59696")


def payout(**over: Any) -> dict[str, Any]:
  return {
    "id": "tx-pay",
    "amount": -NET,
    "currency": "SEK",
    "date": "2026-10-24",
    "journal_entry_id": None,
    "is_ignored": False,
    "cash_account_id": None,
    **over,
  }


async def salary_run(session: AsyncSession, company: UUID, user: User, entry: UUID | None) -> UUID:
  return await insert_row(
    session,
    "salary_runs",
    company_id=company,
    user_id=user.id,
    period_year=2026,
    period_month=10,
    payment_date=date(2026, 10, 25),
    salary_entry_id=entry,
  )


async def booked_run(session: AsyncSession, company: UUID, user: User) -> tuple[UUID, UUID, UUID]:
  """October's run booked on L12 with its net pay on 1930: (run, verifikat, the 1930 cash account)."""
  period = await insert_period(session, company, user.id)
  entry, _ = await insert_entry(
    session, company, user.id, period, [("7210", NET, 0), ("1930", 0, NET)], entry_date=date(2026, 10, 25), voucher_series="L", voucher_number=12
  )
  return await salary_run(session, company, user, entry), entry, await insert_cash_account(session, company)


async def employee(session: AsyncSession, company: UUID, user: User, *, active: bool = True) -> None:
  await insert_row(
    session,
    "employees",
    company_id=company,
    user_id=user.id,
    first_name="Sofie",
    last_name="Persson",
    personnummer=f"enc-{uuid4()}",
    personnummer_last4="0000",
    employment_start=date(2026, 1, 1),
    is_active=active,
  )


class TestFindSalaryRunPayouts:
  async def test_links_the_open_net_pay_row_to_the_booked_run_verifikat(self, session: AsyncSession, company: UUID, user: User) -> None:
    run, entry, cash = await booked_run(session, company, user)
    found = await find_salary_run_payouts(session, company, [payout(cash_account_id=str(cash))])
    assert found.links == {
      "tx-pay": {"journal_entry_id": str(entry), "salary_run_id": str(run), "voucher": "L12", "entry_date": "2026-10-25", "period": "2026-10"}
    }
    assert found.without_run == set()

  async def test_reads_nothing_for_rows_that_cannot_be_a_payout_money_in_booked_ignored_foreign_currency(self) -> None:
    rows = [payout(id="in", amount=NET), payout(id="booked", journal_entry_id="je-x"), payout(id="ignored", is_ignored=True), payout(id="eur", currency="EUR")]
    # No session at all: a read would raise.
    assert (await find_salary_run_payouts(None, uuid4(), rows)).links == {}  # type: ignore[arg-type]

  async def test_does_not_offer_a_verifikat_another_bank_row_already_books(self, session: AsyncSession, company: UUID, user: User) -> None:
    _, entry, _ = await booked_run(session, company, user)
    async with replica(session):
      await insert_transaction(session, company, user.id, journal_entry_id=entry)
    assert (await find_salary_run_payouts(session, company, [payout()])).links == {}

  async def test_does_not_offer_a_verifikat_bulk_linked_to_a_bank_row(self, session: AsyncSession, company: UUID, user: User) -> None:
    _, entry, _ = await booked_run(session, company, user)
    async with replica(session):
      linked = await insert_transaction(session, company, user.id)
    await insert_row(
      session,
      "transaction_voucher_links",
      user_id=user.id,
      company_id=company,
      transaction_id=linked,
      journal_entry_id=entry,
      allocated_amount=-NET,
      role="bank_line",
    )
    assert (await find_salary_run_payouts(session, company, [payout()])).links == {}

  async def test_needs_the_same_ore_on_the_same_bank_account_inside_the_window(self, session: AsyncSession, company: UUID, user: User) -> None:
    await booked_run(session, company, user)
    other = await insert_cash_account(session, company, ledger_account="1931")
    assert (await find_salary_run_payouts(session, company, [payout(amount=Decimal("-59695.99"))])).links == {}
    assert (await find_salary_run_payouts(session, company, [payout(cash_account_id=str(other))])).links == {}
    assert (await find_salary_run_payouts(session, company, [payout(date="2026-10-10")])).links == {}
    assert len((await find_salary_run_payouts(session, company, [payout(date="2026-10-18")])).links) == 1

  async def test_gives_one_payout_to_one_row_the_closest_date(self, session: AsyncSession, company: UUID, user: User) -> None:
    await booked_run(session, company, user)
    found = await find_salary_run_payouts(session, company, [payout(id="far", date="2026-10-20"), payout(id="near", date="2026-10-25")])
    assert list(found.links) == ["near"]

  async def test_flags_a_net_salary_row_with_no_run_paid_nearby_when_the_company_has_employees(self, session: AsyncSession, company: UUID, user: User) -> None:
    await employee(session, company, user)
    found = await find_salary_run_payouts(session, company, [payout()], {"tx-pay"})
    assert (found.links, found.without_run) == ({}, {"tx-pay"})

  async def test_does_not_flag_it_in_a_company_with_no_employees_salary_run_elsewhere(self, session: AsyncSession, company: UUID, user: User) -> None:
    await employee(session, company, user, active=False)
    assert (await find_salary_run_payouts(session, company, [payout()], {"tx-pay"})).without_run == set()

  async def test_does_not_flag_a_row_when_an_unbooked_run_is_paid_nearby(self, session: AsyncSession, company: UUID, user: User) -> None:
    await employee(session, company, user)
    await salary_run(session, company, user, None)
    found = await find_salary_run_payouts(session, company, [payout()], {"tx-pay"})
    assert (found.links, found.without_run) == ({}, set())

  async def test_throws_on_a_read_error_the_caller_treats_it_as_no_suggestion(self, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("ALTER TABLE salary_runs RENAME COLUMN payment_date TO payment_date_gone"))
    with pytest.raises(DBAPIError):
      await find_salary_run_payouts(session, company, [payout()])


class TestSalaryPayoutLinkProposal:
  LINK: Any = {"journal_entry_id": "je-run", "salary_run_id": "run-10", "voucher": "L12", "entry_date": "2026-10-25", "period": "2026-10"}

  async def test_links_with_gnubok_reconcile_match_arguments_and_never_books_from_the_row(self) -> None:
    proposal = salary_payout_link_proposal({"id": "tx-pay", "cash_account_id": "ca-1930"}, self.LINK)
    assert proposal is not None
    assert (proposal["source"], proposal["books_without_review"]) == ("ledger_link", False)
    assert proposal["link_args"] == {"account_key": "bank:ca-1930", "pairs": [{"external_ids": ["tx-pay"], "journal_entry_ids": ["je-run"]}]}
    assert proposal["why"] == (
      "Lönekörningen för 2026-10 är bokförd (verifikat L12, 2026-10-25) och bokför redan nettolönen från banken. "  # noqa: ISC002
      "Koppla raden; bokförs den igen räknas lönen två gånger."
    )

  async def test_offers_nothing_for_a_row_with_no_cash_account(self) -> None:
    assert salary_payout_link_proposal({"id": "tx-pay", "cash_account_id": None}, self.LINK) is None

  async def test_the_missing_run_hint_names_the_tool_that_creates_the_run(self) -> None:
    assert "bruttolön, skatt och arbetsgivaravgifter" in SALARY_RUN_MISSING_HINT
    assert "gnubok_create_salary_run" in SALARY_RUN_MISSING_HINT


class TestSalaryRunPayoutsRoute:
  """POST /transactions/salary-run-payouts, Att bokföra's browser read of the matcher (Fortknox-only route)."""

  async def test_answers_the_links_of_the_companys_open_rows(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    run, entry, cash = await booked_run(session, company, user)
    row = {"amount": -NET, "tx_date": date(2026, 10, 24)}
    # Closer to the run, but another company's.
    other = await make_company(session, user.id, name="Annat AB", active=False)
    foreign = await insert_transaction(session, other, user.id, amount=-NET, tx_date=date(2026, 10, 25))
    tx = await insert_transaction(session, company, user.id, cash_account_id=cash, **row)

    res = await client.post("/transactions/salary-run-payouts", json={"transaction_ids": [str(foreign), str(tx), "not-an-id"]})

    assert res.status_code == 200
    assert res.json() == {
      "data": {
        str(tx): {"journal_entry_id": str(entry), "salary_run_id": str(run), "voucher": "L12", "entry_date": "2026-10-25", "period": "2026-10"}
      }
    }

  async def test_answers_no_links_without_rows(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/transactions/salary-run-payouts", json={})
    assert (res.status_code, res.json()) == (200, {"data": {}})

  async def test_answers_500_when_the_read_fails(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    tx = await insert_transaction(session, company, user.id, amount=-NET, tx_date=date(2026, 10, 24))
    async with failing_statements(session, "FROM salary_runs", "db down", "57014"):
      res = await client.post("/transactions/salary-run-payouts", json={"transaction_ids": [str(tx)]})
    assert res.status_code == 500

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", "/transactions/salary-run-payouts", json={"transaction_ids": []})).status_code == 401
