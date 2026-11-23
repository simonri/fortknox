"""src/lib/invoices/__tests__/supplier-voucher-link-parity.tool.test.ts (invoicing.api.13): the supplier voucher
matcher, the pre-stage validator and the link RPC give ONE answer (issue #2854).

  find_matching_vouchers_for_supplier_invoice    what the dialog / MCP tool OFFERS
  validate_voucher_for_supplier_invoice_link     what the MCP tool lets you STAGE
  link_supplier_invoice_to_voucher (RPC)         what actually COMMITS

For every scenario the validator's verdict (ok, code, amount, side) equals the RPC's, and every voucher the matcher
offers is one the RPC accepts. The invoice is read with the narrow projection the route and the MCP tools use (no
registration_journal_entry_id): the side must not depend on it.

All three read purchasing's supplier_invoice_settlement_side, and the third is purchasing's RPC: both are stubs, so
the file waits for purchasing (needs_stub) and runs unchanged, with no fakes, once it lands.
"""

from datetime import date
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices.supplier_voucher_matching import find_matching_vouchers_for_supplier_invoice, validate_voucher_for_supplier_invoice_link
from api.supplier_invoices import service as supplier_invoices_service
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.ledger.conftest import insert_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.supplier_invoices.service.link_supplier_invoice_to_voucher")]

_SEQ = count(1)


async def seed_company_with_method(session: AsyncSession, method: str) -> Seeded:
  t = await seed_company(session)
  await session.execute(
    text("INSERT INTO company_settings (user_id, company_id, accounting_method) VALUES (:u, :c, :m)"), {"u": t.user_id, "c": t.company_id, "m": method}
  )
  return t


async def seed_invoice(session: AsyncSession, t: Seeded, total: float, registration_entry_id: UUID | None = None) -> UUID:
  supplier_id, invoice_id, arrival = uuid4(), uuid4(), next(_SEQ)
  await session.execute(
    text("""
      INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country, default_payment_terms, default_currency)
      VALUES (:id, :u, :c, 'Paritet Leverantör AB', 'swedish_business', 'SE', 30, 'SEK')
    """),
    {"id": supplier_id, "u": t.user_id, "c": t.company_id},
  )
  await session.execute(
    text("""
      INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, received_date,
                                     status, currency, subtotal, vat_amount, total, paid_amount, remaining_amount, vat_treatment, reverse_charge,
                                     is_credit_note, registration_journal_entry_id)
      VALUES (:id, :u, :c, :s, :a, :n, '2026-04-01', '2026-05-01', '2026-04-01', 'registered', 'SEK', :t, 0, :t, 0, :t, 'standard_25', false, false, :reg)
    """),
    {
      "id": invoice_id,
      "u": t.user_id,
      "c": t.company_id,
      "s": supplier_id,
      "a": arrival,
      "n": f"LF-{arrival}",
      "t": Decimal(str(total)),
      "reg": registration_entry_id,
    },
  )
  return invoice_id


def cash_lines(amount: float) -> list[tuple[str, Any, Any]]:
  a = Decimal(str(amount))
  return [("4010", a * Decimal("0.8"), 0), ("2641", a * Decimal("0.2"), 0), ("1930", 0, a)]


def ap_lines(amount: float) -> list[tuple[str, Any, Any]]:
  return [("2440", amount, 0), ("1930", 0, amount)]


async def seed_voucher(session: AsyncSession, t: Seeded, lines: list[tuple[str, Any, Any]], source_type: str = "manual") -> UUID:
  entry, _ = await insert_entry(
    session,
    t.company_id,
    t.user_id,
    t.fiscal_period_id,
    lines,
    entry_date=date(2026, 4, 28),
    description="Betalning Paritet Leverantör AB",
    source_type=source_type,
  )
  return entry


async def caller_projection(session: AsyncSession, t: Seeded, invoice_id: UUID) -> dict[str, Any]:
  """The projection app/api/supplier-invoices/[id]/voucher-candidates and both MCP tools read."""
  row = (
    (
      await session.execute(
        text("""
          SELECT si.id::text AS id, si.supplier_invoice_number, si.arrival_number, si.status, si.currency, si.total, si.paid_amount, si.remaining_amount,
                 si.due_date::text AS due_date, si.paid_at, si.exchange_rate, si.supplier_id, jsonb_build_object('id', s.id, 'name', s.name) AS supplier
          FROM supplier_invoices si JOIN suppliers s ON s.id = si.supplier_id WHERE si.id = :id AND si.company_id = :c
        """),
        {"id": invoice_id, "c": t.company_id},
      )
    )
    .mappings()
    .one()
  )
  return dict(row)


