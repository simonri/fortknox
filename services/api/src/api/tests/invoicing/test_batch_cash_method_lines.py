"""Port of src/lib/invoices/__tests__/batch-cash-method-lines.test.ts (4 cases), plus the read half
(plan_batch_cash_lines) against real rows.

crm#1539: one Bankgiro row of 1 063 kr pays two RUT invoices of a kontantmetoden company that have no verifikat yet:
customer shares 500,00 and 562,50, the second paid 563 (0,50 over). Each invoice's part of the samlingsverifikat is the
single cash match's entry without its bank leg: the customer's share of försäljning + moms (Skatteverket's share waits for
its payout) and the 0,50 on 3740."""

from decimal import Decimal as D
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices.batch_cash_method_guard import build_batch_cash_lines, plan_batch_cash_lines
from api.models.user import User
from api.tests.banking.conftest import insert_transaction
from api.tests.invoicing.conftest import insert_invoice, insert_items
from sqlalchemy.ext.asyncio import AsyncSession

A = "a0000000-0000-4000-8000-000000000001"
B = "b0000000-0000-4000-8000-000000000002"


def rut_item(invoice_id: str, labour: Any, vat: Any, deduction: Any) -> dict[str, Any]:
  return {
    "id": f"{invoice_id}-item",
    "invoice_id": invoice_id,
    "sort_order": 0,
    "line_type": "product",
    "description": "Fönsterputs",
    "quantity": D(1),
    "unit": "st",
    "unit_price": D(labour),
    "line_total": D(labour),
    "vat_rate": D(25),
    "vat_amount": D(vat),
    "deduction_type": "rut",
    "deduction_amount": D(deduction),
    "created_at": "2026-10-01T00:00:00Z",
  }


def rut_invoice(id_: str, labour: Any, vat: Any, deduction: Any, **overrides: Any) -> dict[str, Any]:
  total = D(labour) + D(vat)
  return {
    "id": id_,
    "invoice_number": id_,
    "currency": "SEK",
    "exchange_rate": None,
    "vat_treatment": "standard_25",
    "subtotal": D(labour),
    "subtotal_sek": D(labour),
    "vat_amount": D(vat),
    "vat_amount_sek": D(vat),
    "total": total,
    "total_sek": total,
    "deduction_total": D(deduction),
    "paid_amount": D(0),
    "remaining_amount": total - D(deduction),
    "items": [rut_item(id_, labour, vat, deduction)],
    **overrides,
  }


