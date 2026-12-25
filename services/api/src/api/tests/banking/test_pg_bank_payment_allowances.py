"""Port of tests/pg/bank-payment-allowances.pg.test.ts (6): the monthly cap on bank payments
(company_bank_payment_allowances) and the requests for more (bank_payment_allowance_requests).

Accounted held the rule in grants and RLS: a browser session reads its own company's rows and writes none. Fortknox has
no client database role (PLAN 4.1 step 4), so the reads are ORM reads in the company's scope, and "permission denied"
becomes two facts about the application: another company's row is refused in the scope, and no application code writes
an allowance at all, while a request is only written by the route's service (transactions/payments/allowance.py). The
anon reads have no counterpart. The shapes (defaults, CHECKs, the packs upsert) run as the server does."""

import re
from pathlib import Path
from uuid import UUID

import api
import pytest
from api.companies.scoping import CrossTenantWriteError, company_scope
from api.models.banking import BankPaymentAllowanceRequest
from api.models.base import CompanyScoped
from api.models.tenancy import CompanyBankPaymentAllowance
from api.tests.banking.pg_world import as_service, rows, scalar
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user, refused
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

SOURCE = Path(api.__file__).parent

UPSERT_PACKS = """
  INSERT INTO company_bank_payment_allowances (company_id, purchased_packs) VALUES (:c, :packs)
  ON CONFLICT (company_id) DO UPDATE SET purchased_packs = excluded.purchased_packs
"""


async def company_with_owner(session: AsyncSession) -> tuple[UUID, UUID]:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  return user_id, company_id


async def grant_allowance(session: AsyncSession, company_id: UUID, monthly: int) -> None:
  await session.execute(
    text("INSERT INTO company_bank_payment_allowances (company_id, monthly_payments, note) VALUES (:c, :m, 'pg test')"), {"c": company_id, "m": monthly}
  )


