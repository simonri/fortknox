"""src/lib/invoices/__tests__/supplier-voucher-link-parity.tool.test.ts (invoicing.api.13): the supplier voucher
matcher, the pre-stage validator and the link RPC give ONE answer (issue #2854).

  find_matching_vouchers_for_supplier_invoice    what the dialog / MCP tool OFFERS
  validate_voucher_for_supplier_invoice_link     what the MCP tool lets you STAGE
  link_supplier_invoice_to_voucher (RPC)         what actually COMMITS

For every scenario the validator's verdict (ok, code, amount, side) equals the RPC's, and every voucher the matcher
offers is one the RPC accepts. The invoice is read with the narrow projection the route and the MCP tools use (no
registration_journal_entry_id): the side must not depend on it.

The third is purchasing's RPC. A verifikat that pays several debts (GitHub issue 3490) needs the matcher's
include_shared and link_amount, the validator's stated amount (invoicing.delta.17) and the RPC's p_amount
(purchasing.delta.11): behind_pin on both rows until those chunks close.
"""

from collections.abc import Callable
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
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def shared_voucher(test: Callable[..., Any]) -> Callable[..., Any]:
  """A case that states a share of a verifikat; strict on whichever of its two subjects closes last."""
  matcher = behind_pin("files", "src/lib/invoices/supplier-voucher-matching.ts", "include_shared, link_amount and the validator's amount")
  rpc = behind_pin("db_objects", "function:link_supplier_invoice_to_voucher", "the RPC's p_amount")
  return matcher(rpc(test))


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


