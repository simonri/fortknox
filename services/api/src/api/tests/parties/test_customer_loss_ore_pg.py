"""Ports of the kundförlust öre pg suites:

- tests/pg/customer-loss-booked-ore.pg.test.ts (1 case): the issue verifikat booked the öresavrundning, so 1510 carries
  the rounded "Att betala" while the invoice row keeps the exact total
- tests/pg/customer-loss-recovery-ore.pg.test.ts (1 case, 2 params): the öre was left for the payment, and a recovery of
  "Att betala" closes the written-off claim with its VAT reported again in full (ML 7 kap 43 §)

The plans, the voucher lines and record_invoice_write_off are invoicing's (invoicing.api.20) and the VAT adjustment is
reports' (reports.api.08), so both are needs_stub. The TS suites assembled a CustomerLossState by hand "as
loadCustomerLossState reads it"; here load_customer_loss_state reads it from the same rows.
"""

from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices.customer_loss import (
  ConfirmedPlan,
  CustomerLossState,
  RecoveryPlan,
  RecoveryRefused,
  load_customer_loss_state,
  open_claim_refusal,
  plan_confirmed,
  plan_recovery,
  record_invoice_write_off,
  recovery_lines,
)
from api.reports.service import customer_loss_vat_adjustment
from api.tests.fixtures.pg import Line, Seeded, insert_document, insert_posted_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

voucher_numbers = count(1)


async def post_voucher(
  session: AsyncSession, s: Seeded, day: date, description: str, lines: Sequence[Line], source_type: str = "manual", source_id: UUID | None = None
) -> UUID:
  return await insert_posted_journal_entry(
    session, s, voucher_number=next(voucher_numbers), entry_date=day, description=description, lines=lines, source_type=source_type, source_id=source_id
  )


def to_lines(planned: Sequence[Mapping[str, Any]] | None) -> list[Line]:
  assert planned is not None
  return [Line(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in planned]


async def overdue_invoice(session: AsyncSession, s: Seeded, issue_id: UUID, *, net: str, vat: str, total: str) -> UUID:
  customer_id, invoice_id = uuid4(), uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Kund AB', 'swedish_business')"),
    {"id": customer_id, "u": s.user_id, "c": s.company_id},
  )
  await session.execute(
    text("""
      INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, currency, subtotal, vat_amount, total,
                            vat_treatment, vat_rate, status, paid_amount, remaining_amount, journal_entry_id)
      VALUES (:id, :u, :c, :customer, :number, '2026-01-15', '2026-02-14', 'SEK', :net, :vat, :total, 'standard_25', 25, 'overdue', 0, :total, :je)
    """),
    {
      "id": invoice_id,
      "u": s.user_id,
      "c": s.company_id,
      "customer": customer_id,
      "number": f"F-{str(invoice_id)[:8]}",
      "net": Decimal(net),
      "vat": Decimal(vat),
      "total": Decimal(total),
      "je": issue_id,
    },
  )
  return invoice_id


async def state_of(session: AsyncSession, s: Seeded, invoice_id: UUID) -> CustomerLossState:
  state = await load_customer_loss_state(session, s.company_id, invoice_id)
  assert state is not None
  return state


async def record(
  session: AsyncSession,
  s: Seeded,
  invoice_id: UUID,
  kind: str,
  day: date,
  plan: ConfirmedPlan | RecoveryPlan,
  *,
  decision_id: UUID,
  journal_entry_id: UUID,
  evidence_id: UUID | None,
) -> dict[str, Any]:
  return await record_invoice_write_off(
    session,
    decision_id,
    s.company_id,
    invoice_id,
    kind,
    day,
    plan.amount,
    plan.net,
    plan.vat,
    plan.shares,
    Decimal(0),
    journal_entry_id,
    evidence_id,
    "Konkurs",
    None,
    None,
    s.user_id,
  )


async def write_off(session: AsyncSession, s: Seeded, invoice_id: UUID, plan: ConfirmedPlan) -> tuple[UUID, UUID]:
  """The konstaterad decision: its voucher, its evidence and its row. Answers with the decision and the voucher."""
  decision_id = uuid4()
  day = date(2026, 6, 1)
  loss_id = await post_voucher(session, s, day, "Konstaterad kundförlust", to_lines(plan.lines), "customer_loss", decision_id)
  evidence_id = await insert_document(session, s, None)
  written = await record(session, s, invoice_id, "confirmed", day, plan, decision_id=decision_id, journal_entry_id=loss_id, evidence_id=evidence_id)
  assert written["invoice_status"] == "written_off"
  return decision_id, loss_id


async def balances(session: AsyncSession, *entries: UUID) -> dict[str, Decimal]:
  """Credit less debit per account over the vouchers."""
  rows = await session.execute(
    text(
      "SELECT account_number, sum(credit_amount - debit_amount) AS balance FROM journal_entry_lines WHERE journal_entry_id = ANY(:ids) GROUP BY account_number"
    ),
    {"ids": list(entries)},
  )
  return {row.account_number: row.balance for row in rows}


