"""Port of tests/pg/owner-tax.pg.test.ts (20261030040000_bolaget_owner_tax.sql and the VALIDATE in 20261030040100): the
owner tax tables stay with their company, a viewer only reads, the owner loan register's shape constraints hold (the
account on the right side, a security only given, a related person named, a repayment dated), a loan is never deleted and
who registered it never changes, one set of K10 figures per owner and year from 2026, one interest row per loan and year,
field 570 is unique per year, the staged owner tax types are accepted, and no owner tax table has a column for a
personnummer.

RLS is tenancy's company_scope for reads and the kept writer-role trigger for writes (PLAN 4.2).
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.platform import K10OwnerInput, Ku20SpecificationNumber, OwnerLoan, OwnerLoanInterest
from api.tests.fixtures.pg import Seeded, insert_company_member, insert_user, refused, scalar, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INSERT_LOAN = """
  INSERT INTO owner_loans (company_id, party_id, direction, account, principal, outstanding, start_date)
  VALUES (:c, :p, 'borrows', '2893', 1, 1, '2026-01-01')
"""


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await session.execute(text(sql), params)


async def refuses(session: AsyncSession, sqlstate: str, sql: str, **params: Any) -> None:
  async with refused(session) as refusal:
    await run(session, sql, **params)
  assert refusal.sqlstate == sqlstate, refusal.message


async def party(session: AsyncSession, company: Seeded, name: str) -> UUID:
  party_id = uuid4()
  await run(
    session,
    "INSERT INTO parties (id, company_id, user_id, display_name, kind, origin) VALUES (:id, :c, :u, :name, 'person', 'bolaget')",
    id=party_id,
    c=company.company_id,
    u=company.user_id,
    name=name,
  )
  return party_id


LOAN = """
  INSERT INTO owner_loans (company_id, party_id, direction, account, principal, outstanding, start_date, created_by)
  VALUES (:c, :p, :direction, :account, 200000, :outstanding, :start, :u) RETURNING id