async def ask_all_three_for_a_share(session: AsyncSession, t: Seeded, invoice_id: UUID, voucher_id: UUID, amount: Any = None) -> dict[str, Any]:
  """The same three, for a verifikat that pays several debts: the matcher is asked the way the dialog and the MCP tool
  ask it (include_shared), and the share it names (`link_amount`) is what the validator stages and the RPC commits.
  `amount` overrides that share, to ask all three about one the matcher would not name."""
  invoice = await caller_projection(session, t, invoice_id)
  offered = await find_matching_vouchers_for_supplier_invoice(session, t.company_id, invoice, include_shared=True)  # type: ignore[call-arg]
  candidate: Any = next((c for c in offered if c["journal_entry_id"] == str(voucher_id)), None)
  link_amount = candidate.get("link_amount") if candidate else None
  share = amount if amount is not None else link_amount
  assert share is not None, "no share to state: pass one, or the matcher must name it"

  validation: Any = await validate_voucher_for_supplier_invoice_link(session, t.company_id, invoice, str(voucher_id), share)  # type: ignore[call-arg]
  rpc = await supplier_invoices_service.link_supplier_invoice_to_voucher(
    session,
    invoice_id,
    voucher_id,
    t.user_id,
    t.company_id,
    None,
    amount=share,  # type: ignore[call-arg]
  )

  # Staged == committed.
  assert validation.ok == rpc["ok"]
  if validation.ok:
    assert validation.payment_amount == rpc["payment_amount"]
    assert validation.settlement_side == rpc["settlement_side"]
    assert validation.voucher_remaining_after == rpc["voucher_remaining"]
  else:
    assert validation.code == rpc["code"]
    assert validation.details == rpc["details"]

  # Offered with a share => that share commits.
  if link_amount is not None and amount is None:
    assert rpc["ok"] is True
    assert rpc["payment_amount"] == link_amount
  return {**rpc, "offered": candidate is not None, "link_amount": link_amount}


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

  async def test_kontantmetoden_a_payout_larger_than_the_remainder_and_a_verifikat_with_no_payment_credit(self, session: AsyncSession) -> None:
    t = await seed_company_with_method(session, "cash")
    invoice = await seed_invoice(session, t, 1250)
    too_large = await seed_voucher(session, t, cash_lines(5000))
    # A credit on 2440 is no payment under kontantmetoden. (A purchase the owner paid privately, credit 2018 or 2893, links
    # since crm#1817.)
    no_bank = await seed_voucher(session, t, [("4010", 1250, 0), ("2440", 0, 1250)])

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

  @shared_voucher
  async def test_faktureringsmetoden_one_verifikat_that_pays_an_old_debt_and_a_new_invoice(self, session: AsyncSession) -> None:
    t = await seed_company_with_method(session, "accrual")
    invoice = await seed_invoice(session, t, 1250)
    # 5 250 kr left the bank: 4 000 kr of it for a debt with no invoice here.
    payment = await seed_voucher(session, t, ap_lines(5250))

    # Without a stated share: not offered where nobody picks, and refused by the validator and the RPC alike.
    without_share = await ask_all_three(session, t, invoice, payment)
    assert (without_share["ok"], without_share["code"], without_share["offered"]) == (False, "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING", False)

    # Where a person picks it is offered with the share to state, and that share is what stages and commits.
    answer = await ask_all_three_for_a_share(session, t, invoice, payment)
    assert {k: answer[k] for k in ("ok", "settlement_side", "payment_amount", "voucher_remaining", "offered", "link_amount")} == {
      "ok": True,
      "settlement_side": "ap_debit",
      "payment_amount": 1250,
      "voucher_remaining": 4000,
      "offered": True,
      "link_amount": 1250,
    }

    # The old invoice is registered afterwards: what the verifikat has left is exactly it, so it is an ordinary amount
    # match with no share to state.
    old = await seed_invoice(session, t, 4000)
    rest = await ask_all_three(session, t, old, payment)
    assert (rest["ok"], rest["settlement_side"], rest["payment_amount"], rest["offered"]) == (True, "ap_debit", 4000, True)

    # And now the verifikat is spent, for all three.
    third = await seed_invoice(session, t, 1250)
    spent = await ask_all_three(session, t, third, payment)
    assert (spent["ok"], spent["code"], spent["offered"]) == (False, "LINK_SI_VOUCHER_FULLY_ALLOCATED", False)

  @shared_voucher
  async def test_a_share_the_verifikat_or_the_invoice_cannot_carry_is_refused_alike_with_the_same_details(self, session: AsyncSession) -> None:
    t = await seed_company_with_method(session, "accrual")
    first = await seed_invoice(session, t, 4500)
    invoice = await seed_invoice(session, t, 1250)
    payment = await seed_voucher(session, t, ap_lines(5250))
    assert (await ask_all_three_for_a_share(session, t, first, payment, 4500))["ok"] is True

    over_voucher = await ask_all_three_for_a_share(session, t, invoice, payment, 1250)
    assert (over_voucher["ok"], over_voucher["code"], over_voucher["details"]) == (
      False,
      "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_VOUCHER",
      {"amount": 1250, "available": 750, "ap_debit": 5250, "already_linked": 4500},
    )
    over_invoice = await ask_all_three_for_a_share(session, t, invoice, payment, 1300)
    assert (over_invoice["ok"], over_invoice["code"], over_invoice["details"]) == (
      False,
      "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING",
      {"amount": 1300, "remaining": 1250},
    )
    # What is left fits: a part payment of the invoice.
    part = await ask_all_three_for_a_share(session, t, invoice, payment, 750)
    assert (part["ok"], part["payment_amount"], part["voucher_remaining"]) == (True, 750, 0)

  @shared_voucher
  async def test_kontantmetoden_a_share_of_one_payout_is_staged_and_committed_on_the_19xx_credit(self, session: AsyncSession) -> None:
    t = await seed_company_with_method(session, "cash")
    invoice = await seed_invoice(session, t, 1250)
    payout = await seed_voucher(session, t, cash_lines(5250))

    # The 19xx search is banded around the invoice amount (every payout credits 19xx), so the matcher does not offer the
    # larger payout; the share is stated by the caller, and validator and RPC agree on it.
    answer = await ask_all_three_for_a_share(session, t, invoice, payout, 1250)
    assert {k: answer[k] for k in ("ok", "settlement_side", "payment_amount", "voucher_remaining", "offered")} == {
      "ok": True,
      "settlement_side": "bank_credit",
      "payment_amount": 1250,
      "voucher_remaining": 4000,
      "offered": False,
    }

  async def test_faktureringsmetoden_unchanged(self, session: AsyncSession) -> None:
    t = await seed_company_with_method(session, "accrual")
    invoice = await seed_invoice(session, t, 1250)
    cost = await seed_voucher(session, t, cash_lines(1250))
    payment = await seed_voucher(session, t, ap_lines(1250))

    assert (await ask_all_three(session, t, invoice, cost))["code"] == "LINK_SI_VOUCHER_NO_AP_DEBIT"
    answer = await ask_all_three(session, t, invoice, payment)
    assert (answer["ok"], answer["settlement_side"], answer["payment_amount"], answer["offered"]) == (True, "ap_debit", 1250, True)
