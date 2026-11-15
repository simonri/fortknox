"""Port of tests/pg/utlagg-via-lon.pg.test.ts: migrations 20260906210300_utlagg_via_lon (+ 20260906210301).

- run: the four salary_line_items.source_expense_claim_id cases (the expense_reimbursement item type, one payslip
  line per claim, the tenant-scoped composite FK, ON DELETE RESTRICT on booked and draft runs).
- needs_stub: the four settle_expense_claims_via_salary_run cases. The RPC is purchasing's python_service, so they
  call api.expenses.service.settle_expense_claims_via_salary_run with every expected value kept. Accounted's asUser
  (a committed transaction, so a retry sees the first call) and withUserContext both become as_user: the test is one
  transaction, so the retry sees the first call's writes anyway.
"""

import itertools
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.expenses.service import settle_expense_claims_via_salary_run
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_company_member, insert_posted_journal_entry, insert_user, refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SETTLE_STUB = pytest.mark.needs_stub("api.expenses.service.settle_expense_claims_via_salary_run")

_personnummer = itertools.count(1000)


async def insert_employee(session: AsyncSession, company_id: UUID, user_id: UUID, first: str = "Anna") -> UUID:
  # Accounted drew a random 4-digit suffix; a counter cannot collide on (company_id, personnummer).
  return (
    await session.execute(
      text("""
        INSERT INTO employees
          (company_id, user_id, first_name, last_name, personnummer, personnummer_last4,
           employment_type, employment_start, employment_degree, salary_type)
        VALUES (:c, :u, :first, 'Anställd', :pnr, '1234', 'employee', '2026-01-01', 100, 'monthly')
        RETURNING id
      """),
      {"c": company_id, "u": user_id, "first": first, "pnr": f"19900101{next(_personnummer) % 9000 + 1000}"},
    )
  ).scalar_one()


async def insert_claim(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  employee_id: UUID | None,
  amount_sek: Decimal,
  *,
  liability: str = "2820",
  claimant: str = "Anna Anställd",
) -> UUID:
  claim_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO expense_claims
        (id, company_id, user_id, employee_id, claimant_name, description, expense_date,
         amount_sek, vat_sek, expense_account, liability_account, status)
      VALUES (:id, :c, :u, :e, :claimant, 'Kabel', '2026-06-10', :amount, 0, '5410', :liability, 'registered')
    """),
    {"id": claim_id, "c": company_id, "u": user_id, "e": employee_id, "claimant": claimant, "amount": amount_sek, "liability": liability},
  )
  return claim_id


async def insert_run(session: AsyncSession, company_id: UUID, user_id: UUID, status: str = "draft", month: int = 6) -> UUID:
  """One run per period and company (idx_salary_runs_period_unique): pass a month for a second run."""
  run_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO salary_runs (id, company_id, user_id, period_year, period_month, payment_date, status)
      VALUES (:id, :c, :u, 2026, :m, :pd, :status)
    """),
    {"id": run_id, "c": company_id, "u": user_id, "m": month, "pd": date(2026, month, 25), "status": status},
  )
  return run_id


async def insert_sre(session: AsyncSession, run_id: UUID, employee_id: UUID, company_id: UUID) -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO salary_run_employees
          (salary_run_id, employee_id, company_id, employment_degree, monthly_salary, salary_type)
        VALUES (:r, :e, :c, 100, 30000, 'monthly')
        RETURNING id
      """),
      {"r": run_id, "e": employee_id, "c": company_id},
    )
  ).scalar_one()


async def insert_line(
  session: AsyncSession,
  sre_id: UUID,
  company_id: UUID,
  *,
  amount: Decimal,
  claim_id: UUID | None = None,
  item_type: str = "expense_reimbursement",
  account: str = "2820",
) -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO salary_line_items
          (salary_run_employee_id, company_id, item_type, description, amount,
           is_taxable, is_avgift_basis, is_vacation_basis, account_number, source_expense_claim_id)
        VALUES (:sre, :c, :type, 'Utlägg: Kabel', :amount, false, false, false, :account, :claim)
        RETURNING id
      """),
      {"sre": sre_id, "c": company_id, "type": item_type, "amount": amount, "account": account, "claim": claim_id},
    )
  ).scalar_one()