"""


def loan_row(company: Seeded, party_id: UUID, **over: Any) -> dict[str, Any]:
  row = {"direction": "borrows", "account": "2893", "outstanding": 200000, "start": date(2026, 3, 1)}
  return {"c": company.company_id, "p": party_id, "u": company.user_id, **row, **over}


async def loan(session: AsyncSession, company: Seeded, party_id: UUID) -> UUID:
  return await scalar(session, LOAN, **loan_row(company, party_id))


async def viewer_of(session: AsyncSession, company: Seeded) -> UUID:
  viewer = await insert_user(session)
  await insert_company_member(session, company.company_id, viewer, "viewer")
  return viewer


class TestOwnerTaxTablesAccess:
  async def test_shows_a_company_only_its_own_loans_lets_a_member_write_and_a_viewer_only_read(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    anna = await party(session, a, "Anna Lån")
    loan_id = await loan(session, a, anna)
    viewer = await viewer_of(session, a)

    async def seen(user_id: UUID, company_id: UUID) -> list[UUID]:
      async with company_scope(session, user_id, company_id):
        return list((await session.execute(select(OwnerLoan.id).where(OwnerLoan.id == loan_id))).scalars())

    assert await seen(b.user_id, b.company_id) == []
    assert await seen(b.user_id, a.company_id) == []
    assert await seen(a.user_id, a.company_id) == [loan_id]
    assert await seen(viewer, a.company_id) == [loan_id]

    for user_id in (b.user_id, viewer):
      async with company_scope(session, user_id, a.company_id):
        await refuses(session, "42501", INSERT_LOAN, c=a.company_id, p=anna)
    async with company_scope(session, a.user_id, a.company_id):
      await run(session, INSERT_LOAN, c=a.company_id, p=anna)
    assert await scalar(session, "SELECT count(*) FROM owner_loans WHERE company_id = :c", c=a.company_id) == 2

  async def test_keeps_the_k10_figures_the_interest_and_the_ku20_numbers_to_their_company_too(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    anna = await party(session, a, "Anna K10")
    loan_id = await loan(session, a, anna)
    c = a.company_id
    await run(session, "INSERT INTO k10_owner_inputs (company_id, party_id, income_year, saved_dividend_space) VALUES (:c, :p, 2026, 100000)", c=c, p=anna)
    await run(
      session,
      "INSERT INTO owner_loan_interest (company_id, owner_loan_id, income_year, interest_amount, tax_withheld) VALUES (:c, :l, 2026, 8000, 2400)",
      c=c,
      l=loan_id,
    )
    await run(session, "INSERT INTO ku20_specification_numbers (company_id, income_year, party_id, specification_number) VALUES (:c, 2026, :p, 1)", c=c, p=anna)
    models: tuple[Any, ...] = (K10OwnerInput, OwnerLoanInterest, Ku20SpecificationNumber)
    for user_id, company_id, count in ((b.user_id, b.company_id, 0), (a.user_id, c, 1)):
      async with company_scope(session, user_id, company_id):
        for model in models:
          assert len((await session.execute(select(model.id))).all()) == count, model.__tablename__

    async with company_scope(session, await viewer_of(session, a), c):
      await refuses(session, "42501", "UPDATE k10_owner_inputs SET saved_dividend_space = 1 WHERE party_id = :p", p=anna)


class TestOwnerLoansShapeAndHistory:
  async def test_refuses_an_account_on_the_wrong_side_a_security_the_company_takes_and_a_related_person_without_the_insider(
    self, session: AsyncSession
  ) -> None:
    a = await seed_company(session)
    anna = await party(session, a, "Anna Form")
    for wrong in ({"direction": "lends"}, {"account": "1685"}, {"account": "1930"}, {"outstanding": 300000}):
      await refuses(session, "23514", LOAN, **loan_row(a, anna, **wrong))
    security = """INSERT INTO owner_loans (company_id, party_id, kind, direction, principal, outstanding, start_date)
                  VALUES (:c, :p, 'security', :direction, 50000, 50000, '2026-01-01')"""
    await refuses(session, "23514", security, c=a.company_id, p=anna, direction="borrows")
    await refuses(
      session,
      "23514",
      """INSERT INTO owner_loans (company_id, party_id, direction, account, relation, principal, outstanding, start_date)
         VALUES (:c, :p, 'lends', '1685', 'related_person', 1, 1, '2026-01-01')""",
      c=a.company_id,
      p=anna,
    )
    # A security needs no account; a loan does.
    await run(session, security, c=a.company_id, p=anna, direction="lends")
    await refuses(session, "23514", LOAN, **loan_row(a, anna, account=None))

  async def test_names_a_party_and_a_related_insider_of_the_same_company_only(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    await refuses(session, "23503", LOAN, **loan_row(a, await party(session, b, "Annan Bolag")))
    anna, spouse = await party(session, a, "Anna Insider"), await party(session, a, "Make Insider")
    related = """INSERT INTO owner_loans (company_id, party_id, direction, account, relation, related_to_party_id, relation_detail,
                                          principal, outstanding, start_date)
                 VALUES (:c, :p, 'lends', '1685', 'related_person', :insider, :detail, 1, 1, '2026-01-01')"""
    await run(session, related, c=a.company_id, p=spouse, insider=anna, detail="make")
    await refuses(session, "23514", related, c=a.company_id, p=spouse, insider=spouse, detail=None)

  async def test_dates_a_repayment_never_deletes_a_loan_and_never_rewrites_who_registered_it(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    loan_id = await loan(session, a, await party(session, a, "Anna Historik"))
    await refuses(session, "23514", "UPDATE owner_loans SET status = 'repaid' WHERE id = :id", id=loan_id)
    repaid = "UPDATE owner_loans SET status = 'repaid', repaid_on = :on, outstanding = 0 WHERE id = :id"
    await refuses(session, "23514", repaid, id=loan_id, on=date(2026, 1, 1))
    await run(session, repaid, id=loan_id, on=date(2026, 11, 30))
    for statement, params in (
      ("DELETE FROM owner_loans WHERE id = :id", {}),
      ("UPDATE owner_loans SET created_by = NULL WHERE id = :id", {}),
      ("UPDATE owner_loans SET company_id = :b WHERE id = :id", {"b": b.company_id}),
    ):
      async with refused(session, "OWNER_LOAN_APPEND_ONLY"):
        await run(session, statement, id=loan_id, **params)


class TestK10FiguresInterestAndKu20Numbers:
  async def test_holds_one_set_of_k10_figures_per_owner_and_year_from_2026_never_negative(self, session: AsyncSession) -> None:
    b = await seed_company(session)
    ids = {"c": b.company_id, "p": await party(session, b, "Anna Unik")}
    insert = "INSERT INTO k10_owner_inputs (company_id, party_id, income_year, saved_dividend_space) VALUES (:c, :p, :year, :space)"
    await run(session, insert, **ids, year=2026, space=0)
    await refuses(session, "23505", insert, **ids, year=2026, space=0)
    await refuses(session, "23514", insert, **ids, year=2025, space=0)
    await refuses(session, "23514", insert, **ids, year=2027, space=-1)

  async def test_holds_one_interest_row_per_loan_and_year_with_tax_no_larger_than_the_interest_on_the_loans_company(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    loan_id = await loan(session, b, await party(session, b, "Anna Ränta"))
    insert = """INSERT INTO owner_loan_interest (company_id, owner_loan_id, income_year, interest_amount, tax_withheld)
                VALUES (:c, :l, :year, :interest, :tax)"""
    await run(session, insert, c=b.company_id, l=loan_id, year=2026, interest=8000, tax=0)
    await refuses(session, "23505", insert, c=b.company_id, l=loan_id, year=2026, interest=1, tax=0)
    await refuses(session, "23514", insert, c=b.company_id, l=loan_id, year=2025, interest=100, tax=200)
    await refuses(session, "23503", insert, c=a.company_id, l=loan_id, year=2024, interest=1, tax=0)

  async def test_holds_one_ku20_specification_number_per_recipient_and_year_unique_per_year(self, session: AsyncSession) -> None:
    b = await seed_company(session)
    anna, bo = await party(session, b, "Anna KU20"), await party(session, b, "Bo KU20")
    insert = "INSERT INTO ku20_specification_numbers (company_id, income_year, party_id, specification_number) VALUES (:c, 2026, :p, :n)"
    await run(session, insert, c=b.company_id, p=anna, n=1)
    await refuses(session, "23505", insert, c=b.company_id, p=bo, n=1)
    await refuses(session, "23505", insert, c=b.company_id, p=anna, n=2)
    await refuses(session, "23514", insert, c=b.company_id, p=bo, n=0)

  async def test_has_no_column_for_a_personnummer_in_any_owner_tax_table(self, session: AsyncSession) -> None:
    columns = await session.execute(
      text("""
        SELECT table_name, column_name FROM information_schema.columns
         WHERE table_schema = 'public' AND table_name IN ('k10_owner_inputs', 'owner_loans', 'owner_loan_interest', 'ku20_specification_numbers')
      """)
    )
    found = columns.all()
    assert {table for table, _ in found} == {"k10_owner_inputs", "owner_loans", "owner_loan_interest", "ku20_specification_numbers"}
    assert [row for row in found if "personnummer" in row[1].lower() or "personal_number" in row[1].lower()] == []


class TestChecksExpandedByTheMigration:
  async def test_accepts_the_owner_tax_pending_operation_types(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    insert = "INSERT INTO pending_operations (user_id, company_id, operation_type, title) VALUES (:u, :c, :type, 'test')"
    for operation_type in ("set_k10_owner_inputs", "create_owner_loan", "update_owner_loan", "set_owner_loan_interest"):
      await run(session, insert, u=a.user_id, c=a.company_id, type=operation_type)
    await refuses(session, "23514", insert, u=a.user_id, c=a.company_id, type="no_such_type")
