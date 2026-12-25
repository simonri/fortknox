"""Port of tests/pg/payment-orders-skattekonto.pg.test.ts (20261016180000_payment_orders_skattekonto.sql, 20261027051717):
the widened purpose and payee source, the CHECK that pins a skattekonto order to Skatteverket's bankgiro and an OCR
number, the one open skattekonto order per company and execution day (a same-day addition is added to the order nobody
signed), create_skattekonto_payment_order (its payee set by the function, the 'created' event, idempotent replay and its
mismatch, the payload refusals, the write-role and sandbox guards), the claim accepting a tax order unchanged, and
release_payment_order (directly and through the stale-claim sweep) sending one back to approved instead of cancelling it
as invoice_missing.

The RPCs are banking's python_service functions (api.transactions.payments).

Dropped under PLAN 4.1 step 4 (no client database roles): the EXECUTE grants, the second half of 'refuses a viewer, a
non-member and any browser session'.
"""

import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.payment_orders import DEBTOR_IBAN
from api.tests.fixtures.pg import insert_cash_account, insert_company_member, insert_user, refused, scalar, seed_company
from api.transactions.payments.create_orders import create_payment_orders, create_skattekonto_payment_order
from api.transactions.payments.order_claim import claim_payment_orders_for_signing
from api.transactions.payments.order_release import release_payment_order
from api.transactions.payments.order_sync import sweep_stale_payment_order_claims
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

DEBTOR = {"iban": DEBTOR_IBAN, "bic": "ESSESESS", "name": "Företagskonto", "currency": "SEK", "bank_name": "SEB"}
OCR = "1655446688087"
INSTRUCTION = "payment_orders_skattekonto_instruction"


@dataclass(frozen=True, slots=True)
class TaxPayer:
  user_id: UUID
  company_id: UUID
  cash_account_id: UUID


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await session.execute(text(sql), params)


async def rows(session: AsyncSession, sql: str, **params: Any) -> list[dict[str, Any]]:
  return [dict(row) for row in (await session.execute(text(sql), params)).mappings()]


def outcome(result: dict[str, Any]) -> tuple[Any, Any]:
  return result["ok"], result.get("code")


async def seed_tax_payer(session: AsyncSession) -> TaxPayer:
  s = await seed_company(session)
  cash_account_id = await insert_cash_account(session, s.company_id, "1930", source="enable_banking")
  await run(session, "UPDATE cash_accounts SET iban = :iban WHERE id = :id", iban=DEBTOR_IBAN, id=cash_account_id)
  return TaxPayer(s.user_id, s.company_id, cash_account_id)


async def create_tax_order(
  session: AsyncSession,
  ctx: TaxPayer,
  *,
  amount: str = "15000.5",
  reference: str | None = OCR,
  idempotency_key: str | None = "fresh",
  user_id: UUID | None = None,
  day: str = "2026-11-11",
) -> dict[str, Any]:
  key = str(uuid4()) if idempotency_key == "fresh" else idempotency_key
  return await create_skattekonto_payment_order(
    session, ctx.company_id, ctx.cash_account_id, DEBTOR, Decimal(amount), day, reference, key, user_id or ctx.user_id
  )


async def created_tax_order(session: AsyncSession, ctx: TaxPayer) -> UUID:
  result = await create_tax_order(session, ctx)
  assert result["ok"] is True, result
  return UUID(str(result["order"]["id"]))


async def set_status(session: AsyncSession, order_id: UUID, status: str, extra: str = "") -> None:
  await run(session, f"UPDATE payment_orders SET status = :s {extra} WHERE id = :id", id=order_id, s=status)


async def claim(session: AsyncSession, ctx: TaxPayer, order_id: UUID) -> dict[str, Any]:
  return await claim_payment_orders_for_signing(session, ctx.company_id, [order_id], "open_payments", ctx.user_id)


async def count_orders(session: AsyncSession, ctx: TaxPayer) -> int:
  return await scalar(session, "SELECT count(*) FROM payment_orders WHERE company_id = :c", c=ctx.company_id)


