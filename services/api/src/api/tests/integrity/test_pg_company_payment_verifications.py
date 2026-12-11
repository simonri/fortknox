"""Port of tests/pg/company-payment-verifications.pg.test.ts: one row per company, members read it without the form URL,
the server writes it.

- run: the unique company_id, the status and link-column CHECKs, and the server's write path (the check upsert that
  leaves the link columns alone, the hand-off update) as plain SQL, with the updated_at trigger.
- run (tenancy gate): the member read and the other company's hidden row were RLS ("view own-company
  company_payment_verifications"); they are the CompanyScoped hook (api.companies.scoping.company_scope).
- not ported (the halves that assert database roles): the column grant that kept link_url from the authenticated
  role, the browser session's refused INSERT/UPDATE/DELETE and anon's refused SELECT. Fortknox has no client database
  role (PLAN 4.1 step 4, DECISIONS platform.tests.01); nothing outside banking's verification record
  (src/lib/payments/orders/verification-record.ts, banking.api.17) writes or hands out the row.
"""

from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.tenancy import CompanyPaymentVerification
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user, refused, scalar, seed_company
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def seed_record(
  session: AsyncSession, company_id: UUID, *, status: str = "valid", valid_until: str | None = "2027-10-03", started_by: UUID | None = None
) -> None:
  await session.execute(
    text("""
      INSERT INTO company_payment_verifications
        (company_id, status, valid_until, checked_at, link_created_at, link_url, link_expires_at, handed_off_at, started_by)
      VALUES (:c, :s, CAST(CAST(:v AS text) AS date), now(), now(), :url, now() + interval '24 hours', NULL, :by)
    """),
    {"c": company_id, "s": status, "v": valid_until, "url": f"https://kyc.example/?instanceId={uuid4()}", "by": started_by},
  )


class TestCompanyPaymentVerifications:
  async def test_holds_one_row_per_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await seed_record(session, s.company_id)
    async with refused(session, "duplicate key|unique"):
      await seed_record(session, s.company_id)
    assert await scalar(session, "SELECT count(*) FROM company_payment_verifications WHERE company_id = :c", c=s.company_id) == 1

  @pytest.mark.parametrize("role", ["owner", "admin", "member", "viewer"])
  async def test_lets_every_member_read_the_companys_record(self, session: AsyncSession, role: str) -> None:
    s = await seed_company(session)
    await seed_record(session, s.company_id, started_by=s.user_id)
    user_id = s.user_id
    if role != "owner":
      user_id = await insert_user(session)
      await insert_company_member(session, s.company_id, user_id, role)
    async with company_scope(session, user_id, s.company_id):
      rows = (
        await session.execute(
          select(CompanyPaymentVerification.status, CompanyPaymentVerification.valid_until, CompanyPaymentVerification.started_by).where(
            CompanyPaymentVerification.company_id == s.company_id
          )
        )
      ).all()
    assert len(rows) == 1
    assert rows[0].status == "valid"

  async def test_hides_a_companys_record_from_the_members_of_another_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await seed_record(session, s.company_id, valid_until="2026-11-01")
    other_owner = await insert_user(session)
    other_company = await insert_company(session, other_owner)
    await insert_company_member(session, other_company, other_owner, "owner")
    async with company_scope(session, other_owner, other_company):
      count = (await session.execute(select(func.count()).select_from(CompanyPaymentVerification))).scalar_one()
    assert count == 0

  async def test_the_service_role_upserts_and_updates(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await seed_record(session, s.company_id)

    # The server's write path: the check upsert leaves the link columns alone; a new link replaces them.
    upserted = await session.execute(
      text("""
        INSERT INTO company_payment_verifications (company_id, status, valid_until, checked_at)
        VALUES (:c, 'valid', '2027-10-03', now())
        ON CONFLICT (company_id) DO UPDATE SET status = EXCLUDED.status, valid_until = EXCLUDED.valid_until, checked_at = EXCLUDED.checked_at
      """),
      {"c": s.company_id},
    )
    assert upserted.rowcount == 1  # type: ignore[attr-defined]
    handed = (
      await session.execute(
        text("UPDATE company_payment_verifications SET handed_off_at = now() WHERE company_id = :c AND link_expires_at > now() RETURNING link_url"),
        {"c": s.company_id},
      )
    ).all()
    assert len(handed) == 1
    assert handed[0].link_url.startswith("https://kyc.example/")

    row = (
      await session.execute(
        text("SELECT status, handed_off_at, link_url, updated_at, created_at FROM company_payment_verifications WHERE company_id = :c"),
        {"c": s.company_id},
      )
    ).one()
    assert row.status == "valid"
    assert row.handed_off_at is not None
    assert row.link_url is not None
    assert row.updated_at >= row.created_at

  async def test_keeps_the_link_columns_consistent_and_the_status_to_the_three_the_provider_answers(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    for sql in [
      "INSERT INTO company_payment_verifications (company_id, status) VALUES (:c, 'Valid')",
      "INSERT INTO company_payment_verifications (company_id, link_expires_at) VALUES (:c, now())",
      "INSERT INTO company_payment_verifications (company_id, handed_off_at) VALUES (:c, now())",
      "INSERT INTO company_payment_verifications (company_id, link_created_at, link_expires_at) VALUES (:c, now(), now() - interval '1 hour')",
    ]:
      async with refused(session, "check constraint"):
        await session.execute(text(sql), {"c": s.company_id})
