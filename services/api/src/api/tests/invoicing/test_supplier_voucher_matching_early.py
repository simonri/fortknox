"""Fortknox cases for the early port of supplier-voucher-matching.ts (findMatchingVouchersForSupplierInvoice and the
linkSupplierInvoiceToVoucher wrapper) and supplier-settlement-side.ts, which invoicing.api.04's bulk reconcile reaches.
The file's own test suites (supplier-voucher-matching*.test.ts) stay with invoicing.api.13. Purchasing's
supplier_invoice_settlement_side and link_supplier_invoice_to_voucher are faked as the TS mocked them."""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import engine
from api.common.format import format_amount
from api.invoices.invoice_matching import CONFIDENCE
from api.invoices.supplier_settlement_side import AP_DEBIT_SIDE, SupplierSettlementSide, resolve_supplier_settlement_side
from api.invoices.supplier_voucher_matching import find_matching_vouchers_for_supplier_invoice, link_supplier_invoice_to_voucher
from api.models.user import User
from api.supplier_invoices import service as supplier_invoices_service
from api.tests.banking.match_fakes import insert_supplier_invoice
from api.tests.ledger.conftest import insert_entry, insert_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BANK_CREDIT = SupplierSettlementSide(side="bank_credit", account_prefix="19", entry_side="credit")


async def invoice_row(session: AsyncSession, invoice_id: UUID) -> dict[str, Any]:
  row = (
    (
      await session.execute(
        text("""
        SELECT si.id::text AS id, si.supplier_invoice_number, si.arrival_number, si.currency, si.total, si.paid_amount, si.remaining_amount,
               si.due_date::text AS due_date, jsonb_build_object('name', s.name) AS supplier
        FROM supplier_invoices si JOIN suppliers s ON s.id = si.supplier_id WHERE si.id = :id
      """),
        {"id": invoice_id},
      )
    )
    .mappings()
    .one()
  )
  return dict(row)


async def world(session: AsyncSession, company: UUID, user: User) -> tuple[UUID, dict[str, Any]]:
  period = await insert_period(session, company, user.id)
  invoice_id = await insert_supplier_invoice(
    session, company, user.id, status="overdue", total=1000, supplier_name="Leverantör Nord AB", due_date=date(2026, 5, 1)
  )
  return period, await invoice_row(session, invoice_id)


