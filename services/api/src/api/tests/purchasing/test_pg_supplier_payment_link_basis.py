"""Port of tests/pg/supplier-payment-link-basis.pg.test.ts (migration
20261101045830_supplier_payment_rows_record_link_basis), against link_supplier_invoice_to_voucher and
attach_supplier_invoice_settlement_voucher of api.supplier_invoices.service.

Every supplier payment row says why it is linked, as invoice_payments does: each door names its own basis, and a
person's becomes client_asserted on an API key. p_actor_type is the commit actor here (run_with_actor). 'has one
definition, so PostgREST has one to pick' becomes "no SQL function of that name is left": the service is the one door.

The provider migration's settle phase ran tests/pg/sql/provider-migration-settle-link-basis.sql; it waits for
import_export's provider-migration RPCs (needs_stub).
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.supplier_invoices.service import attach_supplier_invoice_settlement_voucher, link_supplier_invoice_to_voucher
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, scalar
from api.tests.purchasing.provider_import import start_provider_import
from api.tests.purchasing.settlement_seed import accrual_payment_lines, seed_company_with_method, seed_supplier_invoice, seed_voucher
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

API_KEY = CommitActor("api_key", "Integration")


async def pair(session: AsyncSession, status: str) -> tuple[Seeded, UUID, UUID]:
  """An accrual company, its invoice of 1 000 kr and the posted verifikat that pays it."""
  company = await seed_company_with_method(session, "accrual")
  invoice_id = await seed_supplier_invoice(session, company, status=status)
  return company, invoice_id, await seed_voucher(session, company, accrual_payment_lines(1000))


async def basis_of(session: AsyncSession, invoice_id: UUID) -> tuple[str | None, Any]:
  """(link_basis, link_evidence) of the invoice's one payment row."""
  rows = await session.execute(text("SELECT link_basis, link_evidence FROM supplier_invoice_payments WHERE supplier_invoice_id = :id"), {"id": invoice_id})
  [row] = rows.all()
  return row[0], row[1]


