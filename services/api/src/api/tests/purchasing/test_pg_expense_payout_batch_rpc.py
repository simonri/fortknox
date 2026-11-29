"""Port of tests/pg/expense-payout-batch-rpc.pg.test.ts (migration 20260904171000_expense_payout_batch_rpc), against
api.expenses.payout_batch_rpc.create_expense_payout_batch (ported by purchasing.api.01).

The RPC books one payout verifikat, links the batch and marks the claims paid in one transaction, refuses non-writers,
and serializes concurrent callers so the same claims are never paid twice. Accounted's withUserContext is as_user. The
two cases that need transactions which really commit (the retry after a committed payout and the concurrent pair) run
on a scratch database of this module's own (api.tests.fixtures.scratch).
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.common.db.postgres import create_async_engine
from api.expenses.payout_batch_rpc import create_expense_payout_batch
from api.tests.fixtures.pg import as_user, insert_cash_account, insert_company_member, insert_transaction, insert_user, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

_IDS = bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=True)))


async def seed_chart(session: AsyncSession, company_id: UUID, user_id: UUID) -> None:
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_active)
      VALUES (:u, :c, '1930', 'Företagskonto', 1, 'asset', 'debit', true),
             (:u, :c, '2893', 'Skuld till aktieägare', 2, 'liability', 'credit', true)
    """),
    {"u": user_id, "c": company_id},
  )