class TestFindMatchingVouchersForSupplierInvoice:
  async def test_ranks_an_exact_244x_debit_with_the_supplier_name_and_skips_a_voucher_already_linked_to_it(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    period, invoice = await world(session, company, user)
    exact, _ = await insert_entry(
      session, company, user.id, period, [("2440", 1000, 0), ("1930", 0, 1000)], entry_date=date(2026, 5, 3), description="Betalning Leverantör Nord AB"
    )
    near, _ = await insert_entry(session, company, user.id, period, [("2440", 995, 0), ("1930", 0, 995)], entry_date=date(2026, 3, 1), description="Bankgiro")
    # A 19xx credit is no candidate on the 244x side.
    await insert_entry(session, company, user.id, period, [("6200", 1000, 0), ("1930", 0, 1000)], entry_date=date(2026, 5, 2))

    candidates = await find_matching_vouchers_for_supplier_invoice(session, company, invoice, settlement_side=AP_DEBIT_SIDE)

    assert [c["journal_entry_id"] for c in candidates] == [str(exact), str(near)]
    top = candidates[0]
    # 0.95 plus the date bump, capped just under the reference tier.
    assert (top["ap_debit_amount"], top["settlement_side"], top["confidence"]) == (1000, "ap_debit", 0.989)
    assert top["match_reason"] == f"Exakt belopp ({format_amount(1000)} SEK) och leverantörsnamn matchar"
    assert (candidates[1]["confidence"], candidates[1]["match_reason"]) == (CONFIDENCE.FUZZY_AMOUNT_ONLY, "Belopp nära (±1%)")

    await session.execute(
      text("""
        INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency, journal_entry_id)
        VALUES (:u, :c, :si, '2026-05-03', 1, 'SEK', :je)
      """),
      {"u": user.id, "c": company, "si": invoice["id"], "je": exact},
    )
    invoice = await invoice_row(session, UUID(invoice["id"]))
    remaining = await find_matching_vouchers_for_supplier_invoice(session, company, invoice, settlement_side=AP_DEBIT_SIDE)
    assert str(exact) not in [c["journal_entry_id"] for c in remaining]

  async def test_scores_a_19xx_credit_on_what_is_left_after_other_invoices_payment_rows(self, session: AsyncSession, company: UUID, user: User) -> None:
    period, invoice = await world(session, company, user)
    shared, _ = await insert_entry(session, company, user.id, period, [("6200", 1005, 0), ("1930", 0, 1005)], entry_date=date(2026, 5, 1))
    other = await insert_supplier_invoice(session, company, user.id, status="partially_paid", total=5, remaining_amount=0)
    await session.execute(
      text("""
        INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency, journal_entry_id)
        VALUES (:u, :c, :si, '2026-05-01', 5, 'SEK', :je)
      """),
      {"u": user.id, "c": company, "si": other, "je": shared},
    )

    [candidate] = await find_matching_vouchers_for_supplier_invoice(session, company, invoice, settlement_side=BANK_CREDIT)

    assert (candidate["journal_entry_id"], candidate["ap_debit_amount"], candidate["settlement_side"]) == (str(shared), 1000, "bank_credit")

  async def test_drops_a_19xx_credit_whose_payment_row_has_an_empty_currency(self, session: AsyncSession, company: UUID, user: User) -> None:
    # TS: (r.currency ?? 'SEK') !== invoiceCurrency, so '' is another currency, not SEK.
    period, invoice = await world(session, company, user)
    shared, _ = await insert_entry(session, company, user.id, period, [("6200", 1005, 0), ("1930", 0, 1005)], entry_date=date(2026, 5, 1))
    other = await insert_supplier_invoice(session, company, user.id, status="partially_paid", total=5, remaining_amount=0)
    await session.execute(
      text("""
        INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency, journal_entry_id)
        VALUES (:u, :c, :si, '2026-05-01', 5, '', :je)
      """),
      {"u": user.id, "c": company, "si": other, "je": shared},
    )

    assert await find_matching_vouchers_for_supplier_invoice(session, company, invoice, settlement_side=BANK_CREDIT) == []

  async def test_returns_nothing_for_a_settled_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    _period, invoice = await world(session, company, user)
    assert await find_matching_vouchers_for_supplier_invoice(session, company, {**invoice, "remaining_amount": 0}) == []


class TestResolveSupplierSettlementSide:
  async def test_reads_the_function_and_falls_back_to_the_244x_debit_on_an_unusable_answer(
    self, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    answers: list[Any] = [{"settlement_side": "bank_credit", "account_prefix": "19", "entry_side": "credit"}, None, {"settlement_side": "x"}]

    async def side(_session: AsyncSession, _invoice: Any, _company: Any) -> Any:
      return answers.pop(0)

    monkeypatch.setattr(supplier_invoices_service, "supplier_invoice_settlement_side", side)
    assert await resolve_supplier_settlement_side(session, company, "si") == BANK_CREDIT
    assert await resolve_supplier_settlement_side(session, company, "si") == AP_DEBIT_SIDE
    assert await resolve_supplier_settlement_side(session, company, "si") == AP_DEBIT_SIDE


class TestLinkSupplierInvoiceToVoucher:
  async def test_maps_the_rpc_answer_and_retires_suggestions_once_settled(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period, invoice = await world(session, company, user)
    entry, _ = await insert_entry(session, company, user.id, period, [("2440", 1000, 0), ("1930", 0, 1000)], entry_date=date(2026, 5, 3))
    bank_row = (
      await session.execute(
        text("""
          INSERT INTO transactions (user_id, company_id, date, description, amount, currency, potential_supplier_invoice_id)
          VALUES (:u, :c, '2026-05-03', 'Bankgiro', -1000, 'SEK', :si) RETURNING id
        """),
        {"u": user.id, "c": company, "si": invoice["id"]},
      )
    ).scalar_one()
    calls: list[tuple[Any, ...]] = []

    async def rpc(_session: AsyncSession, c: Any, u: Any, link: dict[str, Any]) -> dict[str, Any]:
      je = link["journal_entry_id"]
      calls.append((link["supplier_invoice_id"], je, u, c, link["notes"]))
      return {
        "ok": True,
        "payment_id": "p1",
        "invoice_status": "paid",
        "paid_amount": 1000,
        "remaining_amount": 0,
        "payment_amount": 1000,
        "journal_entry_id": je,
      }

    monkeypatch.setattr(engine, "commit_supplier_invoice_voucher_link", rpc)
    outcome = await link_supplier_invoice_to_voucher(session, user.id, company, supplier_invoice_id=invoice["id"], journal_entry_id=str(entry), notes="n")

    assert calls == [(invoice["id"], str(entry), user.id, company, "n")]
    assert outcome.ok
    assert outcome.result == {
      "paymentId": "p1",
      "invoiceStatus": "paid",
      "paidAmount": 1000,
      "remainingAmount": 0,
      "paymentAmount": 1000,
      "journalEntryId": str(entry),
      # The one unbooked bank row of that amount is reconciled to the voucher.
      "reconciledTransactionId": str(bank_row),
      "voucherRemaining": None,
      "registrationJournalEntryId": None,
    }
    left = await session.execute(text("SELECT count(*) FROM transactions WHERE potential_supplier_invoice_id = :si"), {"si": invoice["id"]})
    assert left.scalar_one() == 0

  async def test_passes_a_refusal_through(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    async def rpc(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
      return {"ok": False, "code": "LINK_SI_VOUCHER_ALREADY_LINKED"}

    monkeypatch.setattr(engine, "commit_supplier_invoice_voucher_link", rpc)
    outcome = await link_supplier_invoice_to_voucher(session, user.id, company, supplier_invoice_id=str(company), journal_entry_id="je")
    assert (outcome.ok, outcome.code) == (False, "LINK_SI_VOUCHER_ALREADY_LINKED")