@pytest.mark.needs_stub("api.invoices.customer_loss.record_invoice_write_off")
class TestConfirmedLossWhenTheIssueVerifikatBookedTheOre:
  async def test_clears_what_1510_carries_and_takes_back_exactly_the_invoice_vat(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    issue_id = await post_voucher(
      session, s, date(2026, 1, 15), "Faktura", [Line("1510", 1000), Line("3001", 0, "799.80"), Line("2611", 0, "199.95"), Line("3740", 0, "0.25")]
    )
    invoice_id = await overdue_invoice(session, s, issue_id, net="799.80", vat="199.95", total="999.75")
    state = await state_of(session, s, invoice_id)
    assert (state.booked, state.basis, state.ore_rounding, state.to_pay_rounding) == (True, Decimal(1000), Decimal("0.25"), Decimal("0.25"))
    assert open_claim_refusal(state) is None

    decision_id, loss_id = await write_off(session, s, invoice_id, plan_confirmed(state))

    # 1510 carries nothing for the invoice once the claim is written off.
    assert (await balances(session, issue_id, loss_id))["1510"] == 0
    # The VAT taken back and its ruta 05 base are the invoice's own VAT and net.
    vat_amount, vat_by_rate = (await session.execute(text("SELECT vat_amount, vat_by_rate FROM invoice_write_offs WHERE id = :id"), {"id": decision_id})).one()
    assert vat_amount == Decimal("199.95")
    assert [(Decimal(str(share["vat"])), Decimal(str(share["base"]))) for share in vat_by_rate] == [(Decimal("199.95"), Decimal("799.80"))]


@pytest.mark.needs_stub("api.invoices.customer_loss.record_invoice_write_off")
class TestRecoveredLossOfAnOreRoundedInvoice:
  @pytest.mark.parametrize(
    ("net", "vat", "total", "ore"),
    [
      # To pay 1 000.
      pytest.param("799.80", "199.95", "999.75", "0.25", id="rounded up"),
      pytest.param("800.32", "200.08", "1000.40", "-0.40", id="rounded down"),
    ],
  )
  async def test_a_payment_of_att_betala_closes_the_claim_its_vat_reported_again_in_full(
    self, session: AsyncSession, net: str, vat: str, total: str, ore: str
  ) -> None:
    s = await seed_company(session)
    received = Decimal(1000)
    issue_id = await post_voucher(session, s, date(2026, 1, 15), "Faktura", [Line("1510", total), Line("3001", 0, net), Line("2611", 0, vat)])
    invoice_id = await overdue_invoice(session, s, issue_id, net=net, vat=vat, total=total)
    state = await state_of(session, s, invoice_id)
    assert state.to_pay_rounding == received - Decimal(total)

    # The konstaterad write-off takes the exact total off 1510.
    confirmed = plan_confirmed(state)
    assert confirmed.amount == Decimal(total)
    _, loss_id = await write_off(session, s, invoice_id, confirmed)

    # The recovery, planned on the decisions as Postgres holds them.
    written_off = await state_of(session, s, invoice_id)
    assert written_off.confirmed is not None
    plan = plan_recovery(written_off.confirmed, written_off, received)
    assert isinstance(plan, RecoveryPlan), f"recovery refused, {plan.left} left"
    assert (plan.amount, plan.received, plan.vat, plan.net) == (Decimal(total), received, Decimal(vat), Decimal(net))
    recovery_id = uuid4()
    day = date(2026, 7, 1)
    entry_id = await post_voucher(
      session, s, day, "Återvunnen kundförlust", to_lines(recovery_lines(plan, payment_account="1930", tag="F-1")), "customer_loss", recovery_id
    )
    await record(session, s, invoice_id, "recovered", day, plan, decision_id=recovery_id, journal_entry_id=entry_id, evidence_id=None)

    # Per account over the issue, the write-off and the recovery: the loss took the output VAT off, the recovery put
    # it back, and the öre is on 3740.
    balance = await balances(session, issue_id, loss_id, entry_id)
    assert balance["1510"] == 0
    assert balance["2611"] == Decimal(vat)
    assert balance["1930"] == -received
    assert balance["3740"] == Decimal(ore)

    # Nothing is left to recover, not even an öre.
    after = await state_of(session, s, invoice_id)
    assert plan_recovery(written_off.confirmed, after, Decimal("0.25")) == RecoveryRefused(left=Decimal(0))

    # The momsdeklaration: ruta 05 lowered and raised by the same base, and 3950 is the recovery's net.
    adjustment = customer_loss_vat_adjustment(after.rows)
    assert (adjustment["ruta05"], adjustment["base25"], adjustment["recovered_net"]) == (0, 0, Decimal(net))
    assert balance["3950"] == Decimal(net)
