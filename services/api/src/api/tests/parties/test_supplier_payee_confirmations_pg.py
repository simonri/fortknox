"""Port of tests/pg/supplier-payee-confirmations.pg.test.ts (5 cases): a person decides on a supplier account an
invoice states (confirmed or rejected), in their own name, in the company they work in.

Fortknox has no client database role and no RLS (PLAN 4.1 step 4), so the insert policy's three conditions are held
where each now lives:

- company_id = current_active_company_id(): the CompanyScoped hook refuses a row for another company
  (CrossTenantWriteError), and leaves other companies' decisions out of every read.
- current_user_can_write() and decided_by = auth.uid(): the door's, POST /supplier-invoices/{id}/payee
  (purchasing.api.07 on banking.api.17's decideSupplierPayee), which lets a writer in and takes the person from the
  session. Those halves are tests of the route, needs_stub until it lands.

Dropped, the grant halves of 'has no update or delete for a browser session': UPDATE and DELETE by the authenticated
role and SELECT by anon were refused by missing grants, not by a trigger.
"""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.companies.scoping import CrossTenantWriteError, company_scope
from api.models.parties import SupplierPayeeConfirmation, SupplierPayeeConfirmationDecision
from api.models.user import User
from api.tests.fixtures.pg import as_user, insert_company, insert_company_member, insert_user, refused, scalar, seed_company, set_active_company
from api.tests.parties.conftest import as_viewer
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PAYEE = "bankgiro:90200001"
ROUTE = pytest.mark.needs_stub("route:POST /api/supplier-invoices/[id]/payee")


@dataclass(frozen=True, slots=True)
class World:
  user_id: UUID
  company_id: UUID
  supplier_id: UUID
  invoice_id: UUID