async def supplier_order(session: AsyncSession, ctx: TaxPayer, idempotency_key: str | None = None) -> UUID:
  """A supplier invoice order in the same company, through create_payment_orders."""
  supplier_id, invoice_id = uuid4(), uuid4()
  await run(
    session,
    "INSERT INTO suppliers (id, user_id, company_id, name, bankgiro) VALUES (:id, :u, :c, 'Derome Bygg AB', '5050-1055')",
    id=supplier_id,
    u=ctx.user_id,
    c=ctx.company_id,
  )
  await run(
    session,
    """
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
         subtotal, vat_amount, total, remaining_amount, status, currency)
      VALUES (:id, :u, :c, :supplier, floor(random() * 1000000)::int, :number, '2026-09-20', '2026-10-20',
              590, 147.5, 737.5, 737.5, 'approved', 'SEK')
    """,
    id=invoice_id,
    u=ctx.user_id,
    c=ctx.company_id,
    supplier=supplier_id,
    number=f"CD-{str(invoice_id)[:8]}",
  )
  payload = {
    "supplier_invoice_id": str(invoice_id),
    "amount": Decimal("737.5"),
    "currency": "SEK",
    "requested_execution_date": "2026-10-20",
    "cash_account_id": str(ctx.cash_account_id),
    "debtor_snapshot": DEBTOR,
    "payee_type": "bankgiro",
    "payee_bankgiro": "50501055",
    "payee_name": "Derome Bygg AB",
    "payee_source": "supplier",
    "reference_type": "ocr",
    "reference": "4400112233",
    "idempotency_key": idempotency_key or str(uuid4()),
  }
  result = await create_payment_orders(session, ctx.company_id, [payload], ctx.user_id)
  assert result["ok"] is True, result
  return UUID(str(result["orders"][0]["id"]))


async def insert_order(
  session: AsyncSession, ctx: TaxPayer, *, purpose: str = "skattekonto", source: str = "skatteverket", supplier_invoice_id: UUID | None = None
) -> None:
  """A writer that skips the function."""
  await run(
    session,
    """
      INSERT INTO payment_orders
        (company_id, user_id, purpose, supplier_invoice_id, amount, requested_execution_date, cash_account_id, debtor_snapshot,
         payee_type, payee_bankgiro, payee_name, payee_source, reference_type, reference, idempotency_key)
      VALUES (:c, :u, :purpose, :invoice, 10, '2026-11-11', :cash, CAST(:debtor AS jsonb),
              'bankgiro', '50501055', 'Skatteverket', :source, 'ocr', :ocr, :key)
    """,
    c=ctx.company_id,
    u=ctx.user_id,
    purpose=purpose,
    invoice=supplier_invoice_id,
    cash=ctx.cash_account_id,
    debtor=json.dumps(DEBTOR),
    source=source,
    ocr=OCR,
    key=str(uuid4()),
  )