async def ask_all_three(session: AsyncSession, t: Seeded, invoice_id: UUID, voucher_id: UUID) -> dict[str, Any]:
  """Ask all three, in the order a user meets them, and hold them to one answer. Returns the RPC's answer and whether
  the matcher offered the voucher."""
  invoice = await caller_projection(session, t, invoice_id)
  offered = await find_matching_vouchers_for_supplier_invoice(session, t.company_id, invoice)
  validation = await validate_voucher_for_supplier_invoice_link(session, t.company_id, invoice, str(voucher_id))
  rpc = await supplier_invoices_service.link_supplier_invoice_to_voucher(session, invoice_id, voucher_id, t.user_id, t.company_id, None)

  # Staged == committed.
  assert validation.ok == rpc["ok"]
  if validation.ok:
    assert validation.payment_amount == rpc["payment_amount"]
    assert validation.settlement_side == rpc["settlement_side"]
  else:
    assert validation.code == rpc["code"]

  # Offered => committed (not the converse: the matcher is a ranked suggestion list).
  candidate = next((c for c in offered if c["journal_entry_id"] == str(voucher_id)), None)
  if candidate is not None:
    assert rpc["ok"] is True
    assert candidate["settlement_side"] == rpc["settlement_side"]
    assert candidate["ap_debit_amount"] == rpc["payment_amount"]
  return {**rpc, "offered": candidate is not None}


class TestSupplierVoucherLinkParity:
  async def test_kontantmetoden_bank_first_verifikat_offered_staged_and_committed_on_the_19xx_credit(self, session: AsyncSession) -> None:
    t = await seed_company_with_method(session, "cash")
    invoice = await seed_invoice(session, t, 1250)
    voucher = await seed_voucher(session, t, cash_lines(1250))

    answer = await ask_all_three(session, t, invoice, voucher)
    assert (answer["ok"], answer["settlement_side"], answer["payment_amount"], answer["offered"]) == (True, "bank_credit", 1250, True)

  async def test_kontantmetoden_a_payout_another_invoice_already_used_is_neither_offered_nor_accepted(self, session: AsyncSession) -> None:
    t = await seed_company_with_method(session, "cash")
    last_month = await seed_invoice(session, t, 1250)
    this_month = await seed_invoice(session, t, 1250)
    voucher = await seed_voucher(session, t, cash_lines(1250))
    assert (await ask_all_three(session, t, last_month, voucher))["ok"] is True

    answer = await ask_all_three(session, t, this_month, voucher)
    assert (answer["ok"], answer["code"], answer["offered"]) == (False, "LINK_SI_VOUCHER_FULLY_ALLOCATED", False)

  async def test_kontantmetoden_a_payout_larger_than_the_remainder_and_a_verifikat_with_no_19xx_credit(self, session: AsyncSession) -> None:
    t = await seed_company_with_method(session, "cash")
    invoice = await seed_invoice(session, t, 1250)
    too_large = await seed_voucher(session, t, cash_lines(5000))
    no_bank = await seed_voucher(session, t, [("4010", 1250, 0), ("2893", 0, 1250)])

    assert (await ask_all_three(session, t, invoice, too_large))["code"] == "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING"
    assert (await ask_all_three(session, t, invoice, no_bank))["code"] == "LINK_SI_VOUCHER_NO_BANK_CREDIT"

  async def test_kontantmetoden_with_a_registration_verifikat_all_three_stay_on_the_244x_debit(self, session: AsyncSession) -> None:
    t = await seed_company_with_method(session, "cash")
    registration = await seed_voucher(session, t, [("4010", 1250, 0), ("2440", 0, 1250)], "supplier_invoice_registered")
    invoice = await seed_invoice(session, t, 1250, registration)
    cost_again = await seed_voucher(session, t, cash_lines(1250))
    payment = await seed_voucher(session, t, ap_lines(1250))

    assert (await ask_all_three(session, t, invoice, cost_again))["code"] == "LINK_SI_VOUCHER_NO_AP_DEBIT"
    answer = await ask_all_three(session, t, invoice, payment)
    assert (answer["ok"], answer["settlement_side"], answer["offered"]) == (True, "ap_debit", True)

  async def test_faktureringsmetoden_unchanged(self, session: AsyncSession) -> None:
    t = await seed_company_with_method(session, "accrual")
    invoice = await seed_invoice(session, t, 1250)
    cost = await seed_voucher(session, t, cash_lines(1250))
    payment = await seed_voucher(session, t, ap_lines(1250))

    assert (await ask_all_three(session, t, invoice, cost))["code"] == "LINK_SI_VOUCHER_NO_AP_DEBIT"
    answer = await ask_all_three(session, t, invoice, payment)
    assert (answer["ok"], answer["settlement_side"], answer["payment_amount"], answer["offered"]) == (True, "ap_debit", 1250, True)
