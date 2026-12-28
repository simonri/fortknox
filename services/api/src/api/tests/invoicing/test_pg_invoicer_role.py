"""Port of tests/pg/invoicer-role.pg.test.ts (migration 20261027130000): the invoicer role reads only the invoicing tables, gets zero
rows everywhere else and writes nothing in its own session, while owner, member and viewer read and write as before.

RLS on the person's session is company_scope here (PLAN 4.2): the policies are the scope's ORM criteria, and a refused INSERT is the
scope's flush guard or the aa_enforce_company_writer_role trigger. current_user_can_write() is caller_can_write_company() on the
active company: it had no caller left and is not in the database."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.agent.pending_operation_items import remove_collection_batch_items
from api.companies.active_company import get_active_company_id
from api.companies.permissions import caller_can_write_company, invoicer_company_ids, user_company_ids
from api.companies.scoping import CrossTenantWriteError, company_scope
from api.customers.merge import customer_merge_preview, merge_customers, undo_customer_merge
from api.invoices.delivery_summaries import list_invoice_delivery_summaries
from api.invoices.numbering import generate_quote_number
from api.models.banking import CashAccount, Transaction
from api.models.bookkeeping import FiscalPeriod, JournalEntry, JournalEntryLine
from api.models.documents import DocumentAttachment
from api.models.events import Webhook
from api.models.invoicing import Invoice, InvoiceItem, SalesOrder
from api.models.parties import Article, Customer
from api.models.salary import AgiDeclaration, Employee, SalaryRun
from api.models.tenancy import Company, CompanyMember, CompanySettings
from api.sie.register_runs import undo_register_import
from api.tests.fixtures.pg import (
  insert_cash_account,
  insert_company_member,
  insert_document,
  insert_posted_journal_entry,
  insert_transaction,
  insert_user,
  refused,
  seed_company,
  set_active_company,
)
from api.tests.invoicing.conftest import insert_customer, insert_invoice, insert_items, upsert_settings
from sqlalchemy import Select, delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FORBIDDEN = "CUSTOMER_MERGE_FORBIDDEN"

# invoice_items and journal_entry_lines carry no company_id: each is read through its parent.
INVOICING: dict[str, Select[Any]] = {
  "invoices": select(Invoice.id),
  "invoice_items": select(InvoiceItem.id).join(Invoice, Invoice.id == InvoiceItem.invoice_id),
  "customers": select(Customer.id),
  "articles": select(Article.id),
  "sales_orders": select(SalesOrder.id),
  "fiscal_periods": select(FiscalPeriod.id),
  "company_settings": select(CompanySettings.id),
}
DENIED: dict[str, Select[Any]] = {
  "employees": select(Employee.id),
  "salary_runs": select(SalaryRun.id),
  "agi_declarations": select(AgiDeclaration.id),
  "journal_entries": select(JournalEntry.id),
  "journal_entry_lines": select(JournalEntryLine.id).join(JournalEntry, JournalEntry.id == JournalEntryLine.journal_entry_id),
  "transactions": select(Transaction.id),
  "cash_accounts": select(CashAccount.id),
  "document_attachments": select(DocumentAttachment.id),
  "webhooks": select(Webhook.id),
}


@dataclass
class Seed:
  session: AsyncSession
  company: UUID
  people: dict[str, UUID]
  customer: UUID
  invoice: UUID

  @asynccontextmanager
  async def signed_in(self, role: str) -> AsyncIterator[UUID]:
    async with company_scope(self.session, self.people[role], self.company):
      yield self.people[role]

  async def counts(self, tables: dict[str, Select[Any]]) -> dict[str, int]:
    return {table: len((await self.session.execute(rows)).all()) for table, rows in tables.items()}


@pytest_asyncio.fixture
async def seed(session: AsyncSession) -> Seed:
  s = await seed_company(session)
  c, owner = s.company_id, s.user_id
  people = {"owner": owner}
  for role in ("member", "viewer", "invoicer"):
    people[role] = await insert_user(session)
    await insert_company_member(session, c, people[role], role)
  for person in people.values():
    await set_active_company(session, person, c)
  await upsert_settings(session, c, owner, company_name="Test AB", bankgiro="123-4567")

  customer = await insert_customer(session, c, owner, "Kund AB")
  invoice = await insert_invoice(session, c, owner, customer_id=customer)
  await insert_items(
    session, invoice, [{"description": "Konsultation", "quantity": Decimal(1), "unit": "st", "unit_price": Decimal(1000), "line_total": Decimal(1000)}]
  )
  ids = {"c": c, "u": owner, "cu": customer}
  for statement in (
    "INSERT INTO articles (company_id, user_id, name) VALUES (:c, :u, 'Timme')",
    "INSERT INTO sales_orders (company_id, user_id, customer_id, status, order_date) VALUES (:c, :u, :cu, 'draft', '2026-10-01')",
    """INSERT INTO employees (company_id, user_id, first_name, last_name, personnummer, personnummer_last4, employment_start, monthly_salary)
       VALUES (:c, :u, 'Anna', 'Anställd', 'enc-payload', '0000', '2026-01-01', 41000)""",
    "INSERT INTO salary_runs (company_id, user_id, period_year, period_month, payment_date) VALUES (:c, :u, 2026, 9, '2026-09-25')",
    "INSERT INTO agi_declarations (company_id, user_id, period_year, period_month, xml_content, individuppgifter) VALUES (:c, :u, 2026, 9, '<xml/>', '[]')",
    "INSERT INTO webhooks (company_id, event_type, webhook_url, secret) VALUES (:c, 'invoice.created', 'https://hooks.example.test/in', 'secret')",
  ):
    await session.execute(text(statement), {k: v for k, v in ids.items() if f":{k}" in statement})
  await insert_posted_journal_entry(session, s, voucher_number=1)
  bank = await insert_cash_account(session, c, "1940")
  await insert_transaction(session, c, owner, amount=-41000, description="Lön Anna", cash_account_id=bank)
  await insert_document(session, s, None)
  return Seed(session, c, people, customer, invoice)


class TestInvoicerReads:
  async def test_reads_the_invoicing_tables_and_zero_rows_of_payroll_ledger_bank_documents_and_webhooks(self, seed: Seed) -> None:
    async with seed.signed_in("invoicer"):
      assert await seed.counts(INVOICING) == dict.fromkeys(INVOICING, 1)
      assert await seed.counts(DENIED) == dict.fromkeys(DENIED, 0)

  async def test_sees_the_company_and_its_own_membership_never_the_other_members(self, seed: Seed) -> None:
    async with seed.signed_in("invoicer") as invoicer:
      companies = select(Company.id).where(Company.id.in_(await invoicer_company_ids(seed.session)))
      assert (await seed.session.execute(companies)).scalars().all() == [seed.company]
      assert (await seed.session.execute(select(CompanyMember.user_id))).scalars().all() == [invoicer]

  async def test_reads_no_other_company_and_nothing_once_the_company_is_archived(self, seed: Seed) -> None:
    other = await seed_company(seed.session)
    await insert_customer(seed.session, other.company_id, other.user_id)
    async with seed.signed_in("invoicer"):
      assert (await seed.session.execute(select(Customer.company_id))).scalars().all() == [seed.company]
    await seed.session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": seed.company})
    async with seed.signed_in("invoicer"):
      assert await seed.counts(INVOICING) == dict.fromkeys(INVOICING, 0)

  async def test_reads_an_invoices_delivery_history_by_its_own_membership(self, seed: Seed) -> None:
    """Nothing is seeded, so the answer is an empty history, not a refusal."""
    async with seed.signed_in("invoicer"):
      assert await list_invoice_delivery_summaries(seed.session, seed.company, seed.invoice) == []

  async def test_is_left_out_of_the_shared_membership_checks(self, seed: Seed) -> None:
    async with seed.signed_in("invoicer") as invoicer:
      assert await user_company_ids(seed.session) == []
      assert not await caller_can_write_company(seed.session, seed.company)
      assert await get_active_company_id(seed.session, invoicer) == seed.company


class TestInvoicerWrites:
  async def test_cannot_write_the_invoicing_tables_in_its_own_session(self, seed: Seed) -> None:
    async with seed.signed_in("invoicer") as invoicer:
      new_customer = Customer(id=uuid4(), user_id=invoicer, company_id=seed.company, name="Ny kund", customer_type="swedish_business")
      seed.session.add(new_customer)
      with pytest.raises(CrossTenantWriteError, match="no write access"):
        await seed.session.flush()
      seed.session.expunge(new_customer)
      async with refused(seed.session, "no write access"):
        await insert_invoice(seed.session, seed.company, invoicer, customer_id=seed.customer)
      for statement in (update(Invoice).values(currency=Invoice.currency), delete(Customer)):
        done = await seed.session.execute(statement.execution_options(synchronize_session=False))
        assert done.rowcount == 0  # type: ignore[attr-defined]

  async def test_is_refused_by_the_customer_merge_which_checks_the_membership_itself(self, seed: Seed) -> None:
    async with seed.signed_in("invoicer"):
      for answer in (
        await customer_merge_preview(seed.session, seed.company, uuid4(), [uuid4()]),
        await merge_customers(seed.session, seed.company, uuid4(), [uuid4()]),
        await undo_customer_merge(seed.session, seed.company, uuid4()),
      ):
        assert (answer["ok"], answer["code"]) == (False, FORBIDDEN)
    async with seed.signed_in("member"):
      assert (await customer_merge_preview(seed.session, seed.company, uuid4(), [uuid4()]))["code"] != FORBIDDEN

  @pytest.mark.needs_stub("api.sie.register_runs.undo_register_import")
  async def test_may_not_undo_a_register_import(self, seed: Seed) -> None:
    async with seed.signed_in("invoicer"):
      with pytest.raises(Exception, match="no write access"):
        await undo_register_import(seed.session, seed.company, uuid4())

  @pytest.mark.needs_stub("api.agent.pending_operation_items.remove_collection_batch_items")
  async def test_may_not_take_an_invoice_out_of_a_collections_batch(self, seed: Seed) -> None:
    operation = (
      await seed.session.execute(
        text("INSERT INTO pending_operations (user_id, company_id, operation_type, title) VALUES (:u, :c, 'collections_daily_batch', 'x') RETURNING id"),
        {"u": seed.people["owner"], "c": seed.company},
      )
    ).scalar_one()
    async with seed.signed_in("invoicer"):
      with pytest.raises(Exception, match="COLLECTION_BATCH_NOT_FOUND"):
        await remove_collection_batch_items(seed.session, operation, [seed.invoice])


class TestTheOtherRoles:
  @pytest.mark.parametrize("role", ["owner", "member", "viewer"])
  async def test_read_every_seeded_table_and_every_membership(self, seed: Seed, role: str) -> None:
    async with seed.signed_in(role):
      assert await seed.counts(INVOICING | DENIED) == dict.fromkeys(INVOICING | DENIED, 1) | {"journal_entry_lines": 2}
      assert set((await seed.session.execute(select(CompanyMember.user_id))).scalars().all()) == set(seed.people.values())

  async def test_a_member_writes_a_viewer_does_not(self, seed: Seed) -> None:
    async with seed.signed_in("member") as member:
      assert await caller_can_write_company(seed.session, seed.company)
      seed.session.add(Customer(id=uuid4(), user_id=member, company_id=seed.company, name="Medlemmens kund", customer_type="swedish_business"))
      await seed.session.flush()
      await insert_invoice(seed.session, seed.company, member, customer_id=seed.customer, invoice_date=date(2026, 10, 1), due_date=date(2026, 10, 31))
      assert (await generate_quote_number(seed.session, seed.company)).startswith("OF-0")
    async with seed.signed_in("viewer") as viewer:
      assert not await caller_can_write_company(seed.session, seed.company)
      assert await user_company_ids(seed.session) == [seed.company]
      async with refused(seed.session, "no write access"):
        await insert_invoice(seed.session, seed.company, viewer, customer_id=seed.customer)