async def insert_claim(
  session: AsyncSession, company_id: UUID, user_id: UUID, amount_sek: Decimal | int, *, claimant_name: str = "Ägare", liability: str = "2893"
) -> UUID:
  claim_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO expense_claims
        (id, company_id, user_id, claimant_name, description, expense_date, amount_sek, vat_sek, expense_account, liability_account, status)
      VALUES (:id, :c, :u, :name, 'Kvitto', DATE '2026-08-25', :amount, 0, '5410', :liability, 'registered')
    """),
    {"id": claim_id, "c": company_id, "u": user_id, "name": claimant_name, "amount": Decimal(amount_sek), "liability": liability},
  )
  return claim_id


async def call_rpc(
  session: AsyncSession, company_id: UUID, claim_ids: list[UUID], *, payout_date: str = "2026-08-31", cash: str = "1930", transaction_id: UUID | None = None
) -> dict[str, Any]:
  return await create_expense_payout_batch(
    session, company_id, [str(i) for i in claim_ids], payout_date, cash, None, None, str(transaction_id) if transaction_id is not None else None
  )


async def as_member(session: AsyncSession, user_id: UUID, company_id: UUID, claim_ids: list[UUID], **kwargs: Any) -> dict[str, Any]:
  async with as_user(session, user_id, company_id):
    return await call_rpc(session, company_id, claim_ids, **kwargs)


async def payout_state(session: AsyncSession, company_id: UUID, claim_ids: list[UUID]) -> dict[str, Any]:
  claims = (
    await session.execute(
      text("SELECT status, payout_batch_id FROM expense_claims WHERE id = ANY(:ids) ORDER BY id").bindparams(_IDS),
      {"ids": claim_ids},
    )
  ).all()
  batches = (await session.execute(text("SELECT count(*) FROM expense_payout_batches WHERE company_id = :c"), {"c": company_id})).scalar_one()
  posted = (
    await session.execute(
      text("SELECT count(*) FROM journal_entries WHERE company_id = :c AND source_type = 'expense_payout' AND status = 'posted'"), {"c": company_id}
    )
  ).scalar_one()
  return {"claims": [(r.status, r.payout_batch_id) for r in claims], "batches": batches, "posted_payouts": posted}


class TestCreateExpensePayoutBatch:
  async def test_books_one_payout_verifikat_links_the_batch_and_marks_the_claims_paid(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await seed_chart(session, s.company_id, s.user_id)
    a = await insert_claim(session, s.company_id, s.user_id, 500)
    b = await insert_claim(session, s.company_id, s.user_id, Decimal("250.5"))

    r = await as_member(session, s.user_id, s.company_id, [a, b])
    assert r["ok"] is True
    assert r["total_sek"] == Decimal("750.5")
    assert r["claim_count"] == 2
    assert r["voucher_number"] >= 1

    je = (
      (
        await session.execute(
          text("SELECT status, voucher_number, source_type, source_id::text AS source_id, entry_date::text AS entry_date FROM journal_entries WHERE id = :id"),
          {"id": r["journal_entry_id"]},
        )
      )
      .mappings()
      .one()
    )
    assert dict(je) == {
      "status": "posted",
      "voucher_number": r["voucher_number"],
      "source_type": "expense_payout",
      "source_id": r["batch_id"],
      "entry_date": "2026-08-31",
    }

    lines = (
      await session.execute(
        text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :id ORDER BY account_number"),
        {"id": r["journal_entry_id"]},
      )
    ).all()
    assert [tuple(line) for line in lines] == [("1930", 0, Decimal("750.5")), ("2893", Decimal("750.5"), 0)]

    batch = (
      await session.execute(
        text("SELECT journal_entry_id::text, total_sek::text, claimant_name FROM expense_payout_batches WHERE id = :id"), {"id": r["batch_id"]}
      )
    ).one()
    assert tuple(batch) == (r["journal_entry_id"], "750.50", "Ägare")

    state = await payout_state(session, s.company_id, [a, b])
    assert state["claims"] == [("paid", UUID(r["batch_id"])), ("paid", UUID(r["batch_id"]))]

  async def test_refuses_viewers_and_non_members_without_touching_the_ledger(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await seed_chart(session, s.company_id, s.user_id)
    a = await insert_claim(session, s.company_id, s.user_id, 100)
    viewer = await insert_user(session)
    await insert_company_member(session, s.company_id, viewer, "viewer")
    stranger = await insert_user(session)

    for uid in (viewer, stranger):
      r = await as_member(session, uid, s.company_id, [a])
      assert (r["ok"], r["code"]) == (False, "FORBIDDEN")

    assert await payout_state(session, s.company_id, [a]) == {"claims": [("registered", None)], "batches": 0, "posted_payouts": 0}

  async def test_refuses_mixed_claimants_unknown_ids_and_an_off_chart_cash_account(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await seed_chart(session, s.company_id, s.user_id)
    owner = await insert_claim(session, s.company_id, s.user_id, 100)
    other = await insert_claim(session, s.company_id, s.user_id, 100, claimant_name="Anna Anställd")

    assert (await as_member(session, s.user_id, s.company_id, [owner, other]))["code"] == "MIXED_CLAIMANTS"
    assert (await as_member(session, s.user_id, s.company_id, [owner, uuid4()]))["code"] == "CLAIMS_NOT_FOUND"
    assert (await as_member(session, s.user_id, s.company_id, [owner], cash="1940"))["code"] == "ACCOUNT_NOT_IN_CHART"
    assert (await as_member(session, s.user_id, s.company_id, [owner], payout_date="2027-03-01"))["code"] == "FISCAL_PERIOD_NOT_FOUND"

    state = await payout_state(session, s.company_id, [owner, other])
    assert (state["batches"], state["posted_payouts"]) == (0, 0)

  async def test_books_the_payout_from_an_unbooked_bank_outflow_and_links_the_row(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await seed_chart(session, s.company_id, s.user_id)
    c1 = await insert_claim(session, s.company_id, s.user_id, 1196)
    c2 = await insert_claim(session, s.company_id, s.user_id, 400)
    cash_account_id = await insert_cash_account(session, s.company_id, "1930")
    tx_id = await insert_transaction(
      session, s.company_id, s.user_id, amount=-1596, transaction_date=date(2026, 8, 31), description="Överföring Ägare", cash_account_id=cash_account_id
    )

    result = await as_member(session, s.user_id, s.company_id, [c1, c2], transaction_id=tx_id)
    assert result["ok"] is True
    assert result["transaction_id"] == str(tx_id)

    tx = (
      await session.execute(text("SELECT journal_entry_id::text, is_business, reconciliation_method FROM transactions WHERE id = :id"), {"id": tx_id})
    ).one()
    assert tuple(tx) == (result["journal_entry_id"], True, "manual")
    state = await payout_state(session, s.company_id, [c1, c2])
    assert [status for status, _ in state["claims"]] == ["paid", "paid"]
    assert (await session.execute(text("SELECT public.is_transaction_booked(:id)"), {"id": tx_id})).scalar_one() is True

  async def test_refuses_a_bank_row_whose_amount_differs_or_that_is_already_booked(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await seed_chart(session, s.company_id, s.user_id)
    c1 = await insert_claim(session, s.company_id, s.user_id, 1240)
    cash_account_id = await insert_cash_account(session, s.company_id, "1930")
    wrong_amount = await insert_transaction(session, s.company_id, s.user_id, amount=-1200, cash_account_id=cash_account_id)

    assert (await as_member(session, s.user_id, s.company_id, [c1], transaction_id=wrong_amount))["code"] == "TX_AMOUNT_MISMATCH"

    inflow = await insert_transaction(session, s.company_id, s.user_id, amount=1240, cash_account_id=cash_account_id)
    assert (await as_member(session, s.user_id, s.company_id, [c1], transaction_id=inflow))["code"] == "TX_AMOUNT_MISMATCH"

    # Book the right row once, then try to book it again with a fresh claim: the row check sees it as booked.
    right = await insert_transaction(session, s.company_id, s.user_id, amount=-1240, cash_account_id=cash_account_id)
    assert (await as_member(session, s.user_id, s.company_id, [c1], transaction_id=right))["ok"] is True
    c2 = await insert_claim(session, s.company_id, s.user_id, 1240)
    assert (await as_member(session, s.user_id, s.company_id, [c2], transaction_id=right))["code"] == "TX_ALREADY_BOOKED"

    count = (
      await session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c AND source_type = 'expense_payout'"), {"c": s.company_id})
    ).scalar_one()
    assert count == 1
    assert (await payout_state(session, s.company_id, [c2]))["claims"] == [("registered", None)]

  async def test_books_an_enskild_firma_owner_payout_as_eget_uttag_on_2013_never_2018(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await seed_chart(session, s.company_id, s.user_id)
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_active)
        VALUES (:u, :c, '2018', 'Övriga egna insättningar', 2, 'equity', 'credit', true),
               (:u, :c, '2013', 'Övriga egna uttag', 2, 'equity', 'debit', true)
      """),
      {"u": s.user_id, "c": s.company_id},
    )
    c1 = await insert_claim(session, s.company_id, s.user_id, 640, liability="2018")
    result = await as_member(session, s.user_id, s.company_id, [c1])
    assert result["ok"] is True
    lines = (
      await session.execute(
        text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :id ORDER BY sort_order"),
        {"id": result["journal_entry_id"]},
      )
    ).all()
    assert [tuple(line) for line in lines] == [("2013", 640, 0), ("1930", 0, 640)]

  async def test_refuses_a_claim_scheduled_on_a_payslip_line_without_touching_the_ledger(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await seed_chart(session, s.company_id, s.user_id)
    employee_id = (
      await session.execute(
        text("""
          INSERT INTO employees
            (company_id, user_id, first_name, last_name, personnummer, personnummer_last4, employment_type, employment_start, employment_degree, salary_type)
          VALUES (:c, :u, 'Anna', 'Anställd', '199001015678', '5678', 'employee', '2026-01-01', 100, 'monthly')
          RETURNING id
        """),
        {"c": s.company_id, "u": s.user_id},
      )
    ).scalar_one()
    claim = await insert_claim(session, s.company_id, s.user_id, 300, claimant_name="Anna Anställd", liability="2820")
    await session.execute(text("UPDATE expense_claims SET employee_id = :e WHERE id = :id"), {"e": employee_id, "id": claim})
    run_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO salary_runs (id, company_id, user_id, period_year, period_month, payment_date, status)
        VALUES (:id, :c, :u, 2026, 6, '2026-06-25', 'draft')
      """),
      {"id": run_id, "c": s.company_id, "u": s.user_id},
    )
    sre = (
      await session.execute(
        text("""
          INSERT INTO salary_run_employees (salary_run_id, employee_id, company_id, employment_degree, monthly_salary, salary_type)
          VALUES (:r, :e, :c, 100, 30000, 'monthly') RETURNING id
        """),
        {"r": run_id, "e": employee_id, "c": s.company_id},
      )
    ).scalar_one()
    await session.execute(
      text("""
        INSERT INTO salary_line_items
          (salary_run_employee_id, company_id, item_type, description, amount, is_taxable, is_avgift_basis, is_vacation_basis, account_number,
           source_expense_claim_id)
        VALUES (:sre, :c, 'expense_reimbursement', 'Utlägg: Kvitto', 300, false, false, false, '2820', :claim)
      """),
      {"sre": sre, "c": s.company_id, "claim": claim},
    )

    r = await as_member(session, s.user_id, s.company_id, [claim])
    assert (r["ok"], r["code"]) == (False, "ON_PAYSLIP")
    assert r["details"] == {"claim_id": str(claim), "salary_run_id": str(run_id), "salary_run_status": "draft", "period": "2026-06"}
    assert await payout_state(session, s.company_id, [claim]) == {"claims": [("registered", None)], "batches": 0, "posted_payouts": 0}


# ── Two connections that really commit ────────────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "expense_payout_batch_rpc") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  engine = create_async_engine(dsn=scratch_url, application_name="test_expense_payout_batch_rpc", pool_size=4, pool_recycle=-1)
  try:
    yield engine
  finally:
    await engine.dispose()


async def seeded_claims(engine: AsyncEngine, *amounts: int) -> tuple[UUID, UUID, list[UUID]]:
  async with AsyncSession(engine, expire_on_commit=False) as seed:
    s = await seed_company(seed)
    await seed_chart(seed, s.company_id, s.user_id)
    claims = [await insert_claim(seed, s.company_id, s.user_id, amount) for amount in amounts]
    await seed.commit()
  return s.user_id, s.company_id, claims


async def committed_call(engine: AsyncEngine, user_id: UUID, company_id: UUID, claim_ids: list[UUID]) -> dict[str, Any]:
  async with AsyncSession(engine, expire_on_commit=False) as s:
    result = await as_member(s, user_id, company_id, claim_ids)
    await s.commit()
  return result


class TestCommittedPayouts:
  async def test_refuses_a_retry_once_the_claims_are_paid_leaving_a_single_transfer(self, scratch_engine: AsyncEngine) -> None:
    user_id, company_id, [a] = await seeded_claims(scratch_engine, 100)

    assert (await committed_call(scratch_engine, user_id, company_id, [a]))["ok"] is True
    second = await committed_call(scratch_engine, user_id, company_id, [a])
    assert (second["ok"], second["code"]) == (False, "ALREADY_PAID")

    async with AsyncSession(scratch_engine) as check:
      state = await payout_state(check, company_id, [a])
    assert (state["batches"], state["posted_payouts"]) == (1, 1)

  async def test_serializes_concurrent_payouts_of_the_same_claims_the_loser_gets_already_paid(self, scratch_engine: AsyncEngine) -> None:
    user_id, company_id, [a, b] = await seeded_claims(scratch_engine, 100, 200)

    async with AsyncSession(scratch_engine, expire_on_commit=False) as c1, AsyncSession(scratch_engine, expire_on_commit=False) as c2:
      # Session 1 books the payout but does not commit yet: it holds the locks.
      r1 = await as_member(c1, user_id, company_id, [a, b])
      assert r1["ok"] is True

      # Session 2 issues the identical request and waits on session 1.
      await c2.execute(text("SET LOCAL statement_timeout = '10s'"))
      pending = asyncio.create_task(as_member(c2, user_id, company_id, [b, a]))
      await asyncio.sleep(0.3)
      assert not pending.done()

      await c1.commit()
      r2 = await pending
      assert (r2["ok"], r2["code"]) == (False, "ALREADY_PAID")
      await c2.rollback()

    async with AsyncSession(scratch_engine) as check:
      state = await payout_state(check, company_id, [a, b])
    assert (state["batches"], state["posted_payouts"]) == (1, 1)
    assert [status for status, _ in state["claims"]] == ["paid", "paid"]
