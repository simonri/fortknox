"""Port of tests/pg/sql-posting-paths-actor.pg.test.ts: Accounted migration 20261016005100_sql_posting_paths_actor. The
four RPCs that post a verifikat themselves forward p_actor_type / p_actor_label to commit_journal_entry, so the
verifikat records committed_actor_* and the audit_log COMMIT row names the same actor instead of falling back to 'user':

- match_batch_allocate (samlingsverifikat)
- create_expense_payout_batch (reimbursement verifikat)
- link_invoice_to_voucher / link_supplier_invoice_to_voucher (the kursdifferens verifikat of a SEK-booked foreign
  invoice)

A caller that passes no actor still works and records NULL.

In Fortknox the four are Python ports (db_objects python_service) that commit through api.bookkeeping.engine, whose
commit_journal_entry reads the actor from the run_with_actor scope (api.bookkeeping.actor_context): p_actor_type /
p_actor_label are that scope, as actorRpcParams sent them (posting-parity-sql-producers reads them the same way). The
service-role calls run on a session with no user (the trusted path, which takes p_user_id); withUserContext is
as_user.

The signature case has no SQL function to inspect: each of the four is asserted absent from public (one definition,
the Python port), and its grants half is dropped (no database roles, PLAN 4.1 step 4).
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import journal_rpc
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.expenses import payout_batch_rpc
from api.invoices import voucher_matching
from api.reconciliation import match_batch_allocate as match_batch_allocate_module
from api.supplier_invoices import voucher_settlement_rpc
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_draft_journal_entry, insert_lines, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_seq = 0


def next_seq() -> int:
  global _seq
  _seq += 1
  return int(uuid4().int % 1_000_000) * 1000 + _seq


async def committed(session: AsyncSession, entry_id: Any) -> dict[str, Any]:
  entry = (
    (
      await session.execute(
        text("SELECT status, commit_method, committed_actor_type, committed_actor_label FROM journal_entries WHERE id = :id"), {"id": entry_id}
      )
    )
    .mappings()
    .one()
  )
  audit = (
    (await session.execute(text("SELECT actor_type, actor_label FROM audit_log WHERE record_id = :id AND action = 'COMMIT'"), {"id": entry_id}))
    .mappings()
    .all()
  )
  return {"entry": dict(entry), "audit": [dict(a) for a in audit]}


async def posted_voucher(session: AsyncSession, s: Seeded, *, debit: str, credit: str, amount: int) -> UUID:
  """A posted verifikat written as the engine does: draft, lines, commit_journal_entry (no actor)."""
  entry_id = await insert_draft_journal_entry(session, s, entry_date=date(2026, 5, 5), description="Betalning")
  await insert_lines(session, entry_id, (Line(debit, debit_amount=amount), Line(credit, credit_amount=amount)))
  await journal_rpc.commit_journal_entry(session, s.company_id, entry_id)
  return entry_id


async def foreign_customer_invoice(session: AsyncSession, s: Seeded) -> UUID:
  customer_id, invoice_id = uuid4(), uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Utländsk Kund AB', 'swedish_business')"),
    {"id": customer_id, "u": s.user_id, "c": s.company_id},
  )
  # 1000 EUR booked at 11.50: the receivable carries 11 500 kr.
  await session.execute(
    text("""
      INSERT INTO invoices
        (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date,
         currency, exchange_rate, subtotal, vat_amount, total, total_sek,
         vat_treatment, vat_rate, status, paid_amount, remaining_amount)
      VALUES (:id, :u, :c, :cust, :n, '2026-04-01', '2026-05-01',
              'EUR', 11.5, 1000, 0, 1000, 11500, 'standard_25', 25, 'sent', 0, 1000)
    """),
    {"id": invoice_id, "u": s.user_id, "c": s.company_id, "cust": customer_id, "n": f"F-{next_seq()}"},
  )
  return invoice_id


async def supplier_invoice(session: AsyncSession, s: Seeded, *, currency: str, total: int, exchange_rate: Decimal | None) -> UUID:
  supplier_id, invoice_id = uuid4(), uuid4()
  await session.execute(
    text("""
      INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country, default_payment_terms, default_currency)
      VALUES (:id, :u, :c, 'Leverantör AB', 'swedish_business', 'SE', 30, :cur)
    """),
    {"id": supplier_id, "u": s.user_id, "c": s.company_id, "cur": currency},
  )
  arrival = next_seq()
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number,
         invoice_date, due_date, received_date, status, currency, exchange_rate,
         subtotal, vat_amount, total, paid_amount, remaining_amount,
         vat_treatment, reverse_charge, is_credit_note)
      VALUES (:id, :u, :c, :sup, :arrival, :number, '2026-04-01', '2026-05-01', '2026-04-01', 'approved', :cur, :rate,
              :total, 0, :total, 0, :total, 'standard_25', false, false)
    """),
    {
      "id": invoice_id,
      "u": s.user_id,
      "c": s.company_id,
      "sup": supplier_id,
      "arrival": arrival,
      "number": f"LF-{arrival}",
      "cur": currency,
      "rate": exchange_rate,
      "total": total,
    },
  )
  return invoice_id