async def book_run(session: AsyncSession, seeded: Seeded, run_id: UUID, amount: Decimal) -> UUID:
  """Post the salary verifikat (2820 D / 1930 K) and flip the run to booked."""
  entry_id = await insert_posted_journal_entry(
    session,
    seeded,
    voucher_number=1,
    entry_date=date(2026, 6, 25),
    description="Lön 2026-06",
    voucher_series="L",
    source_type="salary_payment",
    source_id=run_id,
    lines=[Line("2820", debit_amount=amount), Line("1930", credit_amount=amount)],
  )
  await session.execute(text("UPDATE salary_runs SET status = 'booked', salary_entry_id = :je WHERE id = :id"), {"id": run_id, "je": entry_id})
  return entry_id


async def settle(session: AsyncSession, user_id: UUID, company_id: UUID, run_id: UUID) -> dict[str, Any]:
  async with as_user(session, user_id, company_id):
    return await settle_expense_claims_via_salary_run(session, company_id, run_id)


async def claim_state(session: AsyncSession, claim_ids: list[UUID]) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("SELECT id, status, payout_batch_id FROM expense_claims WHERE id = ANY(:ids) ORDER BY id"),
    {"ids": claim_ids},
  )
  return [dict(r) for r in rows.mappings()]


async def ledger_counts(session: AsyncSession, company_id: UUID) -> dict[str, int]:
  row = (
    await session.execute(
      text("""
        SELECT
          (SELECT count(*) FROM expense_payout_batches WHERE company_id = :c) AS batches,
          (SELECT count(*) FROM journal_entries WHERE company_id = :c AND source_type = 'expense_payout') AS payouts
      """),
      {"c": company_id},
    )
  ).one()
  return {"batches": row.batches, "payouts": row.payouts}


async def row_count(session: AsyncSession, table: str, row_id: UUID) -> int:
  return (await session.execute(text(f"SELECT count(*) FROM {table} WHERE id = :id"), {"id": row_id})).scalar_one()