async def insert_supplier(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  return await scalar(
    session,
    "INSERT INTO suppliers (user_id, company_id, name, bankgiro) VALUES (:u, :c, 'Derome Bygg AB', '5050-1055') RETURNING id",
    u=user_id,
    c=company_id,
  )


async def insert_supplier_invoice(session: AsyncSession, company_id: UUID, user_id: UUID, supplier_id: UUID) -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO supplier_invoices
      (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
       subtotal, vat_amount, total, remaining_amount, status, currency, payee_bankgiro)
    VALUES (:u, :c, :s, 1, 'PC-1', '2026-10-01', '2026-10-31', 800, 200, 1000, 1000, 'approved', 'SEK', '9020-0001') RETURNING id
    """,
    u=user_id,
    c=company_id,
    s=supplier_id,
  )


async def seed_supplier_and_invoice(session: AsyncSession) -> World:
  s = await seed_company(session)
  await set_active_company(session, s.user_id, s.company_id)
  supplier_id = await insert_supplier(session, s.company_id, s.user_id)
  return World(s.user_id, s.company_id, supplier_id, await insert_supplier_invoice(session, s.company_id, s.user_id, supplier_id))


async def decide(session: AsyncSession, w: World, payee_key: str = PAYEE, decision: str = "confirmed", *, card_updated: bool = False) -> UUID:
  """The decision as the server writes it (an MCP approval, the web door)."""
  return await scalar(
    session,
    """
    INSERT INTO supplier_payee_confirmations
      (company_id, supplier_id, payee_key, decision, decided_by, source_supplier_invoice_id, supplier_card_updated)
    VALUES (:c, :s, :key, :decision, :by, :invoice, :card) RETURNING id
    """,
    c=w.company_id,
    s=w.supplier_id,
    key=payee_key,
    decision=decision,
    by=w.user_id,
    invoice=w.invoice_id,
    card=card_updated,
  )


def decision_row(company_id: UUID, supplier_id: UUID, by: UUID, invoice_id: UUID | None, **fields: Any) -> SupplierPayeeConfirmation:
  return SupplierPayeeConfirmation(
    company_id=company_id, supplier_id=supplier_id, payee_key=PAYEE, decided_by=by, source_supplier_invoice_id=invoice_id, **fields
  )


class TestAPersonDecidesOnASupplierAccount:
  async def test_lets_a_writing_member_of_the_active_company_record_a_decision_and_read_it_back(self, session: AsyncSession) -> None:
    w = await seed_supplier_and_invoice(session)
    member = await insert_user(session)
    await insert_company_member(session, w.company_id, member, "member")
    for actor in (w.user_id, member):
      async with as_user(session, actor, w.company_id), company_scope(session, actor, w.company_id):
        session.add(
          decision_row(w.company_id, w.supplier_id, actor, w.invoice_id, decision=SupplierPayeeConfirmationDecision.CONFIRMED, supplier_card_updated=True)
        )
        await session.flush()
        deciders = (await session.execute(select(SupplierPayeeConfirmation.decided_by))).scalars().all()
        assert actor in deciders

  @ROUTE
  async def test_records_the_decision_in_the_name_of_the_person_signed_in(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    supplier_id = await insert_supplier(session, company, user.id)
    invoice_id = await insert_supplier_invoice(session, company, user.id, supplier_id)
    colleague = await insert_user(session)
    await insert_company_member(session, company, colleague, "member")

    response = await client.post(f"/supplier-invoices/{invoice_id}/payee", json={"decision": "confirmed", "decided_by": str(colleague)})

    assert response.status_code == 200, response.text
    row = (
      (
        await session.execute(
          text("SELECT payee_key, decision, decided_by, source_supplier_invoice_id FROM supplier_payee_confirmations WHERE company_id = :c"), {"c": company}
        )
      )
      .mappings()
      .one()
    )
    assert dict(row) == {"payee_key": PAYEE, "decision": "confirmed", "decided_by": user.id, "source_supplier_invoice_id": invoice_id}

  @ROUTE
  async def test_refuses_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    supplier_id = await insert_supplier(session, company, user.id)
    invoice_id = await insert_supplier_invoice(session, company, user.id, supplier_id)
    await as_viewer(session, company, user)

    response = await client.post(f"/supplier-invoices/{invoice_id}/payee", json={"decision": "confirmed"})

    assert response.status_code == 403, response.text
    assert await scalar(session, "SELECT count(*) FROM supplier_payee_confirmations WHERE company_id = :c", c=company) == 0

  async def test_refuses_a_decision_in_a_company_that_is_not_the_active_one(self, session: AsyncSession) -> None:
    w = await seed_supplier_and_invoice(session)
    # The owner of a second company with the first one active cannot write into the second.
    other = await insert_company(session, w.user_id)
    await insert_company_member(session, other, w.user_id, "owner")
    other_supplier = await insert_supplier(session, other, w.user_id)
    async with company_scope(session, w.user_id, w.company_id):
      session.add(decision_row(other, other_supplier, w.user_id, None, decision=SupplierPayeeConfirmationDecision.REJECTED))
      with pytest.raises(CrossTenantWriteError):
        await session.flush()
      session.expunge_all()
    assert await scalar(session, "SELECT count(*) FROM supplier_payee_confirmations WHERE company_id = :c", c=other) == 0

  async def test_hides_a_companys_decisions_from_other_companies(self, session: AsyncSession) -> None:
    w = await seed_supplier_and_invoice(session)
    decision_id = await decide(session, w)
    outsider = await seed_company(session)

    async def visible(user_id: UUID, company_id: UUID) -> list[UUID]:
      async with company_scope(session, user_id, company_id):
        return list((await session.execute(select(SupplierPayeeConfirmation.id))).scalars())

    assert await visible(w.user_id, w.company_id) == [decision_id]
    assert await visible(outsider.user_id, outsider.company_id) == []
    # The server (an MCP approval, a cleanup) writes with no user in the session: a later decision is a second row.
    rejected = await decide(session, w, decision="rejected")
    assert set(await visible(w.user_id, w.company_id)) == {decision_id, rejected}

  async def test_keeps_the_account_key_the_decision_and_the_card_flag_to_their_shapes_and_audits_each_decision(self, session: AsyncSession) -> None:
    w = await seed_supplier_and_invoice(session)
    async with refused(session) as refusal:
      await decide(session, w, "BG 9020-0001")
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "supplier_payee_confirmations_payee_key_check")
    async with refused(session) as refusal:
      await decide(session, w, decision="approved")
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "supplier_payee_confirmations_decision_check")
    async with refused(session) as refusal:
      await decide(session, w, decision="rejected", card_updated=True)
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "supplier_payee_confirmations_check")

    kept = await decide(session, w, "iban:SE4550000000058398257466", card_updated=True)
    audited = await scalar(
      session, "SELECT count(*) FROM audit_log WHERE table_name = 'supplier_payee_confirmations' AND record_id = :id AND action = 'INSERT'", id=kept
    )
    assert audited == 1

  async def test_keeps_a_decision_when_its_invoice_is_removed_and_lets_the_staged_tools_type_into_pending_operations(self, session: AsyncSession) -> None:
    w = await seed_supplier_and_invoice(session)
    decision_id = await decide(session, w)
    await session.execute(text("DELETE FROM supplier_invoices WHERE id = :id"), {"id": w.invoice_id})
    kept = (await session.execute(text("SELECT source_supplier_invoice_id FROM supplier_payee_confirmations WHERE id = :id"), {"id": decision_id})).all()
    assert [r.source_supplier_invoice_id for r in kept] == [None]

    staged = await scalar(
      session,
      """
      INSERT INTO pending_operations (user_id, company_id, operation_type, title)
      VALUES (:u, :c, 'confirm_supplier_payee', 'Godkänn nya bankuppgifter') RETURNING id
      """,
      u=w.user_id,
      c=w.company_id,
    )
    assert staged is not None