async def insert_request(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  return await scalar(
    session,
    """INSERT INTO bank_payment_allowance_requests (company_id, requested_by, monthly_payments_wanted, message)
       VALUES (:c, :u, 40, 'Vi betalar många leverantörer') RETURNING id""",
    c=company_id,
    u=user_id,
  )


async def refuse_in_scope(session: AsyncSession, user_id: UUID, company_id: UUID, row: CompanyScoped) -> None:
  async with company_scope(session, user_id, company_id):
    with pytest.raises(CrossTenantWriteError):
      async with session.begin_nested():
        session.add(row)
        await session.flush()
  session.expunge_all()


def writers(table: str, model: str) -> set[str]:
  """The application files that write the table, by SQL or through its model."""
  write = re.compile(rf"(INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(public\.)?{table}\b|\b{model}\(|\b(insert|update|delete)\({model}\b", re.IGNORECASE)
  found = {path.relative_to(SOURCE).as_posix() for path in SOURCE.rglob("*.py") if write.search(path.read_text())}
  return {path for path in found if not path.startswith(("tests/", "models/"))}


class TestTheCapIsReadByMembersAndRaisedOnlyByTheServer:
  @pytest.mark.asyncio
  async def test_a_member_reads_their_own_companys_allowance_and_requests_and_nothing_of_another_company(self, session: AsyncSession) -> None:
    _, own = await company_with_owner(session)
    member = await insert_user(session)
    await insert_company_member(session, own, member, "member")
    await grant_allowance(session, own, 40)
    await insert_request(session, own, member)
    other_owner, other = await company_with_owner(session)
    await grant_allowance(session, other, 100)
    await insert_request(session, other, other_owner)

    async with company_scope(session, member, own):
      allowances = (await session.execute(select(CompanyBankPaymentAllowance.company_id, CompanyBankPaymentAllowance.monthly_payments))).all()
      requests = (await session.execute(select(BankPaymentAllowanceRequest.company_id))).all()
    assert [tuple(r) for r in allowances] == [(own, 40)]
    assert [tuple(r) for r in requests] == [(own,)]

  @pytest.mark.asyncio
  async def test_no_application_code_writes_an_allowance_and_another_companys_is_refused(self, session: AsyncSession) -> None:
    user_id, company_id = await company_with_owner(session)
    await grant_allowance(session, company_id, 10)
    _, fresh = await company_with_owner(session)

    assert writers("company_bank_payment_allowances", "CompanyBankPaymentAllowance") == set()
    await refuse_in_scope(session, user_id, company_id, CompanyBankPaymentAllowance(company_id=fresh, monthly_payments=1000))
    assert await rows(session, "SELECT company_id, monthly_payments FROM company_bank_payment_allowances") == [
      {"company_id": company_id, "monthly_payments": 10}
    ]

  @pytest.mark.asyncio
  async def test_a_request_is_written_by_the_routes_service_alone_and_never_for_another_company(self, session: AsyncSession) -> None:
    user_id, company_id = await company_with_owner(session)
    _, other = await company_with_owner(session)

    assert writers("bank_payment_allowance_requests", "BankPaymentAllowanceRequest") == {"transactions/payments/allowance.py"}
    row = BankPaymentAllowanceRequest(company_id=other, requested_by=user_id, monthly_payments_wanted=50)
    await refuse_in_scope(session, user_id, company_id, row)
    assert await rows(session, "SELECT id FROM bank_payment_allowance_requests") == []

  @pytest.mark.asyncio
  async def test_a_member_reads_the_packs_and_no_code_reachable_from_a_session_writes_them(self, session: AsyncSession) -> None:
    # Bank payment packs (issue #132): purchased_packs is bought on the subscription and mirrored by the server alone.
    user_id, company_id = await company_with_owner(session)
    await session.execute(text(UPSERT_PACKS), {"c": company_id, "packs": 2})
    _, fresh = await company_with_owner(session)

    async with company_scope(session, user_id, company_id):
      own = (await session.execute(select(CompanyBankPaymentAllowance.monthly_payments, CompanyBankPaymentAllowance.purchased_packs))).all()
    assert [tuple(r) for r in own] == [(None, 2)]
    await refuse_in_scope(session, user_id, company_id, CompanyBankPaymentAllowance(company_id=fresh, purchased_packs=5))
    # Any mention outside the counter's read and the archive's exclusion is a writer to review.
    named = {p.relative_to(SOURCE).as_posix() for p in SOURCE.rglob("*.py") if "purchased_packs" in p.read_text()}
    assert {p for p in named if not p.startswith(("tests/", "models/"))} == {"transactions/payments/usage.py"}
    assert await rows(session, "SELECT company_id, purchased_packs FROM company_bank_payment_allowances") == [{"company_id": company_id, "purchased_packs": 2}]

  @pytest.mark.asyncio
  async def test_the_server_writes_packs_as_the_webhook_does_keeping_the_operators_base_and_never_below_0(self, session: AsyncSession) -> None:
    _, company_id = await company_with_owner(session)
    _, founder_set = await company_with_owner(session)
    await grant_allowance(session, founder_set, 40)
    await as_service(session)
    # A company without an override gets a row that holds only its packs: the base stays NULL (the default).
    await session.execute(text(UPSERT_PACKS), {"c": company_id, "packs": 1})
    # An existing override is untouched by the packs write.
    await session.execute(text(UPSERT_PACKS), {"c": founder_set, "packs": 3})
    lapsed = await rows(session, "UPDATE company_bank_payment_allowances SET purchased_packs = 0 WHERE company_id = :c RETURNING company_id", c=company_id)
    assert len(lapsed) == 1

    assert await rows(
      session, "SELECT company_id, monthly_payments, purchased_packs FROM company_bank_payment_allowances ORDER BY monthly_payments NULLS FIRST"
    ) == [
      {"company_id": company_id, "monthly_payments": None, "purchased_packs": 0},
      {"company_id": founder_set, "monthly_payments": 40, "purchased_packs": 3},
    ]
    async with refused(session, "check constraint"):
      await session.execute(text("UPDATE company_bank_payment_allowances SET purchased_packs = -1 WHERE company_id = :c"), {"c": company_id})
    # A row written before packs existed reads 0 packs: the column's default.
    _, old = await company_with_owner(session)
    await grant_allowance(session, old, 20)
    assert await scalar(session, "SELECT purchased_packs FROM company_bank_payment_allowances WHERE company_id = :c", c=old) == 0

  @pytest.mark.asyncio
  async def test_the_server_raises_a_cap_records_a_request_and_marks_it_handled_within_the_shapes(self, session: AsyncSession) -> None:
    user_id, company_id = await company_with_owner(session)
    await as_service(session)
    await session.execute(
      text("""INSERT INTO company_bank_payment_allowances (company_id, monthly_payments, granted_by) VALUES (:c, 50, :u)
              ON CONFLICT (company_id) DO UPDATE SET monthly_payments = excluded.monthly_payments"""),
      {"c": company_id, "u": user_id},
    )
    raised = await rows(
      session, "UPDATE company_bank_payment_allowances SET monthly_payments = 60 WHERE company_id = :c RETURNING monthly_payments", c=company_id
    )
    assert raised == [{"monthly_payments": 60}]
    request = await scalar(
      session,
      """INSERT INTO bank_payment_allowance_requests (company_id, requested_by, monthly_payments_wanted, message)
         VALUES (:c, :u, 60, NULL) RETURNING id""",
      c=company_id,
      u=user_id,
    )
    handled = await rows(session, "UPDATE bank_payment_allowance_requests SET handled_at = now() WHERE id = :id RETURNING id", id=request)
    assert handled == [{"id": request}]

    _, fresh = await company_with_owner(session)
    async with refused(session, "check constraint"):
      await session.execute(text("INSERT INTO company_bank_payment_allowances (company_id, monthly_payments) VALUES (:c, -1)"), {"c": fresh})
    async with refused(session, "check constraint"):
      await session.execute(text("INSERT INTO bank_payment_allowance_requests (company_id, monthly_payments_wanted) VALUES (:c, 0)"), {"c": company_id})