class TestCreateSkattekontoPaymentOrder:
  async def test_creates_a_draft_to_skatteverket_that_the_function_itself_addresses_with_a_created_event(self, session: AsyncSession) -> None:
    ctx = await seed_tax_payer(session)
    order_id = await created_tax_order(session, ctx)

    order = await rows(
      session,
      """
        SELECT purpose, supplier_invoice_id, status, amount::text, currency, requested_execution_date::text AS date,
               payee_type, payee_bankgiro, payee_name, payee_source, payee_check, reference_type, reference, user_id,
               end_to_end_id ~ '^ACC[0-9a-f]{32}$' AS has_end_to_end_id
          FROM payment_orders WHERE id = :id
      """,
      id=order_id,
    )
    assert order == [
      {
        "purpose": "skattekonto",
        "supplier_invoice_id": None,
        "status": "draft",
        "amount": "15000.50",
        "currency": "SEK",
        "date": "2026-11-11",
        "payee_type": "bankgiro",
        "payee_bankgiro": "50501055",
        "payee_name": "Skatteverket",
        "payee_source": "skatteverket",
        "payee_check": "known",
        "reference_type": "ocr",
        "reference": OCR,
        "user_id": ctx.user_id,
        "has_end_to_end_id": True,
      }
    ]
    events = await rows(session, "SELECT event_type, to_status, actor_user_id FROM payment_order_events WHERE payment_order_id = :id", id=order_id)
    assert events == [{"event_type": "created", "to_status": "draft", "actor_user_id": ctx.user_id}]

  async def test_rounds_the_amount_to_ore(self, session: AsyncSession) -> None:
    result = await create_tax_order(session, await seed_tax_payer(session), amount="1234.567")
    assert Decimal(str(result["order"]["amount"])) == Decimal("1234.57")

  async def test_returns_the_existing_order_when_an_idempotency_key_is_replayed_and_refuses_a_key_a_supplier_payment_used(
    self, session: AsyncSession
  ) -> None:
    ctx = await seed_tax_payer(session)
    first = await create_tax_order(session, ctx, idempotency_key="skv-replay-1")
    second = await create_tax_order(session, ctx, idempotency_key="skv-replay-1", amount="99")
    assert first["ok"] is True
    assert second["ok"] is True
    assert second["order"]["id"] == first["order"]["id"]
    assert await count_orders(session, ctx) == 1

    other = await seed_tax_payer(session)
    supplier = await supplier_order(session, other, "shared-key")
    refusal = await create_tax_order(session, other, idempotency_key="shared-key")
    assert outcome(refusal) == (False, "idempotency_mismatch")
    assert refusal["details"]["payment_order_id"] == str(supplier)

  async def test_refuses_an_amount_of_zero_or_less_a_reference_that_is_not_an_ocr_number_and_a_missing_key(self, session: AsyncSession) -> None:
    ctx = await seed_tax_payer(session)
    refused_inputs: tuple[dict[str, Any], ...] = (
      {"amount": "0"},
      {"amount": "-10"},
      {"amount": "0.004"},
      {"reference": "1655-9547"},
      {"reference": None},
      {"idempotency_key": None},
    )
    for overrides in refused_inputs:
      assert outcome(await create_tax_order(session, ctx, **overrides)) == (False, "invalid_payload"), overrides
    assert await count_orders(session, ctx) == 0

  async def test_refuses_a_sandbox_company_even_when_called_directly(self, session: AsyncSession) -> None:
    ctx = await seed_tax_payer(session)
    await run(
      session,
      """INSERT INTO company_settings (user_id, company_id, is_sandbox) VALUES (:u, :c, true)
         ON CONFLICT (company_id) DO UPDATE SET is_sandbox = true""",
      u=ctx.user_id,
      c=ctx.company_id,
    )
    assert outcome(await create_tax_order(session, ctx)) == (False, "sandbox")
    assert await count_orders(session, ctx) == 0

  async def test_refuses_a_viewer_and_a_non_member(self, session: AsyncSession) -> None:
    ctx = await seed_tax_payer(session)
    viewer = await insert_user(session)
    await insert_company_member(session, ctx.company_id, viewer, "viewer")
    for user_id in (viewer, await insert_user(session)):
      with pytest.raises(Exception, match="no write role"):
        await create_tax_order(session, ctx, user_id=user_id)
    assert await count_orders(session, ctx) == 0


