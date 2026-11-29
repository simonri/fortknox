"""Port of tests/pg/supplier-payment-batches.pg.test.ts: the supplier_payment_batches tables (migration
20260810160748), the create_supplier_payment_batch RPC (20260827100000, #1503, ported as
api.supplier_invoices.payment_batch_rpc) and the dropped member INSERT policies (20260904121000, #2060).

The constraint cases run against the tables as they did; Accounted's superuser pool is the test's session with no user
in the context, and `withUserContext` is `as_user`. Fortknox has no RLS (PLAN 4.1 step 4), so the policy cases land
on what replaces them:
- reads: tenancy's company_scope over the CompanyScoped models (PLAN 4.2);
- a non-member's write: the kept aa_enforce_company_writer_role trigger, which refuses it with 42501 and a
  "row-level security" message as the policy's WITH CHECK did;
- "items are never updated or deleted" and "INSERT is locked to the RPC" (#2060): no Fortknox module writes the
  tables except the RPC port (header and items) and the cancel/download operations (header only), asserted over
  the source as test_pg_repair_stranded_transactions does for its RPC;
- the policy catalog: no policy exists on either table, and the writers are exactly those;
- the EXECUTE grants: no SQL function of that name is left.

The concurrent-create race and the updated_at touch need transactions that really commit (inside the rolled-back
session now() never moves), so they run on a scratch database of this module's own, the race observing B's real
lock wait (pg_blocking_pids) where the TS waited 150 ms.
"""

import asyncio
import re
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.common.db.postgres import create_async_engine
from api.companies.scoping import company_scope
from api.models.purchasing import SupplierPaymentBatch, SupplierPaymentBatchItem
from api.supplier_invoices.rpc_common import RpcRaise
from api.supplier_invoices.service import create_supplier_payment_batch
from api.tests.banking.pg_world import statement_timeout, wait_blocked
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, refused, seed_company
from api.tests.fixtures.scratch import scratch_database
from api.transactions.payments.batch_operations import PaymentBatchOperationContext, cancel_payment_batch
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

API_ROOT = Path(__file__).resolve().parents[2]

DEBTOR = {
  "name": "Test AB",
  "org_number": "556677-8899",
  "iban": "SE3550000000054910000003",
  "bic": "ESSESESS",
  "bankgiro": None,
  "city": None,
}


async def insert_supplier(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  supplier_id = uuid4()
  await session.execute(
    text("INSERT INTO suppliers (id, user_id, company_id, name, bankgiro) VALUES (:id, :u, :c, 'Derome Bygg AB', '5050-1055')"),
    {"id": supplier_id, "u": user_id, "c": company_id},
  )
  return supplier_id


async def insert_supplier_invoice(session: AsyncSession, company_id: UUID, user_id: UUID, supplier_id: UUID) -> UUID:
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, subtotal, vat_amount, total,
         remaining_amount, status)
      VALUES (:id, :u, :c, :s, floor(random() * 1000000)::int, :number, DATE '2026-06-23', DATE '2026-07-07', 590, 147.5, 737.5, 737.5, 'approved')
    """),
    {"id": invoice_id, "u": user_id, "c": company_id, "s": supplier_id, "number": f"CD-{str(invoice_id)[:8]}"},
  )
  return invoice_id


async def insert_batch(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  batch_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO supplier_payment_batches (id, company_id, user_id, format, total_amount, item_count, msg_id, debtor_snapshot)
      VALUES (:id, :c, :u, 'pain001', 737.5, 1, :msg_id,
              '{"name":"Test AB","org_number":"556677-8899","iban":"SE3550000000054910000003","bic":"ESSESESS"}')
    """),
    {"id": batch_id, "c": company_id, "u": user_id, "msg_id": f"ACCOUNTED-5566778899-B{str(batch_id)[:8]}"},
  )
  return batch_id


_BANKGIRO = object()


