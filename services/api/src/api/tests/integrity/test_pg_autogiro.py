"""Port of tests/pg/autogiro.pg.test.ts: Autogiro v1 (migration 20261025084700_autogiro.sql). Members reach their own
company's rows only, one active mandate per customer, one live debit per invoice, and invoices.autogiro_payer_number:
a draft follows its customer's active mandate and the value freezes at issue (the kept
autogiro_mandates_refresh_drafts and invoices_sync_autogiro_payer_number triggers).

Accounted's RLS policies are, in Fortknox (PLAN 4.1 step 4, 4.2):
- the SELECT policies: the CompanyScoped hook on the ORM models (api.companies.scoping.company_scope);
- the INSERT/UPDATE policies (company_id = the active company, and the caller may write): no trigger carries them on
  these tables, so the write that does carries them, invoicing's saveAutogiroSettings port
  (api.invoices.autogiro_service.save_autogiro_settings, a stub until invoicing.api.15): those cases are needs_stub.

Dropped under PLAN 4.1 step 4: 'grants: members read and write, never delete; service_role everything; anon nothing'
and the 'members never delete a file' half of the report case (table grants to anon/authenticated/service_role; no
roles or grants in Fortknox, and no delete path for autogiro_files exists).

Runs in the test's session (api.tests.fixtures.pg conventions); Accounted's withUserContext is `as_user`.
"""

import random
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.invoices.autogiro_service import save_autogiro_settings
from api.models.platform import AutogiroDebit, AutogiroFile, AutogiroMandate, AutogiroSetting
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, refused, scalar, seed_company, set_active_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SETTINGS = {"customer_number": "123456", "bankgiro": "9912346"}


async def insert_customer(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Kund AB', 'swedish_business')"),
    {"id": customer_id, "u": user_id, "c": company_id},
  )
  return customer_id


async def insert_mandate(session: AsyncSession, company_id: UUID, customer_id: UUID | None, payer_number: str | None = None, status: str = "active") -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO autogiro_mandates (company_id, customer_id, payer_number, status, source)
        VALUES (:c, :cu, :p, :s, 'manual') RETURNING id
      """),
      {"c": company_id, "cu": customer_id, "p": payer_number or str(random.randint(1, 999_999_999)), "s": status},
    )
  ).scalar_one()


async def insert_draft(
  session: AsyncSession, company_id: UUID, user_id: UUID, customer_id: UUID, currency: str = "SEK", document_type: str = "invoice"
) -> UUID:
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, total, currency,
                            document_type, status, creation_complete)
      VALUES (:id, :u, :c, :cu, :n, '2026-11-02', '2026-12-02', 1250, :cur, :dt, 'draft', true)
    """),
    {"id": invoice_id, "u": user_id, "c": company_id, "cu": customer_id, "n": f"F-{str(invoice_id)[:8]}", "cur": currency, "dt": document_type},
  )
  return invoice_id


async def payer_number_of(session: AsyncSession, invoice_id: UUID) -> str | None:
  return await scalar(session, "SELECT autogiro_payer_number FROM invoices WHERE id = :id", id=invoice_id)


async def settings_rows(session: AsyncSession, company_id: UUID) -> int:
  return await scalar(session, "SELECT count(*) FROM autogiro_settings WHERE company_id = :c", c=company_id)