def ticket_invoices(a: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
  return {A: rut_invoice(A, 800, 200, 500, **(a or {})), B: rut_invoice(B, 900, 225, "562.5")}


def customer(invoice_id: str, amount: Any) -> dict[str, Any]:
  return {"kind": "customer_invoice", "invoice_id": invoice_id, "amount": amount}


ALLOCATIONS = [customer(A, 500), customer(B, 563)]


def by_account(lines: list[dict[str, Any]]) -> dict[str, D]:
  net: dict[str, D] = {}
  for line in lines:
    net[line["account_number"]] = net.get(line["account_number"], D(0)) + line["credit_amount"] - line["debit_amount"]
  return net


def net_credit(lines: list[dict[str, Any]]) -> D:
  return sum(by_account(lines).values(), D(0))


class TestBuildBatchCashLines:
  def test_books_each_invoices_customer_share_of_revenue_and_moms_and_the_050_overpayment_on_3740(self) -> None:
    plan = build_batch_cash_lines(ALLOCATIONS, ticket_invoices(), "SEK", "aktiebolag")
    assert plan["ok"] is True
    a, b = plan["cashLines"][A], plan["cashLines"][B]

    # No bank leg and no 1513: the RPC books one bank leg for the row, and Skatteverket's share is booked when its payout
    # arrives.
    assert not {"BANK", "1930", "1513"} & {line["account_number"] for line in a + b}
    assert by_account(a) == {"3001": 400, "2611": 100}
    assert by_account(b) == {"3001": 450, "2611": D("112.5"), "3740": D("0.5")}

    # Each invoice's lines credit, net, exactly its allocation: with the RPC's bank leg of 1 063 the verifikat balances.
    assert net_credit(a) == 500
    assert net_credit(b) == 563

  def test_absorbs_a_short_payment_under_a_krona_on_the_debit_side_of_3740(self) -> None:
    plan = build_batch_cash_lines([customer(B, 562)], ticket_invoices(), "SEK", "aktiebolag")
    assert plan["ok"] is True
    assert by_account(plan["cashLines"][B]) == {"3001": 450, "2611": D("112.5"), "3740": D("-0.5")}
    assert net_credit(plan["cashLines"][B]) == 562

  def test_books_a_plain_invoice_without_a_deduction_in_full(self) -> None:
    invoice = rut_invoice(A, 800, 200, 0, items=[{**rut_item(A, 800, 200, 0), "deduction_type": None}])
    plan = build_batch_cash_lines([customer(A, 1000)], {A: invoice}, "SEK", "aktiebolag")
    assert plan["ok"] is True
    assert by_account(plan["cashLines"][A]) == {"3001": 800, "2611": 200}

  def test_keeps_the_refusal_for_what_the_whole_payment_entry_cannot_carry(self) -> None:
    def refusal(allocations: list[dict[str, Any]], a: dict[str, Any] | None = None, currency: str = "SEK") -> dict[str, Any]:
      return build_batch_cash_lines(allocations, ticket_invoices(a), currency, "aktiebolag")

    # A krona or more: an installment, the single match's pro-rata rule.
    assert refusal([customer(A, 600)]) == {"ok": False, "unsupported": "partial_payment", "invoiceId": A}
    # Something paid before.
    assert refusal(ALLOCATIONS, {"paid_amount": D(100), "remaining_amount": D(535)}) == {
      "ok": False,
      "unsupported": "partial_payment",
      "invoiceId": A,
    }
    # A foreign invoice or row.
    assert refusal(ALLOCATIONS, {"currency": "EUR", "exchange_rate": D(11)}) == {"ok": False, "unsupported": "foreign_currency", "invoiceId": A}
    assert refusal(ALLOCATIONS, currency="EUR") == {"ok": False, "unsupported": "foreign_currency", "invoiceId": A}
    # A stored remaining the items do not reach: the share cannot settle here.
    assert refusal([customer(A, 1000)], {"remaining_amount": D(1000)}) == {
      "ok": False,
      "unsupported": "customer_share_mismatch",
      "invoiceId": A,
    }
    # Supplier invoices keep the per-invoice path.
    assert refusal([{"kind": "supplier_invoice", "supplier_invoice_id": A, "amount": 10}]) == {"ok": False, "unsupported": "supplier_invoice"}


class TestPlanBatchCashLines:
  """The read half, which Accounted covers from the match-batch route's suite."""

  pytestmark = pytest.mark.asyncio

  async def test_plans_from_the_stored_invoice_and_its_items(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice_id = await insert_invoice(session, company, user.id, status="sent", invoice_number="231", **PLAIN_TOTALS)
    await insert_items(session, invoice_id, PLAIN_ITEMS)
    invoice = str(invoice_id)
    transaction = await insert_transaction(session, company, user.id, amount=1000)
    unbooked = [{"kind": "customer_invoice", "id": invoice, "invoice_number": "231"}]
    plan = await plan_batch_cash_lines(session, company, transaction, [customer(invoice, 1000)], unbooked)
    assert plan["ok"] is True, plan
    assert by_account(plan["cashLines"][invoice]) == {"3001": 800, "2611": 200}

    other = str(uuid4())
    assert await plan_batch_cash_lines(session, company, transaction, [customer(invoice, 1000), customer(other, 1)], unbooked) == {
      "ok": False,
      "unsupported": "mixed_with_booked",
      "invoiceId": other,
    }
    assert await plan_batch_cash_lines(session, company, uuid4(), [customer(invoice, 1000)], unbooked) == {"ok": True, "cashLines": {}}


PLAIN_TOTALS = {"subtotal": 800, "vat_amount": 200, "total": 1000, "remaining_amount": 1000, "paid_amount": 0, "vat_treatment": "standard_25"}
PLAIN_ITEMS = [{"description": "Fönsterputs", "quantity": 1, "unit": "st", "unit_price": 800, "line_total": 800, "vat_rate": 25, "vat_amount": 200}]