async def insert_item(
  session: AsyncSession, batch_id: UUID, company_id: UUID, supplier_invoice_id: UUID, *, payee_type: str = "bankgiro", payee_bankgiro: Any = _BANKGIRO
) -> UUID:
  item_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO supplier_payment_batch_items
        (id, batch_id, company_id, supplier_invoice_id, amount, payment_date, payee_type, payee_bankgiro, payee_name, reference_type, reference)
      VALUES (:id, :b, :c, :i, 737.5, DATE '2026-08-15', :payee_type, :payee_bankgiro, 'Derome Bygg AB', 'invoice_number', 'CD3014794407')
    """),
    {
      "id": item_id,
      "b": batch_id,
      "c": company_id,
      "i": supplier_invoice_id,
      "payee_type": payee_type,
      "payee_bankgiro": "50501055" if payee_bankgiro is _BANKGIRO else payee_bankgiro,
    },
  )
  return item_id


@dataclass(frozen=True, slots=True)
class World:
  user_id: UUID
  company_id: UUID
  supplier_id: UUID
  invoice_id: UUID
  batch_id: UUID = field(default_factory=uuid4)
  item_id: UUID = field(default_factory=uuid4)


async def seed_invoice_only(session: AsyncSession) -> World:
  """A company with one approved supplier invoice; batch_id and item_id are fresh ids no row has yet."""
  seeded = await seed_company(session)
  supplier_id = await insert_supplier(session, seeded.company_id, seeded.user_id)
  invoice_id = await insert_supplier_invoice(session, seeded.company_id, seeded.user_id, supplier_id)
  return World(seeded.user_id, seeded.company_id, supplier_id, invoice_id)


async def seed_batch_with_item(session: AsyncSession) -> World:
  w = await seed_invoice_only(session)
  batch_id = await insert_batch(session, w.company_id, w.user_id)
  item_id = await insert_item(session, batch_id, w.company_id, w.invoice_id)
  return replace(w, batch_id=batch_id, item_id=item_id)


def items_payload(invoice_id: UUID | str, **overrides: Any) -> list[dict[str, Any]]:
  return [
    {
      "supplier_invoice_id": str(invoice_id),
      "amount": Decimal("737.5"),
      "payment_date": "2099-08-20",
      "payee_type": "bankgiro",
      "payee_bankgiro": "50501055",
      "payee_plusgiro": None,
      "payee_clearing": None,
      "payee_account": None,
      "payee_name": "Derome Bygg AB",
      "payee_city": None,
      "reference_type": "invoice_number",
      "reference": "CD3014794407",
      **overrides,
    }
  ]


def msg_id_for(batch_id: UUID) -> str:
  return f"ACCOUNTED-5566778899-B{batch_id.hex[:8].upper()}"


async def call_rpc(
  session: AsyncSession, company_id: UUID, batch_id: UUID, items: list[dict[str, Any]], *, confirm: bool = False, user_id: UUID | None = None
) -> dict[str, Any]:
  result = await create_supplier_payment_batch(session, company_id, str(batch_id), "pain001", msg_id_for(batch_id), DEBTOR, items, confirm, user_id)
  assert result is not None
  return result


async def count_batches(session: AsyncSession, batch_id: UUID) -> int:
  return (await session.execute(text("SELECT count(*) FROM supplier_payment_batches WHERE id = :id"), {"id": batch_id})).scalar_one()


async def count_items(session: AsyncSession, batch_id: UUID) -> int:
  return (await session.execute(text("SELECT count(*) FROM supplier_payment_batch_items WHERE batch_id = :id"), {"id": batch_id})).scalar_one()


async def seed_member(session: AsyncSession, company_id: UUID) -> UUID:
  """A plain 'member' (not the owner seed_company creates): the least-privileged role the RPC still accepts as a writer."""
  user_id = await insert_user(session)
  await insert_company_member(session, company_id, user_id, "member")
  return user_id


async def cancel_as(session: AsyncSession, user_id: UUID, company_id: UUID, batch_id: UUID) -> Any:
  """The member's cancel: the cancel route's compare-and-set (batch_operations.cancel_payment_batch), as that user."""
  async with as_user(session, user_id, company_id):
    return await cancel_payment_batch(PaymentBatchOperationContext(session=session, company_id=company_id, user_id=user_id), str(batch_id), dry_run=False)


_WRITE = re.compile(r"\b(INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(?:public\.)?(supplier_payment_batch_items|supplier_payment_batches)\b", re.IGNORECASE)
_ORM_WRITE = re.compile(
  r"\b(insert|update|delete)\(\s*(SupplierPaymentBatchItem|SupplierPaymentBatch)\b|(?<!class )\b(SupplierPaymentBatchItem|SupplierPaymentBatch)\("
)


def table_writers() -> set[tuple[str, str, str]]:
  """Every (module, statement, table) that writes the two tables outside the tests, as SQL text or through the ORM."""
  found: set[tuple[str, str, str]] = set()
  for path in API_ROOT.rglob("*.py"):
    rel = path.relative_to(API_ROOT)
    if "tests" in rel.parts:
      continue
    source = path.read_text(encoding="utf-8")
    for match in _WRITE.finditer(source):
      found.add((str(rel), re.sub(r"\s+", " ", match.group(1).upper()), match.group(2).lower()))
    for match in _ORM_WRITE.finditer(source):
      found.add((str(rel), (match.group(1) or "construct").upper(), match.group(2) or match.group(3)))
  return found


EXPECTED_WRITERS = {
  ("supplier_invoices/payment_batch_rpc.py", "INSERT INTO", "supplier_payment_batches"),
  ("supplier_invoices/payment_batch_rpc.py", "INSERT INTO", "supplier_payment_batch_items"),
  ("transactions/payments/batch_operations.py", "UPDATE", "supplier_payment_batches"),
}


# ── supplier_payment_batches RLS ───────────────────────────────────────────────────────────────────────────────────


class TestScoping:
  async def test_isolates_batches_and_items_to_company_members(self, session: AsyncSession) -> None:
    w = await seed_batch_with_item(session)
    stranger = await insert_user(session)

    async with company_scope(session, w.user_id, w.company_id):
      assert len((await session.execute(select(SupplierPaymentBatch.id).where(SupplierPaymentBatch.id == w.batch_id))).all()) == 1
      assert len((await session.execute(select(SupplierPaymentBatchItem.id).where(SupplierPaymentBatchItem.id == w.item_id))).all()) == 1
    async with company_scope(session, stranger, w.company_id):
      assert (await session.execute(select(SupplierPaymentBatch.id).where(SupplierPaymentBatch.id == w.batch_id))).all() == []
      assert (await session.execute(select(SupplierPaymentBatchItem.id).where(SupplierPaymentBatchItem.id == w.item_id))).all() == []

  async def test_blocks_a_stranger_from_inserting_into_another_company(self, session: AsyncSession) -> None:
    w = await seed_batch_with_item(session)
    stranger = await insert_user(session)

    async with as_user(session, stranger):
      async with refused(session, "row-level security") as refusal:
        await session.execute(
          text("""
            INSERT INTO supplier_payment_batches (company_id, user_id, format, total_amount, item_count, msg_id, debtor_snapshot)
            VALUES (:c, :u, 'pain001', 1, 1, 'X', '{}')
          """),
          {"c": w.company_id, "u": stranger},
        )
    assert refusal.sqlstate == "42501"

  async def test_lets_a_member_cancel_a_batch_but_never_update_or_delete_items(self, session: AsyncSession) -> None:
    w = await seed_batch_with_item(session)

    outcome = await cancel_as(session, w.user_id, w.company_id, w.batch_id)
    assert outcome.ok is True
    assert outcome.data["status"] == "cancelled"

    # Items are immutable snapshots: no Fortknox module updates or deletes them (the TS: no UPDATE/DELETE policies).
    assert {(m, s) for m, s, table in table_writers() if table == "supplier_payment_batch_items" and s != "INSERT INTO"} == set()
    assert await count_items(session, w.batch_id) == 1


# ── supplier_payment_batches constraints ───────────────────────────────────────────────────────────────────────────


class TestConstraints:
  async def test_fk_restrict_keeps_an_invoice_referenced_by_a_batch_item_undeletable(self, session: AsyncSession) -> None:
    w = await seed_batch_with_item(session)

    async with refused(session, "violates foreign key constraint"):
      await session.execute(text("DELETE FROM supplier_invoices WHERE id = :id"), {"id": w.invoice_id})

    # Removing the batch cascades the item away, after which the invoice can go.
    await session.execute(text("DELETE FROM supplier_payment_batches WHERE id = :id"), {"id": w.batch_id})
    await session.execute(text("DELETE FROM supplier_invoices WHERE id = :id"), {"id": w.invoice_id})

  async def test_payee_fields_match_rejects_a_payee_type_without_its_fields(self, session: AsyncSession) -> None:
    w = await seed_batch_with_item(session)
    other_invoice = await insert_supplier_invoice(session, w.company_id, w.user_id, w.supplier_id)

    async with refused(session, "payee_fields_match"):
      await insert_item(session, w.batch_id, w.company_id, other_invoice, payee_type="bankgiro", payee_bankgiro=None)
    async with refused(session, "payee_fields_match"):
      await insert_item(session, w.batch_id, w.company_id, other_invoice, payee_type="bank_account", payee_bankgiro=None)

  async def test_rejects_the_same_invoice_twice_in_one_batch(self, session: AsyncSession) -> None:
    w = await seed_batch_with_item(session)

    async with refused(session, "uq_supplier_payment_batch_invoice"):
      await insert_item(session, w.batch_id, w.company_id, w.invoice_id)

  async def test_rejects_amounts_and_counts_outside_their_checks(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    insert = """
      INSERT INTO supplier_payment_batches (company_id, user_id, format, total_amount, item_count, msg_id, debtor_snapshot)
      VALUES (:c, :u, :format, :total, 1, 'X', '{}')
    """

    async with refused(session, "total_amount"):
      await session.execute(text(insert), {"c": seeded.company_id, "u": seeded.user_id, "format": "pain001", "total": 0})
    async with refused(session, "format"):
      await session.execute(text(insert), {"c": seeded.company_id, "u": seeded.user_id, "format": "swish", "total": 1})

  async def test_rejects_an_item_whose_company_differs_from_its_batch_or_invoice(self, session: AsyncSession) -> None:
    w = await seed_batch_with_item(session)
    other = await seed_company(session)
    other_supplier = await insert_supplier(session, other.company_id, other.user_id)
    other_invoice = await insert_supplier_invoice(session, other.company_id, other.user_id, other_supplier)

    # Batch in w's company, invoice + company_id from the other company: the composite FK on (batch_id, company_id).
    async with refused(session, "fk_supplier_payment_batch_items_batch"):
      await insert_item(session, w.batch_id, other.company_id, other_invoice)
    # Invoice from the other company under w's company_id: the composite FK on (supplier_invoice_id, company_id).
    async with refused(session, "fk_supplier_payment_batch_items_invoice"):
      await insert_item(session, w.batch_id, w.company_id, other_invoice)

  async def test_keeps_batches_immutable_outside_lifecycle_and_download_metadata(self, session: AsyncSession) -> None:
    w = await seed_batch_with_item(session)

    async def update(assignments: str, **params: Any) -> None:
      await session.execute(text(f"UPDATE supplier_payment_batches SET {assignments} WHERE id = :id"), {"id": w.batch_id, **params})

    async with refused(session, "immutable snapshots"):
      await update("total_amount = 999")
    async with refused(session, "immutable snapshots"):
      await update("msg_id = 'REWRITTEN'")
    # Cancellation metadata cannot be written outside the transition.
    async with refused(session, "cancelled_at may only be set"):
      await update("cancelled_at = now()")

    # The sanctioned transition works, and cannot be reversed. The canceller is deliberately NOT the batch owner:
    # deleting the owner would CASCADE the batch away, and the SET NULL assertion below needs it to survive.
    canceller = await insert_user(session)
    await update("status = 'cancelled', cancelled_at = now(), cancelled_by = :u", u=canceller)
    async with refused(session, "created -> cancelled"):
      await update("status = 'created'")

    # Audit data on a cancelled batch cannot be rewritten to another user...
    other_user = await insert_user(session)
    async with refused(session, "cancelled_by may only be set"):
      await update("cancelled_by = :u", u=other_user)

    # ...but the FK's ON DELETE SET NULL path must stay open: deleting the cancelling user's account nulls the
    # reference through this trigger.
    await session.execute(text("DELETE FROM users WHERE id = :id"), {"id": canceller})
    cancelled_by = (await session.execute(text("SELECT cancelled_by FROM supplier_payment_batches WHERE id = :id"), {"id": w.batch_id})).scalar_one()
    assert cancelled_by is None


# ── create_supplier_payment_batch RPC (#1503) ──────────────────────────────────────────────────────────────────────


class TestCreateRpc:
  async def test_creates_header_and_items_for_an_authenticated_member_and_returns_the_batch_row(self, session: AsyncSession) -> None:
    w = await seed_invoice_only(session)
    batch_id = uuid4()

    async with as_user(session, w.user_id):
      result = await call_rpc(session, w.company_id, batch_id, items_payload(w.invoice_id))
    items = await count_items(session, batch_id)

    assert result["ok"] is True
    batch = result["batch"]
    assert batch["id"] == str(batch_id)
    assert batch["company_id"] == str(w.company_id)
    assert batch["user_id"] == str(w.user_id)
    assert batch["status"] == "created"
    assert batch["format"] == "pain001"
    assert batch["currency"] == "SEK"
    assert batch["item_count"] == 1
    assert Decimal(str(batch["total_amount"])) == Decimal("737.5")
    assert batch["msg_id"] == msg_id_for(batch_id)
    assert batch["debtor_snapshot"] == DEBTOR
    assert isinstance(batch["created_at"], str)
    assert items == 1

  async def test_rechecks_active_batches_inside_the_transaction_and_honors_the_confirmation(self, session: AsyncSession) -> None:
    # seed_batch_with_item leaves an active ('created') batch on invoice_id.
    w = await seed_batch_with_item(session)
    batch_id = uuid4()

    async with as_user(session, w.user_id):
      refused_result = await call_rpc(session, w.company_id, batch_id, items_payload(w.invoice_id))
    assert refused_result == {"ok": False, "code": "already_batched", "details": [{"id": str(w.invoice_id), "batch_id": str(w.batch_id)}]}
    assert await count_batches(session, batch_id) == 0

    async with as_user(session, w.user_id):
      confirmed = await call_rpc(session, w.company_id, batch_id, items_payload(w.invoice_id), confirm=True)
    assert confirmed["ok"] is True

  async def test_refuses_under_the_lock_when_the_invoice_is_no_longer_payable_or_the_amount_exceeds_remaining(self, session: AsyncSession) -> None:
    w = await seed_invoice_only(session)

    await session.execute(text("UPDATE supplier_invoices SET status = 'paid' WHERE id = :id"), {"id": w.invoice_id})
    async with as_user(session, w.user_id):
      not_payable = await call_rpc(session, w.company_id, uuid4(), items_payload(w.invoice_id))
    assert not_payable == {"ok": False, "code": "ineligible", "details": [{"id": str(w.invoice_id), "reason": "not_payable"}]}

    await session.execute(text("UPDATE supplier_invoices SET status = 'approved', remaining_amount = 100 WHERE id = :id"), {"id": w.invoice_id})
    async with as_user(session, w.user_id):
      excessive = await call_rpc(session, w.company_id, uuid4(), items_payload(w.invoice_id))
    assert excessive == {"ok": False, "code": "amount_exceeds_remaining", "details": [{"id": str(w.invoice_id)}]}

    async with as_user(session, w.user_id):
      ghost = await call_rpc(session, w.company_id, uuid4(), items_payload(uuid4()))
    assert ghost["ok"] is False
    assert ghost["code"] == "ineligible"
    assert len(ghost["details"]) == 1
    assert ghost["details"][0]["reason"] == "not_found"

  async def test_rolls_the_header_back_with_the_items_on_a_constraint_violation(self, session: AsyncSession) -> None:
    w = await seed_invoice_only(session)
    batch_id = uuid4()

    # No user in the context: the guard is bypassed and user_id supplies the actor. The item violates payee_fields_match.
    # No savepoint of the test's own: only the RPC's keeps the header out and the transaction usable for the counts.
    with pytest.raises(DBAPIError, match="payee_fields_match"):
      await call_rpc(session, w.company_id, batch_id, items_payload(w.invoice_id, payee_bankgiro=None), user_id=w.user_id)

    assert await count_batches(session, batch_id) == 0
    assert await count_items(session, batch_id) == 0

  async def test_raises_42501_for_a_non_member_and_pins_the_actor_to_the_signed_in_user(self, session: AsyncSession) -> None:
    w = await seed_invoice_only(session)
    stranger = await insert_user(session)

    async with as_user(session, stranger):
      with pytest.raises(RpcRaise) as guard:
        await call_rpc(session, w.company_id, uuid4(), items_payload(w.invoice_id))
    assert guard.value.sqlstate == "42501"

    # A signed-in owner passing user_id = stranger still owns the batch.
    async with as_user(session, w.user_id):
      spoofed = await call_rpc(session, w.company_id, uuid4(), items_payload(w.invoice_id), user_id=stranger)
    assert spoofed["ok"] is True
    assert spoofed["batch"]["user_id"] == str(w.user_id)

  async def test_is_no_sql_function_any_more(self, session: AsyncSession) -> None:
    # Fortknox form of 'is executable by authenticated and service_role but not anon': no roles or grants (PLAN 4.1
    # step 4); the RPC is the Python port, and no SQL function of that name is left for anyone to call.
    count = (await session.execute(text("SELECT count(*) FROM pg_proc WHERE proname = 'create_supplier_payment_batch'"))).scalar_one()
    assert count == 0


# ── INSERT locked to the RPC (#2060) ───────────────────────────────────────────────────────────────────────────────


class TestInsertLockedToTheRpc:
  async def test_leaves_no_policy_and_exactly_the_rpc_and_the_lifecycle_updates_as_writers(self, session: AsyncSession) -> None:
    policies = (
      await session.execute(text("SELECT count(*) FROM pg_policies WHERE tablename IN ('supplier_payment_batches', 'supplier_payment_batch_items')"))
    ).scalar_one()
    assert policies == 0
    assert table_writers() == EXPECTED_WRITERS

  async def test_refuses_a_direct_insert_into_supplier_payment_batches(self) -> None:
    # The member's and the owner's direct INSERT: no Fortknox module inserts a batch header except the RPC port.
    assert {m for m, s, table in table_writers() if table == "supplier_payment_batches" and s == "INSERT INTO"} == {"supplier_invoices/payment_batch_rpc.py"}

  async def test_refuses_a_direct_insert_into_supplier_payment_batch_items(self) -> None:
    assert {m for m, s, table in table_writers() if table == "supplier_payment_batch_items"} == {"supplier_invoices/payment_batch_rpc.py"}

  async def test_still_creates_through_the_rpc_and_cancels_for_a_plain_member(self, session: AsyncSession) -> None:
    w = await seed_invoice_only(session)
    member = await seed_member(session, w.company_id)
    batch_id = uuid4()

    async with as_user(session, member):
      result = await call_rpc(session, w.company_id, batch_id, items_payload(w.invoice_id))
    items = await count_items(session, batch_id)
    cancel = await cancel_as(session, member, w.company_id, batch_id)
    async with company_scope(session, member, w.company_id):
      visible = (await session.execute(select(SupplierPaymentBatch.status).where(SupplierPaymentBatch.id == batch_id))).scalars().all()

    assert result["ok"] is True
    assert result["batch"]["id"] == str(batch_id)
    assert result["batch"]["user_id"] == str(member)
    assert items == 1
    assert cancel.ok is True
    assert visible == ["cancelled"]


# ── Transactions that really commit ────────────────────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "supplier_payment_batches") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  engine = create_async_engine(dsn=scratch_url, application_name="test_supplier_payment_batches", pool_size=4, pool_recycle=-1)
  try:
    yield engine
  finally:
    await engine.dispose()


class TestCommitted:
  async def test_touches_updated_at_on_batch_update(self, scratch_engine: AsyncEngine) -> None:
    async with AsyncSession(scratch_engine, expire_on_commit=False) as seed:
      w = await seed_batch_with_item(seed)
      await seed.commit()

    async with AsyncSession(scratch_engine) as s:
      before = (await s.execute(text("SELECT updated_at FROM supplier_payment_batches WHERE id = :id"), {"id": w.batch_id})).scalar_one()
      await s.rollback()
      await asyncio.sleep(0.02)
      await s.execute(text("UPDATE supplier_payment_batches SET download_count = download_count + 1 WHERE id = :id"), {"id": w.batch_id})
      await s.commit()
      after = (await s.execute(text("SELECT updated_at FROM supplier_payment_batches WHERE id = :id"), {"id": w.batch_id})).scalar_one()
    assert after > before

  async def test_serializes_two_concurrent_creates_on_the_same_invoice_the_loser_gets_already_batched(self, scratch_engine: AsyncEngine) -> None:
    async with AsyncSession(scratch_engine, expire_on_commit=False) as seed:
      w = await seed_invoice_only(seed)
      await seed.commit()
    batch_a, batch_b = uuid4(), uuid4()

    async with AsyncSession(scratch_engine, expire_on_commit=False) as a, AsyncSession(scratch_engine, expire_on_commit=False) as b:
      result_a = await call_rpc(a, w.company_id, batch_a, items_payload(w.invoice_id), user_id=w.user_id)
      assert result_a["ok"] is True

      # B starts while A holds the FOR UPDATE lock on the invoice: it must block rather than pass the check and land
      # a second active batch.
      await statement_timeout(b, "10s")
      pid_b = (await b.execute(text("SELECT pg_backend_pid()"))).scalar_one()
      pending_b = asyncio.create_task(call_rpc(b, w.company_id, batch_b, items_payload(w.invoice_id), user_id=w.user_id))
      await wait_blocked(scratch_engine, pid_b)
      assert not pending_b.done()

      await a.commit()

      result_b = await pending_b
      assert result_b == {"ok": False, "code": "already_batched", "details": [{"id": str(w.invoice_id), "batch_id": str(batch_a)}]}
      await b.rollback()

    async with AsyncSession(scratch_engine) as check:
      assert await count_batches(check, batch_b) == 0
      # With explicit consent a second active batch is allowed.
      confirmed = await call_rpc(check, w.company_id, uuid4(), items_payload(w.invoice_id), confirm=True, user_id=w.user_id)
      assert confirmed["ok"] is True