class TestLinkInvoiceToVoucherRecordsTheActor:
  async def test_stamps_committed_actor_and_the_commit_audit_row_from_p_actor_type_and_label(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id = await foreign_customer_invoice(session, s)
    # 11 200 kr received against 11 500 kr booked: 300 kr to 7960.
    voucher_id = await posted_voucher(session, s, debit="1930", credit="1510", amount=11200)

    result = await run_with_actor(
      CommitActor("api_key", "Bokföringsagent"),
      lambda: voucher_matching.link_invoice_to_voucher_rpc(session, invoice_id, voucher_id, s.user_id, s.company_id),
    )
    assert result["ok"] is True
    assert await committed(session, result["fx_journal_entry_id"]) == {
      "entry": {"status": "posted", "commit_method": None, "committed_actor_type": "api_key", "committed_actor_label": "Bokföringsagent"},
      "audit": [{"actor_type": "api_key", "actor_label": "Bokföringsagent"}],
    }

  async def test_records_no_actor_for_the_five_argument_call_an_older_deploy_sends(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id = await foreign_customer_invoice(session, s)
    voucher_id = await posted_voucher(session, s, debit="1930", credit="1510", amount=11200)

    result = await voucher_matching.link_invoice_to_voucher_rpc(session, invoice_id, voucher_id, s.user_id, s.company_id, None)
    assert result["ok"] is True
    assert await committed(session, result["fx_journal_entry_id"]) == {
      "entry": {"status": "posted", "commit_method": None, "committed_actor_type": None, "committed_actor_label": None},
      "audit": [{"actor_type": "user", "actor_label": None}],
    }


class TestLinkSupplierInvoiceToVoucherRecordsTheActor:
  async def test_stamps_committed_actor_from_p_actor_type_and_label(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    supplier_invoice_id = await supplier_invoice(session, s, currency="EUR", total=1000, exchange_rate=Decimal("11.5"))
    # Paid 11 200 kr against an 11 500 kr booked liability: 300 kr to 3960.
    voucher_id = await posted_voucher(session, s, debit="2440", credit="1930", amount=11200)

    result = await run_with_actor(
      CommitActor("mcp_oauth", "Claude"),
      lambda: voucher_settlement_rpc.link_supplier_invoice_to_voucher(session, supplier_invoice_id, voucher_id, s.user_id, s.company_id),
    )
    assert result["ok"] is True
    assert await committed(session, result["fx_journal_entry_id"]) == {
      "entry": {"status": "posted", "commit_method": None, "committed_actor_type": "mcp_oauth", "committed_actor_label": "Claude"},
      "audit": [{"actor_type": "mcp_oauth", "actor_label": "Claude"}],
    }


class TestMatchBatchAllocateRecordsTheActor:
  async def test_stamps_committed_actor_and_the_commit_audit_row(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    supplier_invoice_id = await supplier_invoice(session, s, currency="SEK", total=2000, exchange_rate=None)
    tx_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO transactions (id, user_id, company_id, date, description, amount, currency, category)
        VALUES (:id, :u, :c, '2026-06-05', 'Bank transfer', -2000, 'SEK', 'uncategorized')
      """),
      {"id": tx_id, "u": s.user_id, "c": s.company_id},
    )
    allocations = [{"kind": "supplier_invoice", "supplier_invoice_id": str(supplier_invoice_id), "amount": 2000}]

    async with as_user(session, s.user_id, s.company_id):
      result = await run_with_actor(
        CommitActor("user", "anna@example.se"),
        lambda: match_batch_allocate_module.match_batch_allocate(session, tx_id, allocations, s.company_id),
      )
    assert result["ok"] is True
    assert await committed(session, result["journal_entry_id"]) == {
      "entry": {"status": "posted", "commit_method": None, "committed_actor_type": "user", "committed_actor_label": "anna@example.se"},
      "audit": [{"actor_type": "user", "actor_label": "anna@example.se"}],
    }


class TestCreateExpensePayoutBatchRecordsTheActor:
  async def test_stamps_committed_actor_and_the_commit_audit_row(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_active)
        VALUES (:u, :c, '1930', 'Företagskonto', 1, 'asset', 'debit', true),
               (:u, :c, '2893', 'Skuld till aktieägare', 2, 'liability', 'credit', true)
      """),
      {"u": s.user_id, "c": s.company_id},
    )
    claim_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO expense_claims
          (id, company_id, user_id, claimant_name, description, expense_date, amount_sek, vat_sek, expense_account, liability_account, status)
        VALUES (:id, :c, :u, 'Ägare', 'Kvitto', '2026-08-25', 500, 0, '5410', '2893', 'registered')
      """),
      {"id": claim_id, "c": s.company_id, "u": s.user_id},
    )

    async with as_user(session, s.user_id, s.company_id):
      result = await run_with_actor(
        CommitActor("cron", "cron.test"),
        lambda: payout_batch_rpc.create_expense_payout_batch(session, s.company_id, [str(claim_id)], "2026-08-31", "1930"),
      )
    assert result["ok"] is True
    assert await committed(session, result["journal_entry_id"]) == {
      "entry": {"status": "posted", "commit_method": None, "committed_actor_type": "cron", "committed_actor_label": "cron.test"},
      "audit": [{"actor_type": "cron", "actor_label": "cron.test"}],
    }


class TestSignaturesGrantsAndComments:
  @pytest.mark.parametrize(
    ("name", "port"),
    [
      ("match_batch_allocate", match_batch_allocate_module.match_batch_allocate),
      ("create_expense_payout_batch", payout_batch_rpc.create_expense_payout_batch),
      ("link_invoice_to_voucher", voucher_matching.link_invoice_to_voucher_rpc),
      ("link_supplier_invoice_to_voucher", voucher_settlement_rpc.link_supplier_invoice_to_voucher),
    ],
  )
  async def test_has_one_definition_the_python_port(self, session: AsyncSession, name: str, port: Any) -> None:
    in_sql = (
      await session.execute(text("SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname = :n"), {"n": name})
    ).scalar_one()
    assert in_sql == 0
    assert callable(port)
