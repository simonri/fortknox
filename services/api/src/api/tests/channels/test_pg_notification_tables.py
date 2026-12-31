"""The row security of notification_log and notification_settings (Accounted's policies; no pg test of their own there). Fortknox has no
end-user database role (PLAN 4.1 step 4): the ORM's company scope keeps a company's log its own, and a person's settings row is only read
and written by their own user id (the switch for the attest mail is its one screen)."""

from uuid import UUID, uuid4

import pytest
from api.companies.scoping import CrossTenantWriteError, company_scope
from api.models.channels import NotificationLog
from api.supplier_invoices.attest_settings import load_attest_settings_view, save_attest_mail_preference
from api.tests.fixtures.pg import insert_company_member, insert_user, scalar, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_log(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  return await scalar(
    session,
    """INSERT INTO notification_log (user_id, company_id, notification_type, reference_id, days_before)
       VALUES (:u, :c, 'tax_deadline', gen_random_uuid(), 7) RETURNING id""",
    u=user_id,
    c=company_id,
  )


class TestNotificationLog:
  async def test_a_company_reads_and_writes_only_its_own_log(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    mine = await insert_log(session, a.company_id, a.user_id)
    await insert_log(session, b.company_id, b.user_id)

    async with company_scope(session, a.user_id, a.company_id):
      assert (await session.scalars(select(NotificationLog.id))).all() == [mine]
      with pytest.raises(CrossTenantWriteError):
        async with session.begin_nested():
          session.add(NotificationLog(user_id=a.user_id, company_id=b.company_id, notification_type="tax_deadline", reference_id=uuid4(), days_before=1))


class TestNotificationSettings:
  async def test_a_person_reads_and_switches_only_their_own_row(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    colleague = await insert_user(session)
    await insert_company_member(session, company.company_id, colleague, "admin")
    await session.execute(text("INSERT INTO notification_settings (user_id) VALUES (:u)"), {"u": colleague})

    await save_attest_mail_preference(session, company.user_id, False)

    stored = (await session.execute(text("SELECT user_id, attest_request_email_enabled FROM notification_settings"))).all()
    assert {row.user_id: row.attest_request_email_enabled for row in stored} == {company.user_id: False, colleague: True}
    async with company_scope(session, colleague, company.company_id):
      assert (await load_attest_settings_view(session, company.company_id, colleague))["mail_enabled"] is True
      assert (await load_attest_settings_view(session, company.company_id, company.user_id))["mail_enabled"] is False