class TestLinkRecordsTheBasis:
  async def test_a_person_names_the_verifikat_user_confirmed(self, session: AsyncSession) -> None:
    company, invoice_id, voucher_id = await pair(session, "registered")
    result = await link_supplier_invoice_to_voucher(session, invoice_id, voucher_id, company.user_id, company.company_id, None, None)
    assert result["ok"] is True
    assert await basis_of(session, invoice_id) == ("user_confirmed", None)

  async def test_an_api_key_names_it_the_caller_asserts_no_person_confirmed(self, session: AsyncSession) -> None:
    company, invoice_id, voucher_id = await pair(session, "registered")
    result = await run_with_actor(
      API_KEY, lambda: link_supplier_invoice_to_voucher(session, invoice_id, voucher_id, company.user_id, company.company_id, None, None)
    )
    assert result["ok"] is True
    assert (await basis_of(session, invoice_id))[0] == "client_asserted"

  @pytest.mark.parametrize("basis", ["rule_ocr_reference", "rule_counterparty", "import_carried_over"])
  async def test_a_door_no_person_chose_the_pair_on_names_its_own_and_it_stays_on_an_api_key(self, session: AsyncSession, basis: str) -> None:
    company, invoice_id, voucher_id = await pair(session, "registered")
    result = await run_with_actor(
      API_KEY, lambda: link_supplier_invoice_to_voucher(session, invoice_id, voucher_id, company.user_id, company.company_id, link_basis=basis)
    )
    assert result["ok"] is True
    assert await basis_of(session, invoice_id) == (basis, None)

  async def test_a_call_that_names_nothing_still_takes_five_positional_arguments(self, session: AsyncSession) -> None:
    company, invoice_id, voucher_id = await pair(session, "registered")
    result = await link_supplier_invoice_to_voucher(session, invoice_id, voucher_id, company.user_id, company.company_id, "En anteckning")
    assert result["ok"] is True
    assert (await basis_of(session, invoice_id))[0] == "user_confirmed"

  @pytest.mark.needs_stub("api.migration_providers.service.commit_provider_migration_followup")
  async def test_the_provider_migrations_settle_phase_records_the_rule_its_plan_names_not_a_person(self, session: AsyncSession) -> None:
    job = await start_provider_import(session, "visma", {"name": "Supplier"}, ["supplier-invoice"])
    await session.execute(
      text("INSERT INTO company_settings (user_id, company_id, accounting_method) VALUES (:u, :c, 'accrual')"), {"u": job.user_id, "c": job.company_id}
    )
    period_id = await insert_fiscal_period(session, job.user_id, job.company_id)
    company = Seeded(job.user_id, job.company_id, period_id)
    # The source's payment verifikat: Dr 2440 125, Cr 1930 125.
    voucher_id = await seed_voucher(session, company, accrual_payment_lines(125), entry_date=date(2026, 2, 5))

    row = {
      "supplier_invoice_number": "LF-1",
      "invoice_date": "2026-01-05",
      "due_date": "2026-02-05",
      "currency": "SEK",
      "subtotal": 100,
      "subtotal_sek": 100,
      "vat_amount": 25,
      "vat_amount_sek": 25,
      "total": 125,
      "total_sek": 125,
      "vat_treatment": "standard_25",
      "status": "registered",
      "remaining_amount": 125,
      "is_credit_note": False,
    }
    item = {
      "sort_order": 1,
      "description": "Test",
      "quantity": 1,
      "unit_price": 100,
      "line_total": 100,
      "account_number": "4000",
      "vat_rate": 0.25,
      "vat_amount": 25,
    }
    chunk = await job.commit("supplier-invoice", row, items=[item], link={"kind": "supplier", "invoiceDate": "2026-01-05", "totalSek": 125})
    assert chunk.target_id is not None, "fixture: invoice was not imported"

    await job.advance()
    await job.follow_up("supplier-invoice")
    await job.advance()
    await job.follow_up("supplier-invoice", payment={"journal_entry_id": str(voucher_id), "link_basis": "rule_counterparty"})
    await job.advance()
    assert await scalar(session, "SELECT phase FROM migration_jobs WHERE id = :id", id=job.job_id) == "settle"
    await job.follow_up("supplier-invoice")

    assert (await job.chunk("supplier-invoice")).state == "done"
    linked = await scalar(session, "SELECT journal_entry_id FROM supplier_invoice_payments WHERE supplier_invoice_id = :id", id=chunk.target_id)
    assert linked == voucher_id, "the source payment was not linked"
    assert (await basis_of(session, chunk.target_id))[0] == "rule_counterparty"


class TestAttachRecordsTheBasis:
  async def test_the_person_who_named_the_pair_user_confirmed(self, session: AsyncSession) -> None:
    company, invoice_id, voucher_id = await pair(session, "paid")
    result = await attach_supplier_invoice_settlement_voucher(session, invoice_id, voucher_id, company.user_id, company.company_id, None, False)
    assert result["ok"] is True
    assert await basis_of(session, invoice_id) == ("user_confirmed", None)

  async def test_the_migrations_linker_names_the_import(self, session: AsyncSession) -> None:
    company, invoice_id, voucher_id = await pair(session, "paid")
    result = await attach_supplier_invoice_settlement_voucher(
      session, invoice_id, voucher_id, company.user_id, company.company_id, link_basis="import_carried_over"
    )
    assert result["ok"] is True
    assert await basis_of(session, invoice_id) == ("import_carried_over", None)


@pytest.mark.parametrize("name", ["link_supplier_invoice_to_voucher", "attach_supplier_invoice_settlement_voucher"])
async def test_no_sql_function_is_left_beside_the_service(session: AsyncSession, name: str) -> None:
  assert await scalar(session, "SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname = :n", n=name) == 0