class TestSourceExpenseClaimId:
  async def test_accepts_expense_reimbursement_lines_and_keeps_a_claim_on_one_payslip_line_at_a_time(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    employee_id = await insert_employee(session, s.company_id, s.user_id)
    claim_id = await insert_claim(session, s.company_id, s.user_id, employee_id, Decimal("250.5"))
    run_a = await insert_run(session, s.company_id, s.user_id)
    run_b = await insert_run(session, s.company_id, s.user_id, "draft", 7)
    sre_a = await insert_sre(session, run_a, employee_id, s.company_id)
    sre_b = await insert_sre(session, run_b, employee_id, s.company_id)

    await insert_line(session, sre_a, s.company_id, claim_id=claim_id, amount=Decimal("250.5"))
    async with refused(session) as refusal:
      await insert_line(session, sre_b, s.company_id, claim_id=claim_id, amount=Decimal("250.5"))
    assert refusal.sqlstate == "23505"
    # The unlinked form of the type is still fine (a manual tax-free line).
    assert await insert_line(session, sre_b, s.company_id, amount=Decimal(100))

  async def test_binds_the_link_to_the_lines_own_company_composite_fk(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    employee_a = await insert_employee(session, a.company_id, a.user_id)
    employee_b = await insert_employee(session, b.company_id, b.user_id)
    foreign_claim = await insert_claim(session, b.company_id, b.user_id, employee_b, Decimal(100))
    run_a = await insert_run(session, a.company_id, a.user_id)
    sre_a = await insert_sre(session, run_a, employee_a, a.company_id)

    async with refused(session) as refusal:
      await insert_line(session, sre_a, a.company_id, claim_id=foreign_claim, amount=Decimal(100))
    assert refusal.sqlstate == "23503"

  async def test_refuses_to_delete_a_claim_that_a_booked_runs_payslip_line_references(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    employee_id = await insert_employee(session, s.company_id, s.user_id)
    claim_id = await insert_claim(session, s.company_id, s.user_id, employee_id, Decimal(100))
    run_id = await insert_run(session, s.company_id, s.user_id, "paid")
    sre_id = await insert_sre(session, run_id, employee_id, s.company_id)
    line_id = await insert_line(session, sre_id, s.company_id, claim_id=claim_id, amount=Decimal(100))
    await book_run(session, s, run_id, Decimal(100))

    # No service in front: the FK alone must hold, or a script could pull the line from under the verifikat.
    async with refused(session) as refusal:
      await session.execute(text("DELETE FROM expense_claims WHERE id = :id"), {"id": claim_id})
    assert refusal.sqlstate == "23503"
    assert await row_count(session, "salary_line_items", line_id) == 1

  async def test_refuses_the_delete_on_a_draft_run_too_the_app_path_removes_the_line_first(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    employee_id = await insert_employee(session, s.company_id, s.user_id)
    claim_id = await insert_claim(session, s.company_id, s.user_id, employee_id, Decimal(100))
    run_id = await insert_run(session, s.company_id, s.user_id)
    sre_id = await insert_sre(session, run_id, employee_id, s.company_id)
    line_id = await insert_line(session, sre_id, s.company_id, claim_id=claim_id, amount=Decimal(100))

    async with refused(session) as refusal:
      await session.execute(text("DELETE FROM expense_claims WHERE id = :id"), {"id": claim_id})
    assert refusal.sqlstate == "23503"

    # deleteExpenseClaim's draft order: line, then (storno, then) claim.
    await session.execute(text("DELETE FROM salary_line_items WHERE id = :id AND company_id = :c"), {"id": line_id, "c": s.company_id})
    await session.execute(text("DELETE FROM expense_claims WHERE id = :id"), {"id": claim_id})
    assert await row_count(session, "expense_claims", claim_id) == 0


@SETTLE_STUB
class TestSettleExpenseClaimsViaSalaryRun:
  async def test_marks_the_claims_paid_with_one_batch_per_person_pointing_at_the_salary_verifikat(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    anna = await insert_employee(session, s.company_id, s.user_id, "Anna")
    bo = await insert_employee(session, s.company_id, s.user_id, "Bo")
    a1 = await insert_claim(session, s.company_id, s.user_id, anna, Decimal("250.5"))
    a2 = await insert_claim(session, s.company_id, s.user_id, anna, Decimal(1196))
    b1 = await insert_claim(session, s.company_id, s.user_id, bo, Decimal(80), claimant="Bo Anställd")
    run_id = await insert_run(session, s.company_id, s.user_id, "paid")
    sre_anna = await insert_sre(session, run_id, anna, s.company_id)
    sre_bo = await insert_sre(session, run_id, bo, s.company_id)
    await insert_line(session, sre_anna, s.company_id, claim_id=a1, amount=Decimal("250.5"))
    await insert_line(session, sre_anna, s.company_id, claim_id=a2, amount=Decimal(1196))
    await insert_line(session, sre_bo, s.company_id, claim_id=b1, amount=Decimal(80))
    je_id = await book_run(session, s, run_id, Decimal("1526.5"))

    r = await settle(session, s.user_id, s.company_id, run_id)

    assert r["ok"] is True
    assert r["claim_count"] == 3
    assert r["already_settled"] == 0
    assert Decimal(str(r["total_sek"])) == Decimal("1526.5")
    assert str(r["journal_entry_id"]) == str(je_id)
    assert len(r["batches"]) == 2

    batches = [
      dict(row)
      for row in (
        await session.execute(
          text("""
            SELECT b.employee_id, b.claimant_name, b.payout_date::text AS payout_date, b.cash_account, b.liability_account,
                   b.total_sek::text AS total_sek, b.journal_entry_id, b.notes
              FROM expense_payout_batches b WHERE b.company_id = :c ORDER BY b.total_sek
          """),
          {"c": s.company_id},
        )
      ).mappings()
    ]
    assert batches == [
      {
        "employee_id": bo,
        "claimant_name": "Bo Anställd",
        "payout_date": "2026-06-25",
        "cash_account": "1930",
        "liability_account": "2820",
        "total_sek": "80.00",
        "journal_entry_id": je_id,
        "notes": "Utbetalt via lön 2026-06",
      },
      {
        "employee_id": anna,
        "claimant_name": "Anna Anställd",
        "payout_date": "2026-06-25",
        "cash_account": "1930",
        "liability_account": "2820",
        "total_sek": "1446.50",
        "journal_entry_id": je_id,
        "notes": "Utbetalt via lön 2026-06",
      },
    ]

    claims = await claim_state(session, [a1, a2, b1])
    assert [c["status"] for c in claims] == ["paid", "paid", "paid"]
    anna_batch = batches[1]
    anna_claims = (
      await session.execute(
        text("""
          SELECT ec.payout_batch_id, b.id AS bid FROM expense_claims ec
            JOIN expense_payout_batches b ON b.id = ec.payout_batch_id
           WHERE ec.id = ANY(:ids) AND b.employee_id = :anna
        """),
        {"ids": [a1, a2], "anna": anna},
      )
    ).all()
    assert len(anna_claims) == 2
    assert anna_batch["employee_id"] == anna

    # The salary verifikat IS the payout: nothing else was posted.
    assert await ledger_counts(session, s.company_id) == {"batches": 2, "payouts": 0}

  async def test_is_idempotent_a_retry_counts_the_claims_as_already_settled_and_adds_no_batch(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    anna = await insert_employee(session, s.company_id, s.user_id)
    a1 = await insert_claim(session, s.company_id, s.user_id, anna, Decimal(100))
    run_id = await insert_run(session, s.company_id, s.user_id, "paid")
    sre = await insert_sre(session, run_id, anna, s.company_id)
    await insert_line(session, sre, s.company_id, claim_id=a1, amount=Decimal(100))
    await book_run(session, s, run_id, Decimal(100))

    first = await settle(session, s.user_id, s.company_id, run_id)
    assert (first["ok"], first["claim_count"], first["already_settled"]) == (True, 1, 0)
    second = await settle(session, s.user_id, s.company_id, run_id)
    assert (second["ok"], second["claim_count"], second["already_settled"]) == (True, 0, 1)
    assert second["batches"] == []
    assert await ledger_counts(session, s.company_id) == {"batches": 1, "payouts": 0}

  async def test_refuses_a_run_not_booked_a_claim_paid_elsewhere_a_drifted_amount_and_non_writers(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    anna = await insert_employee(session, s.company_id, s.user_id)
    a1 = await insert_claim(session, s.company_id, s.user_id, anna, Decimal(100))
    a2 = await insert_claim(session, s.company_id, s.user_id, anna, Decimal(200))
    run_id = await insert_run(session, s.company_id, s.user_id, "paid")
    sre = await insert_sre(session, run_id, anna, s.company_id)
    await insert_line(session, sre, s.company_id, claim_id=a1, amount=Decimal(100))
    line2 = await insert_line(session, sre, s.company_id, claim_id=a2, amount=Decimal(200))

    # Not booked yet: nothing to point the batch at.
    not_booked = await settle(session, s.user_id, s.company_id, run_id)
    assert not_booked["ok"] is False
    assert not_booked["code"] == "SALARY_RUN_NOT_BOOKED"
    assert not_booked["details"]["status"] == "paid"

    await book_run(session, s, run_id, Decimal(300))

    # Viewer and stranger: FORBIDDEN, ledger untouched.
    viewer = await insert_user(session)
    await insert_company_member(session, s.company_id, viewer, "viewer")
    stranger = await insert_user(session)
    for uid in (viewer, stranger):
      r = await settle(session, uid, s.company_id, run_id)
      assert (r["ok"], r["code"]) == (False, "FORBIDDEN")
    assert await ledger_counts(session, s.company_id) == {"batches": 0, "payouts": 0}

    # Amount drift between line and claim: refused before any write.
    await session.execute(text("UPDATE salary_line_items SET amount = 199 WHERE id = :id"), {"id": line2})
    drift = await settle(session, s.user_id, s.company_id, run_id)
    assert (drift["ok"], drift["code"]) == (False, "CLAIM_AMOUNT_MISMATCH")
    assert str(drift["details"]["claim_id"]) == str(a2)
    await session.execute(text("UPDATE salary_line_items SET amount = 200 WHERE id = :id"), {"id": line2})

    # a2 paid by some other batch in the meantime: the salary verifikat already carries its 2820 debit, so this is a
    # refusal, not a skip.
    other_batch = uuid4()
    await session.execute(
      text("""
        INSERT INTO expense_payout_batches
          (id, company_id, user_id, employee_id, claimant_name, payout_date, cash_account, liability_account, total_sek)
        VALUES (:id, :c, :u, :e, 'Anna Anställd', '2026-06-20', '1930', '2820', 200)
      """),
      {"id": other_batch, "c": s.company_id, "u": s.user_id, "e": anna},
    )
    await session.execute(text("UPDATE expense_claims SET status = 'paid', payout_batch_id = :b WHERE id = :id"), {"id": a2, "b": other_batch})
    not_open = await settle(session, s.user_id, s.company_id, run_id)
    assert (not_open["ok"], not_open["code"]) == (False, "CLAIM_NOT_OPEN")
    assert str(not_open["details"]["claim_id"]) == str(a2)
    assert await claim_state(session, [a1]) == [{"id": a1, "status": "registered", "payout_batch_id": None}]
    assert await ledger_counts(session, s.company_id) == {"batches": 1, "payouts": 0}

  async def test_settles_nothing_and_answers_ok_for_a_booked_run_without_utlagg_lines(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    anna = await insert_employee(session, s.company_id, s.user_id)
    run_id = await insert_run(session, s.company_id, s.user_id, "paid")
    await insert_sre(session, run_id, anna, s.company_id)
    await book_run(session, s, run_id, Decimal(100))

    r = await settle(session, s.user_id, s.company_id, run_id)
    assert (r["ok"], r["claim_count"], r["already_settled"]) == (True, 0, 0)
    assert r["batches"] == []
