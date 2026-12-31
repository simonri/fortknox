"""Port of tests/pg/digital-mailboxes.pg.test.ts: the digital mailboxes' tables (migration 20261021140000): one row per company and
provider for both directions, one company reading a provider account at a time, and the dispatch log's shape.

Accounted's row security let members read their own company's rows and write nothing. Fortknox has no end-user database role (PLAN
4.1 step 4): the scope of the ORM keeps a company's rows its own, and only the admin routes write a connection
(test_digital_mailbox_routes.py has their 403). The case about the grants of the three database roles has no counterpart.
"""

from datetime import date
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import CrossTenantWriteError, company_scope
from api.models.channels import DigitalMailboxConnection, DigitalMailboxDispatch
from api.tests.fixtures.pg import insert_company_member, insert_user, refused, scalar, seed_company
from sqlalchemy import CursorResult, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def ref(prefix: str) -> str:
  return f"{prefix}-{uuid4()}"


async def insert_connection(
  session: AsyncSession, company_id: UUID, *, provider: str = "kivra", account_ref: str | None, mailbox_ref: str | None = None
) -> UUID:
  return await scalar(
    session,
    """INSERT INTO digital_mailbox_connections (company_id, provider, receive_state, account_ref, mailbox_ref)
       VALUES (:c, :p, 'active', :a, :m) RETURNING id""",
    c=company_id,
    p=provider,
    a=account_ref,
    m=mailbox_ref,
  )


async def insert_invoice(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  return await scalar(
    session,
    """INSERT INTO invoices (user_id, company_id, invoice_number, invoice_date, due_date, total, creation_complete)
       VALUES (:u, :c, :n, :issued, :due, 1250, true) RETURNING id""",
    u=user_id,
    c=company_id,
    n=ref("F")[:10],
    issued=date(2026, 10, 19),
    due=date(2026, 11, 18),
  )


class TestDigitalMailboxConnections:
  async def test_lets_members_read_their_own_company_only_and_change_no_other(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    id_a = await insert_connection(session, a.company_id, account_ref=ref("ck"))
    id_b = await insert_connection(session, b.company_id, account_ref=ref("ck"))
    member = await insert_user(session)
    await insert_company_member(session, a.company_id, member, "admin")

    async with company_scope(session, member, a.company_id):
      assert (await session.scalars(select(DigitalMailboxConnection.id))).all() == [id_a]
      ended = await session.execute(update(DigitalMailboxConnection).where(DigitalMailboxConnection.id == id_b).values(receive_state="ended"))
      assert isinstance(ended, CursorResult)
      assert ended.rowcount == 0
      with pytest.raises(CrossTenantWriteError):
        async with session.begin_nested():
          session.add(DigitalMailboxConnection(company_id=b.company_id, provider="billo"))
    assert await scalar(session, "SELECT receive_state FROM digital_mailbox_connections WHERE id = :id", id=id_b) == "active"

  async def test_keeps_one_row_per_company_and_provider(self, session: AsyncSession) -> None:
    company_id = (await seed_company(session)).company_id
    await insert_connection(session, company_id, account_ref=ref("ck"))
    await insert_connection(session, company_id, provider="billo", account_ref=ref("pc"), mailbox_ref=ref("en"))
    async with refused(session, "digital_mailbox_connections_company_provider_key"):
      await insert_connection(session, company_id, account_ref=ref("ck"))

  async def test_lets_one_company_read_a_provider_account_at_a_time_and_an_ended_one_frees_it(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    shared = ref("ck")
    id_a = await insert_connection(session, a.company_id, account_ref=shared)
    async with refused(session, "digital_mailbox_connections_one_reader"):
      await insert_connection(session, b.company_id, account_ref=shared)
    await session.execute(text("UPDATE digital_mailbox_connections SET receive_state = 'ended' WHERE id = :id"), {"id": id_a})
    assert await insert_connection(session, b.company_id, account_ref=shared) is not None

  async def test_refuses_an_active_receiver_without_its_account_and_an_active_billo_row_without_its_enrolment(self, session: AsyncSession) -> None:
    company_id = (await seed_company(session)).company_id
    async with refused(session, "active_receive_has_account"):
      await insert_connection(session, company_id, account_ref=None)
    async with refused(session, "billo_receive_has_mailbox"):
      await insert_connection(session, company_id, provider="billo", account_ref="pc-1")
    async with refused(session, "active_send_has_tenant"):
      await session.execute(
        text("INSERT INTO digital_mailbox_connections (company_id, provider, send_state) VALUES (:c, 'kivra', 'active')"), {"c": company_id}
      )


class TestDigitalMailboxDispatches:
  async def test_records_a_sent_and_a_failed_dispatch_a_failure_always_with_its_code_readable_by_members_only(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    invoice_id = await insert_invoice(session, a.company_id, a.user_id)

    async def insert(status: str, error_code: str | None) -> None:
      await session.execute(
        text("""
          INSERT INTO digital_mailbox_dispatches (company_id, provider, invoice_id, recipient_kind, status, error_code, sent_by)
          VALUES (:c, 'kivra', :i, 'company', :s, :e, :u)
        """),
        {"c": a.company_id, "i": invoice_id, "s": status, "e": error_code, "u": a.user_id},
      )

    await insert("sent", None)
    await insert("failed", "DIGITAL_MAILBOX_SEND_FAILED")
    async with refused(session, "failure_shape"):
      await insert("failed", None)
    async with refused(session, "failure_shape"):
      await insert("sent", "X")

    outsider = await insert_user(session)
    await insert_company_member(session, b.company_id, outsider)
    of_the_invoice = select(DigitalMailboxDispatch.id).where(DigitalMailboxDispatch.invoice_id == invoice_id)
    async with company_scope(session, outsider, b.company_id):
      assert (await session.scalars(of_the_invoice)).all() == []
    async with company_scope(session, a.user_id, a.company_id):
      assert len((await session.scalars(of_the_invoice)).all()) == 2