class TestOneOpenSkattekontoOrderPerCompanyAndExecutionDay:
  """20261027051717, crm#1485."""

  async def test_adds_to_the_days_draft_and_to_an_approved_order_sent_back_to_draft_keeping_what_was_added(self, session: AsyncSession) -> None:
    ctx = await seed_tax_payer(session)
    first = await created_tax_order(session, ctx)
    key = str(uuid4())

    async def expect_order(result: dict[str, Any], amount: str) -> None:
      order = result["order"]
      assert (result["ok"], str(order["id"]), order["status"], Decimal(str(order["amount"]))) == (True, str(first), "draft", Decimal(amount))

    added = await create_tax_order(session, ctx, amount="3433", idempotency_key=key)
    await expect_order(added, "18433.5")
    assert {k: Decimal(str(v)) for k, v in added["merged"].items()} == {"previous_amount": Decimal("15000.5"), "added_amount": Decimal(3433)}
    # A replay of the same key never adds twice.
    await expect_order(await create_tax_order(session, ctx, amount="3433", idempotency_key=key), "18433.5")

    await set_status(session, first, "approved", ", approved_by = user_id, approved_at = now()")
    reopened = await create_tax_order(session, ctx, amount="100")
    await expect_order(reopened, "18533.5")
    assert reopened["order"]["approved_at"] is None

    events = await rows(session, "SELECT event_type, detail FROM payment_order_events WHERE payment_order_id = :id", id=first)
    assert sorted(e["event_type"] for e in events) == ["created", "edited", "edited", "unapproved"]
    keyed = [e["detail"] for e in events if e["event_type"] == "edited" and e["detail"]["idempotency_key"] == key]
    assert [detail["reason"] for detail in keyed] == ["amount_added"]

  async def test_refuses_the_day_while_its_order_is_claimed_for_signing_or_at_the_bank_and_lets_another_day_have_its_own(self, session: AsyncSession) -> None:
    ctx = await seed_tax_payer(session)
    first = await created_tax_order(session, ctx)
    await set_status(session, first, "approved")
    await set_status(session, first, "submitted", ", provider = 'open_payments'")
    refusal = await create_tax_order(session, ctx)
    assert outcome(refusal) == (False, "already_in_payment")
    assert (refusal["details"]["payment_order_id"], refusal["details"]["status"]) == (str(first), "submitted")
    await set_status(session, first, "accepted")
    assert outcome(await create_tax_order(session, ctx)) == (False, "already_in_payment")

    other = await create_tax_order(session, ctx, amount="3433", day="2026-11-10")
    assert other["ok"] is True
    order = other["order"]
    assert (order["status"], Decimal(str(order["amount"])), str(order["requested_execution_date"])) == ("draft", 3433, "2026-11-10")
    assert str(order["id"]) != str(first)

    # The index is the last word on a writer that skipped the function.
    async with refused(session, "uq_payment_orders_open_skattekonto_per_date"):
      await insert_order(session, ctx)

  async def test_allows_the_next_order_once_the_open_one_is_executed_or_cancelled_and_never_counts_another_company(self, session: AsyncSession) -> None:
    ctx = await seed_tax_payer(session)
    first = await created_tax_order(session, ctx)
    await set_status(session, first, "approved")
    await set_status(session, first, "submitted", ", provider = 'open_payments'")
    await set_status(session, first, "executed", ", executed_at = now()")
    second = await created_tax_order(session, ctx)
    await set_status(session, second, "cancelled", ", cancelled_at = now()")
    third = await created_tax_order(session, ctx)
    assert len({first, second, third}) == 3

    await created_tax_order(session, await seed_tax_payer(session))

  async def test_lets_a_supplier_payment_and_a_skattekonto_payment_be_open_side_by_side(self, session: AsyncSession) -> None:
    ctx = await seed_tax_payer(session)
    await supplier_order(session, ctx)
    await created_tax_order(session, ctx)
    await supplier_order(session, ctx)
    assert await count_orders(session, ctx) == 3


