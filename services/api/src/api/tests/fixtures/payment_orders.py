"""Bank payment orders for the pg tests of the payment order triggers (tests/pg/payment-order-settlement and the
payment-orders suites after it).

create_payment_orders is a python_service RPC that banking ports with src/lib/payments/orders/prepare.ts. The kept
triggers these suites pin act on the rows it writes, so `create_order` writes what its INSERT writes for one supplier
invoice order: the payment_orders row in 'draft' (end_to_end_id from the column default, 'ACC' and 32 hex digits) and
its 'created' event. It does not run the RPC's checks (the invoice's state, an order already open, the payee check),
so a case that asserts one of its refusals calls the RPC itself.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID, uuid4

from api.tests.fixtures.pg import Seeded, insert_cash_account, insert_transaction, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SeedStatus = Literal["approved", "submitted_unknown", "awaiting_signature", "awaiting_second_signer", "accepted", "executed"]

DEBTOR_IBAN = "SE3550000000054910000003"


@dataclass(frozen=True, slots=True)
class InvoiceWorld:
  user_id: UUID
  company_id: UUID
  invoice_id: UUID
  cash_account_id: UUID


@dataclass(frozen=True, slots=True)
class CreatedOrder:
  id: UUID
  end_to_end_id: str


async def seed_supplier_invoice(session: AsyncSession, total: Decimal | str = "737.5", seeded: Seeded | None = None) -> InvoiceWorld:
  """A company with an approved SEK supplier invoice of `total` from a bankgiro supplier, and its 1930 cash account."""
  s = seeded or await seed_company(session)
  supplier_id = uuid4()
  await session.execute(
    text("INSERT INTO suppliers (id, user_id, company_id, name, bankgiro) VALUES (:id, :u, :c, 'Derome Bygg AB', '5050-1055')"),
    {"id": supplier_id, "u": s.user_id, "c": s.company_id},
  )
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
         subtotal, vat_amount, total, remaining_amount, status)
      VALUES (:id, :u, :c, :supplier, floor(random() * 1000000)::int, :number, '2026-09-20', '2026-10-20',
              CAST(:total AS numeric) * 0.8, CAST(:total AS numeric) * 0.2, CAST(:total AS numeric), CAST(:total AS numeric), 'approved')
    """),
    {"id": invoice_id, "u": s.user_id, "c": s.company_id, "supplier": supplier_id, "number": f"CD-{str(invoice_id)[:8]}", "total": str(total)},
  )
  cash_account_id = await insert_cash_account(session, s.company_id, "1930")
  await session.execute(text("UPDATE cash_accounts SET iban = :iban WHERE id = :id"), {"id": cash_account_id, "iban": DEBTOR_IBAN})
  return InvoiceWorld(s.user_id, s.company_id, invoice_id, cash_account_id)


async def create_order(session: AsyncSession, world: InvoiceWorld, amount: Decimal | str) -> CreatedOrder:
  """What create_payment_orders writes for one supplier invoice order (see the module docstring)."""
  row = (
    await session.execute(
      text("""
        INSERT INTO payment_orders (
          company_id, user_id, purpose, supplier_invoice_id, status, amount, currency, requested_execution_date,
          cash_account_id, debtor_snapshot, payee_type, payee_bankgiro, payee_name, payee_source,
          reference_type, reference, idempotency_key)
        VALUES (:c, :u, 'supplier_invoice', :invoice, 'draft', round(CAST(:amount AS numeric), 2), 'SEK', '2026-10-20',
                :cash, CAST(:debtor AS jsonb), 'bankgiro', '50501055', 'Derome Bygg AB', 'supplier',
                'ocr', '4400112233', :key)
        RETURNING id, end_to_end_id
      """),
      {
        "c": world.company_id,
        "u": world.user_id,
        "invoice": world.invoice_id,
        "amount": str(amount),
        "cash": world.cash_account_id,
        "debtor": f'{{"iban": "{DEBTOR_IBAN}", "bic": "ESSESESS", "currency": "SEK"}}',
        "key": str(uuid4()),
      },
    )
  ).one()
  await session.execute(
    text("""
      INSERT INTO payment_order_events (company_id, payment_order_id, event_type, to_status, actor_user_id)
      VALUES (:c, :id, 'created', 'draft', :u)
    """),
    {"c": world.company_id, "id": row.id, "u": world.user_id},
  )
  return CreatedOrder(row.id, row.end_to_end_id)


async def move_order(session: AsyncSession, order_id: UUID, status: SeedStatus) -> None:
  """Walk an order from draft to `status` the way the bank flow moves it."""

  async def move(to: str, extra: str = "") -> None:
    await session.execute(text(f"UPDATE payment_orders SET status = '{to}' {extra} WHERE id = :id"), {"id": order_id})

  await move("approved")
  if status == "approved":
    return
  if status == "submitted_unknown":
    await move("submitted", ", provider = 'open_payments', submitted_at = now(), outcome_unknown_at = now()")
    return
  await move("submitted", f", provider = 'open_payments', provider_payment_id = 'pay-{str(order_id)[:8]}', submitted_at = now()")
  await move("accepted" if status == "executed" else status)
  if status == "executed":
    await move("executed", ", executed_at = now()")


async def insert_debit(session: AsyncSession, world: InvoiceWorld, amount: Decimal | str, end_to_end_id: str | None) -> UUID:
  """A bank debit on the invoice's cash account, optionally carrying an end-to-end id."""
  transaction_id = await insert_transaction(session, world.company_id, world.user_id, amount=-Decimal(str(amount)), cash_account_id=world.cash_account_id)
  if end_to_end_id:
    await session.execute(text("UPDATE transactions SET end_to_end_id = :e WHERE id = :id"), {"id": transaction_id, "e": end_to_end_id})
  return transaction_id


async def insert_supplier_payment(session: AsyncSession, world: InvoiceWorld, amount: Decimal | str, transaction_id: UUID | None) -> UUID:
  payment_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO supplier_invoice_payments (id, supplier_invoice_id, payment_date, amount, currency, company_id, user_id, transaction_id)
      VALUES (:id, :invoice, '2026-10-20', CAST(:amount AS numeric), 'SEK', :c, :u, :tx)
    """),
    {"id": payment_id, "invoice": world.invoice_id, "amount": str(amount), "c": world.company_id, "u": world.user_id, "tx": transaction_id},
  )
  return payment_id


async def read_order(session: AsyncSession, order_id: UUID) -> dict[str, Any]:
  row = (
    (
      await session.execute(
        text("""
        SELECT status, supplier_invoice_payment_id, matched_transaction_id, matched_at, executed_at, outcome_unknown_at
        FROM payment_orders WHERE id = :id
      """),
        {"id": order_id},
      )
    )
    .mappings()
    .one()
  )
  return dict(row)