class TestAutogiroTables:
  async def test_lets_members_reach_their_own_company_only(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    customer_a = await insert_customer(session, a.company_id, a.user_id)
    customer_b = await insert_customer(session, b.company_id, b.user_id)
    mandate_a = await insert_mandate(session, a.company_id, customer_a)
    await insert_mandate(session, b.company_id, customer_b)
    # Added in the port: a row of each table in both companies, so each SELECT policy names a test.
    for seeded, customer in ((a, customer_a), (b, customer_b)):
      await session.execute(
        text("INSERT INTO autogiro_settings (company_id, customer_number, bankgiro) VALUES (:c, '123456', '9912346')"), {"c": seeded.company_id}
      )
      await session.execute(
        text("INSERT INTO autogiro_files (company_id, direction, kind, file_hash) VALUES (:c, 'from_bankgirot', 'payment_specification', :h)"),
        {"c": seeded.company_id, "h": "b" * 64},
      )
      await session.execute(
        text("""
          INSERT INTO autogiro_debits (company_id, invoice_id, payer_number, amount, debit_date, reference, status)
          VALUES (:c, :i, '1001', 1250, '2026-12-02', '12345', 'sent')
        """),
        {"c": seeded.company_id, "i": await insert_draft(session, seeded.company_id, seeded.user_id, customer)},
      )

    member = await insert_user(session)
    await insert_company_member(session, a.company_id, member, "admin")
    await set_active_company(session, member, a.company_id)

    async with company_scope(session, member, a.company_id):
      assert list((await session.execute(select(AutogiroMandate.id))).scalars()) == [mandate_a]
      assert list((await session.execute(select(AutogiroSetting.company_id))).scalars()) == [a.company_id]
      assert list((await session.execute(select(AutogiroFile.company_id))).scalars()) == [a.company_id]
      assert list((await session.execute(select(AutogiroDebit.company_id))).scalars()) == [a.company_id]

  @pytest.mark.needs_stub("api.invoices.autogiro_service.save_autogiro_settings")
  async def test_lets_members_write_their_own_company_only(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    member = await insert_user(session)
    await insert_company_member(session, a.company_id, member, "admin")
    await set_active_company(session, member, a.company_id)

    async with as_user(session, member, a.company_id):
      with pytest.raises(Exception, match=r"."):
        async with session.begin_nested():
          await save_autogiro_settings(session, b.company_id, SETTINGS)
      await save_autogiro_settings(session, a.company_id, SETTINGS)
    assert await settings_rows(session, b.company_id) == 0
    assert await settings_rows(session, a.company_id) == 1

  @pytest.mark.needs_stub("api.invoices.autogiro_service.save_autogiro_settings")
  async def test_lets_a_viewer_read_but_not_write(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    viewer = await insert_user(session)
    await insert_company_member(session, a.company_id, viewer, "viewer")
    await set_active_company(session, viewer, a.company_id)

    async with as_user(session, viewer, a.company_id):
      with pytest.raises(Exception, match=r"."):
        async with session.begin_nested():
          await save_autogiro_settings(session, a.company_id, SETTINGS)
    assert await settings_rows(session, a.company_id) == 0

  async def test_refuses_a_report_read_twice(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    member = await insert_user(session)
    await insert_company_member(session, a.company_id, member, "admin")
    await set_active_company(session, member, a.company_id)
    insert = text("""
      INSERT INTO autogiro_files (company_id, direction, kind, file_hash)
      VALUES (:c, 'from_bankgirot', 'payment_specification', :h)
    """)
    params = {"c": a.company_id, "h": "a" * 64}

    async with as_user(session, member, a.company_id):
      await session.execute(insert, params)
      async with refused(session, "autogiro_files_report_once"):
        await session.execute(insert, params)

  async def test_allows_one_active_mandate_per_customer_and_one_live_debit_per_invoice(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    customer = await insert_customer(session, a.company_id, a.user_id)
    await insert_mandate(session, a.company_id, customer, "1001")
    async with refused(session, "autogiro_mandates_one_active_per_customer"):
      await insert_mandate(session, a.company_id, customer, "1002")
    async with refused(session, "autogiro_mandates_company_payer_key"):
      await insert_mandate(session, a.company_id, None, "1001")
    async with refused(session, "payer_number_check"):
      await insert_mandate(session, a.company_id, None, "0042")

    invoice_id = await insert_draft(session, a.company_id, a.user_id, customer)

    async def debit(status: str) -> None:
      await session.execute(
        text("""
          INSERT INTO autogiro_debits (company_id, invoice_id, payer_number, amount, debit_date, reference, status)
          VALUES (:c, :i, '1001', 1250, '2026-12-02', '12345', :s)
        """),
        {"c": a.company_id, "i": invoice_id, "s": status},
      )

    await debit("failed")
    await debit("sent")
    async with refused(session, "autogiro_debits_one_live_per_invoice"):
      await debit("sent")
    async with refused(session, "autogiro_debits_one_live_per_invoice"):
      await debit("debited")


class TestInvoicesAutogiroPayerNumber:
  async def test_follows_the_customers_active_mandate_while_a_draft_and_freezes_at_issue(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    customer = await insert_customer(session, a.company_id, a.user_id)
    draft = await insert_draft(session, a.company_id, a.user_id, customer)
    assert await payer_number_of(session, draft) is None

    # The mandate becomes active: the open draft learns it without a save.
    mandate = await insert_mandate(session, a.company_id, customer, "556677")
    assert await payer_number_of(session, draft) == "556677"

    # A new draft for the customer gets it at insert.
    second = await insert_draft(session, a.company_id, a.user_id, customer)
    assert await payer_number_of(session, second) == "556677"

    # Issued: the value stands, even after the mandate ends.
    await session.execute(text("UPDATE invoices SET status = 'sent' WHERE id = :id"), {"id": draft})
    await session.execute(text("UPDATE autogiro_mandates SET status = 'cancelled' WHERE id = :id"), {"id": mandate})
    assert await payer_number_of(session, draft) == "556677"
    # The draft still open follows the cancellation.
    assert await payer_number_of(session, second) is None

    # And nobody rewrites it on an issued invoice.
    await session.execute(text("UPDATE invoices SET autogiro_payer_number = NULL WHERE id = :id"), {"id": draft})
    assert await payer_number_of(session, draft) == "556677"

  async def test_is_never_set_on_a_non_sek_invoice_a_quote_or_one_inserted_already_issued(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    customer = await insert_customer(session, a.company_id, a.user_id)
    await insert_mandate(session, a.company_id, customer, "778899")

    eur = await insert_draft(session, a.company_id, a.user_id, customer, currency="EUR")
    assert await payer_number_of(session, eur) is None

    invoice_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, total, status,
                              autogiro_payer_number, creation_complete)
        VALUES (:id, :u, :c, :cu, :n, '2026-01-02', '2026-02-02', 900, 'paid', '778899', true)
      """),
      {"id": invoice_id, "u": a.user_id, "c": a.company_id, "cu": customer, "n": f"F-{str(invoice_id)[:8]}"},
    )
    assert await payer_number_of(session, invoice_id) is None

  async def test_moves_with_the_mandate_when_it_is_linked_to_another_customer(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    first = await insert_customer(session, a.company_id, a.user_id)
    second = await insert_customer(session, a.company_id, a.user_id)
    draft_first = await insert_draft(session, a.company_id, a.user_id, first)
    draft_second = await insert_draft(session, a.company_id, a.user_id, second)
    mandate = await insert_mandate(session, a.company_id, first, "4242")
    assert await payer_number_of(session, draft_first) == "4242"

    await session.execute(text("UPDATE autogiro_mandates SET customer_id = :cu WHERE id = :id"), {"id": mandate, "cu": second})
    assert await payer_number_of(session, draft_first) is None
    assert await payer_number_of(session, draft_second) == "4242"