class TestWhatASkattekontoOrderIs:
  async def test_keeps_a_skattekonto_draft_on_skatteverkets_bankgiro_an_ocr_number_of_digits_and_sek(self, session: AsyncSession) -> None:
    ctx = await seed_tax_payer(session)
    order_id = await created_tax_order(session, ctx)
    for change in (
      "payee_bankgiro = '54020102'",
      "reference = '16559547002A'",
      "reference_type = 'message'",
      "currency = 'EUR'",
      "payee_source = 'supplier'",
      "payee_type = 'plusgiro', payee_plusgiro = '1234566', payee_bankgiro = NULL",
    ):
      async with refused(session, INSTRUCTION):
        await run(session, f"UPDATE payment_orders SET {change} WHERE id = :id", id=order_id)

  async def test_never_gives_a_skattekonto_order_a_supplier_invoice_nor_a_supplier_payment_the_payee_source_skatteverket(self, session: AsyncSession) -> None:
    ctx = await seed_tax_payer(session)
    supplier = await supplier_order(session, ctx)
    async with refused(session, INSTRUCTION):
      await run(session, "UPDATE payment_orders SET payee_source = 'skatteverket' WHERE id = :id", id=supplier)
    invoice_id = await scalar(session, "SELECT supplier_invoice_id FROM payment_orders WHERE id = :id", id=supplier)
    async with refused(session, INSTRUCTION):
      await insert_order(session, ctx, supplier_invoice_id=invoice_id)

  async def test_knows_no_purpose_and_no_payee_source_beyond_the_ones_a_migration_added(self, session: AsyncSession) -> None:
    ctx = await seed_tax_payer(session)
    # salary and employee arrived with 20261027100000 (test_pg_payment_orders_salary.py).
    async with refused(session, "payment_orders_purpose_check"):
      await insert_order(session, ctx, purpose="refund")
    async with refused(session, "payment_orders_payee_source_check"):
      await insert_order(session, ctx, source="agency")


class TestSigningASkattekontoOrder:
  async def test_is_claimed_like_a_supplier_payment_one_signing_that_is_the_payment_itself(self, session: AsyncSession) -> None:
    ctx = await seed_tax_payer(session)
    order_id = await created_tax_order(session, ctx)
    await set_status(session, order_id, "approved")

    result = await claim(session, ctx, order_id)

    assert result["ok"] is True
    batch, order = result["batch"], result["orders"][0]
    assert (batch["signing_target"], batch["order_count"], batch["status"]) == ("payment", 1, "created")
    assert Decimal(str(batch["total_amount"])) == Decimal("15000.5")
    assert (str(order["id"]), order["status"], order["provider"], order["batch_id"]) == (str(order_id), "submitted", "open_payments", batch["id"])

  async def test_goes_back_to_approved_when_the_bank_confirmed_the_cancel_of_its_payment_never_cancelled_as_invoice_missing(
    self, session: AsyncSession
  ) -> None:
    ctx = await seed_tax_payer(session)
    order_id = await created_tax_order(session, ctx)
    await set_status(session, order_id, "approved")
    batch_id = UUID(str((await claim(session, ctx, order_id))["batch"]["id"]))
    await run(session, "UPDATE payment_orders SET provider_payment_id = 'skv-pay-1', status = 'awaiting_signature' WHERE id = :id", id=order_id)

    result = await release_payment_order(session, ctx.company_id, order_id, batch_id, "skv-pay-1", "CANC", "SIGNING_STOPPED", None, ctx.user_id)
    assert result == {"ok": True, "status": "approved"}

    after = await rows(session, "SELECT status, batch_id, provider_payment_id FROM payment_orders WHERE id = :id", id=order_id)
    assert after == [{"status": "approved", "batch_id": None, "provider_payment_id": None}]
    events = {e["event_type"] for e in await rows(session, "SELECT event_type FROM payment_order_events WHERE payment_order_id = :id", id=order_id)}
    assert {"provider_cancelled", "released"} <= events
    assert "cancelled" not in events

    # Approved again, it can be signed again.
    assert (await claim(session, ctx, order_id))["ok"] is True

  async def test_is_released_to_approved_by_the_stale_claim_sweep_when_its_create_never_started(self, session: AsyncSession) -> None:
    ctx = await seed_tax_payer(session)
    order_id = await created_tax_order(session, ctx)
    await set_status(session, order_id, "approved")
    await claim(session, ctx, order_id)
    await run(session, "UPDATE payment_orders SET submitted_at = now() - interval '1 hour' WHERE id = :id", id=order_id)

    result = await sweep_stale_payment_order_claims(session, await scalar(session, "SELECT now() - interval '15 minutes'"))
    assert result["released"] >= 1
    assert await scalar(session, "SELECT status FROM payment_orders WHERE id = :id", id=order_id) == "approved"
