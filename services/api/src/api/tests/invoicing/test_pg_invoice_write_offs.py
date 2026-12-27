"""Port of tests/pg/invoice-write-offs.pg.test.ts: record_invoice_write_off (api.invoices.customer_loss_write_off) is the only way into
and out of status 'written_off', checks each decision against its voucher, and leaves append-only rows.

The EXECUTE grants (service role only) are dropped: there are no database roles (PLAN 4.1 step 4). The check of the acting person the
function made behind the grant is record_write_off_for's."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.journal_rpc import RpcError
from api.common.db import sanctioned
from api.invoices import customer_loss_write_off
from api.invoices.customer_loss_write_off import record_invoice_write_off, record_write_off_for
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  insert_company_member,
  insert_document,
  insert_lines,
  insert_posted_journal_entry,
  insert_user,
  refused,
  scalar,
  seed_company,
)
from api.tests.invoicing.conftest import insert_invoice
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

D = Decimal
DECIDED = date(2026, 6, 1)
ANNULLED = date(2026, 6, 10)


def share(account: str, rate: int, vat: Any, base: Any) -> dict[str, Any]:
  return {"account": account, "rate": rate, "vat": D(str(vat)), "base": D(str(base))}


@dataclass
class Books:
  session: AsyncSession
  s: Seeded
  evidence: UUID
  numbers: Any = field(default_factory=lambda: count(1))

  async def invoice(self, **columns: Any) -> UUID:
    """An overdue invoice of 1 000 + 250."""
    paid = columns.pop("paid_amount", 0)
    values = {"status": "overdue", "due_date": date(2026, 2, 14), **columns}
    return await insert_invoice(
      self.session,
      self.s.company_id,
      self.s.user_id,
      invoice_number=f"F-{uuid4()}",
      invoice_date=date(2026, 1, 15),
      subtotal=D(1000),
      vat_amount=D(250),
      total=D(1250),
      paid_amount=D(paid),
      remaining_amount=D(1250 - paid),
      **values,
    )

  async def voucher(self, source_type: str, source_id: UUID | None, *lines: Line, day: date = DECIDED) -> UUID:
    return await insert_posted_journal_entry(
      self.session, self.s, voucher_number=next(self.numbers), entry_date=day, source_type=source_type, source_id=source_id, lines=lines
    )

  async def confirmed_voucher(self, decision: UUID, net: int = 1000, vat: int = 250) -> UUID:
    return await self.voucher("customer_loss", decision, Line("6351", net), Line("2611", vat), Line("1510", 0, net + vat))

  async def storno(self, original: UUID) -> UUID:
    """The storno of a posted voucher, as reverse_entry() leaves it."""
    booked = await self.session.execute(
      text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY sort_order"), {"e": original}
    )
    storno = await insert_posted_journal_entry(
      self.session,
      self.s,
      voucher_number=next(self.numbers),
      entry_date=ANNULLED,
      source_type="storno",
      reverses_id=original,
      lines=[Line(r.account_number, r.credit_amount, r.debit_amount) for r in booked],
    )
    await self.session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :e"), {"s": storno, "e": original})
    return storno

  def decision(self, decision: UUID, invoice: UUID, kind: str, **given: Any) -> dict[str, Any]:
    amount, net, vat = (D(given.pop(key, default)) for key, default in (("amount", 1250), ("net", 1000), ("vat", 250)))
    return {
      "write_off_id": decision,
      "invoice_id": invoice,
      "kind": kind,
      "entry_date": given.pop("day", DECIDED),
      "amount": amount,
      "net_amount": net,
      "vat_amount": vat,
      "vat_by_rate": given.pop("shares", [share("2611", 25, vat, net)] if vat > 0 else []),
      "reserve_released": D(0),
      "journal_entry_id": given.pop("voucher", None),
      "evidence_document_id": given.pop("evidence", None),
      "reason": "Konkurs",
      "case_id": None,
      "reverses_id": given.pop("reverses", None),
      **given,
    }

  async def record(self, decision: UUID, invoice: UUID, kind: str, **given: Any) -> str:
    """The recorded decision's answer: the invoice's status after it."""
    answer = await record_invoice_write_off(
      self.session, company_id=self.s.company_id, decided_by=self.s.user_id, **self.decision(decision, invoice, kind, **given)
    )
    assert answer["id"] == str(decision)
    return answer["invoice_status"]

  async def annul(self, decision: UUID, invoice: UUID, storno: UUID, **given: Any) -> str:
    return await self.record(uuid4(), invoice, "annulled", day=ANNULLED, voucher=storno, reverses=decision, **given)

  async def written_off(self, **columns: Any) -> tuple[UUID, UUID, UUID]:
    """An invoice written off by a konstaterad decision: the invoice, the decision and its voucher."""
    invoice, decision = await self.invoice(**columns), uuid4()
    voucher = await self.confirmed_voucher(decision)
    assert await self.record(decision, invoice, "confirmed", voucher=voucher, evidence=self.evidence) == "written_off"
    return invoice, decision, voucher

  async def status(self, invoice: UUID) -> str:
    return await scalar(self.session, "SELECT status FROM invoices WHERE id = :i", i=invoice)

  @asynccontextmanager
  async def rejects(self, code: str) -> AsyncIterator[None]:
    with pytest.raises(RpcError, match=code):
      async with self.session.begin_nested():
        yield


@pytest_asyncio.fixture
async def b(session: AsyncSession) -> Books:
  s = await seed_company(session)
  return Books(session, s, await insert_document(session, s, None))


class TestWrittenOffStatus:
  async def test_only_a_recorded_konstaterad_decision_writes_an_invoice_off(self, b: Books) -> None:
    invoice = await b.invoice()
    async with refused(b.session, "INVOICE_WRITTEN_OFF_STATUS_LOCKED"):
      await b.session.execute(text("UPDATE invoices SET status = 'written_off' WHERE id = :i"), {"i": invoice})
    assert await b.status(invoice) == "overdue"

    decision = uuid4()
    voucher = await b.confirmed_voucher(decision)
    assert await b.record(decision, invoice, "confirmed", voucher=voucher, evidence=b.evidence) == "written_off"
    assert await b.status(invoice) == "written_off"
    row = (await b.session.execute(text("SELECT decided_by, kind FROM invoice_write_offs WHERE id = :d"), {"d": decision})).one()
    assert tuple(row) == (b.s.user_id, "confirmed")

  async def test_a_written_off_invoice_takes_no_other_status_and_the_rows_are_append_only(self, b: Books) -> None:
    invoice, decision, _ = await b.written_off()
    async with refused(b.session, "INVOICE_WRITTEN_OFF_STATUS_LOCKED"):
      await b.session.execute(text("UPDATE invoices SET status = 'paid' WHERE id = :i"), {"i": invoice})
    async with refused(b.session, "append-only"):
      await b.session.execute(text("UPDATE invoice_write_offs SET reason = 'x' WHERE id = :d"), {"d": decision})
    async with refused(b.session, "append-only"):
      await b.session.execute(text("DELETE FROM invoice_write_offs WHERE id = :d"), {"d": decision})

    second = uuid4()
    voucher = await b.confirmed_voucher(second)
    async with b.rejects("CUSTOMER_LOSS_INVOICE_NOT_OPEN"):
      await b.record(second, invoice, "confirmed", voucher=voucher, evidence=b.evidence)


class TestTheVoucherAndTheRow:
  async def test_one_live_customer_loss_voucher_per_decision_id(self, b: Books) -> None:
    decision = uuid4()
    await b.confirmed_voucher(decision)
    async with refused(b.session, "journal_entries_customer_loss_live_unique"):
      await b.confirmed_voucher(decision)

  async def test_checks_the_voucher_the_evidence_and_the_caller(self, b: Books) -> None:
    invoice, decision = await b.invoice(), uuid4()
    other = await b.confirmed_voucher(uuid4())
    async with b.rejects("CUSTOMER_LOSS_VOUCHER_MISMATCH"):
      await b.record(decision, invoice, "confirmed", voucher=other, evidence=b.evidence)
    voucher = await b.confirmed_voucher(decision)
    async with refused(b.session, "invoice_write_offs_evidence"):
      await b.record(decision, invoice, "confirmed", voucher=voucher)
    async with b.rejects("CUSTOMER_LOSS_VOUCHER_MISMATCH"):
      await b.record(decision, invoice, "confirmed", voucher=voucher, evidence=b.evidence, amount=1300)
    async with refused(b.session, "invoice_write_offs_amount_split"):
      await b.record(decision, invoice, "confirmed", voucher=voucher, evidence=b.evidence, net=900, shares=[share("2611", 25, 250, 1000)])

    viewer = await insert_user(b.session)
    await insert_company_member(b.session, b.s.company_id, viewer, "viewer")
    stranger = await seed_company(b.session)
    for user_id in (viewer, stranger.user_id):
      async with b.rejects("CUSTOMER_LOSS_FORBIDDEN"):
        await record_write_off_for(b.session, b.s.company_id, user_id, **b.decision(decision, invoice, "confirmed", voucher=voucher, evidence=b.evidence))
    assert await b.status(invoice) == "overdue"
    assert await scalar(b.session, "SELECT count(*) FROM invoice_write_offs WHERE company_id = :c", c=b.s.company_id) == 0

  async def test_a_never_booked_invoice_is_written_off_without_a_voucher_a_reserve_never_is(self, b: Books) -> None:
    invoice = await b.invoice(status="sent", due_date=date(2099, 1, 1))
    assert await b.record(uuid4(), invoice, "confirmed", net=1250, vat=0, evidence=b.evidence) == "written_off"
    other = await b.invoice()
    async with refused(b.session, "invoice_write_offs_voucher"):
      await b.record(uuid4(), other, "doubtful")

  async def test_a_claim_on_the_ledger_is_never_written_off_without_a_voucher(self, b: Books) -> None:
    invoice = await b.invoice()
    issued = await b.voucher("invoice_created", invoice, Line("1510", 1250), Line("3001", 0, 1000), Line("2611", 0, 250), day=date(2026, 1, 15))
    await b.session.execute(text("UPDATE invoices SET journal_entry_id = :e WHERE id = :i"), {"e": issued, "i": invoice})
    async with b.rejects("CUSTOMER_LOSS_VOUCHER_MISMATCH"):
      await b.record(uuid4(), invoice, "confirmed", net=1250, vat=0, evidence=b.evidence)
    assert await b.status(invoice) == "overdue"

  async def test_the_row_says_what_its_voucher_booked_and_an_annulment_what_the_decision_recorded(self, b: Books) -> None:
    invoice, decision = await b.invoice(), uuid4()
    voucher = await b.confirmed_voucher(decision)
    # The output VAT must be the voucher's account by account, and each base must match its VAT at its rate (ruta 05 reads it).
    for wrong in (share("2621", 12, 250, "2083.33"), share("2611", 25, 250, 5000)):
      async with b.rejects("CUSTOMER_LOSS_VAT_MISMATCH"):
        await b.record(decision, invoice, "confirmed", voucher=voucher, evidence=b.evidence, shares=[wrong])

    doubtful = uuid4()
    reserve = await b.voucher("customer_loss", doubtful, Line("6352", 1000), Line("1519", 0, 1000))
    async with b.rejects("CUSTOMER_LOSS_VOUCHER_MISMATCH"):
      await b.record(doubtful, invoice, "doubtful", voucher=reserve, amount=625, net=500, vat=125)
    await b.record(doubtful, invoice, "doubtful", voucher=reserve)

    annulment = uuid4()
    await b.record(annulment, invoice, "annulled", day=ANNULLED, voucher=await b.storno(reserve), reverses=doubtful, amount=1, net=1, vat=0)
    row = await b.session.execute(text("SELECT amount, net_amount, vat_amount, vat_by_rate FROM invoice_write_offs WHERE id = :d"), {"d": annulment})
    assert tuple(row.one()) == (D(1250), D(1000), D(250), [{"account": "2611", "rate": 25, "vat": 250, "base": 1000}])

  async def test_refuses_a_foreign_currency_invoice(self, b: Books) -> None:
    invoice, decision = await b.invoice(currency="EUR"), uuid4()
    voucher = await b.confirmed_voucher(decision)
    async with b.rejects("CUSTOMER_LOSS_CURRENCY_UNSUPPORTED"):
      await b.record(decision, invoice, "confirmed", voucher=voucher, evidence=b.evidence)


class TestAnnulment:
  @pytest.mark.parametrize(("today", "status"), [("2026-02-14", "sent"), ("2026-02-15", "overdue")], ids=["the due date itself", "the day after it"])
  async def test_with_nothing_paid_the_due_date_decides_the_status(self, b: Books, monkeypatch: pytest.MonkeyPatch, today: str, status: str) -> None:
    invoice, decision, voucher = await b.written_off()
    storno = await b.storno(voucher)
    monkeypatch.setattr(customer_loss_write_off, "today_iso_stockholm", lambda: today)
    assert await b.annul(decision, invoice, storno) == status

  async def test_the_storno_gives_the_open_status_back_the_latest_decision_first(self, b: Books) -> None:
    loss = {"amount": 1000, "net": 800, "vat": 200}
    invoice, decision = await b.invoice(status="partially_paid", paid_amount=250), uuid4()
    voucher = await b.confirmed_voucher(decision, 800, 200)
    await b.record(decision, invoice, "confirmed", voucher=voucher, evidence=b.evidence, **loss)

    recovered = {"amount": 125, "net": 100, "vat": 25}
    recovery, paid = uuid4(), date(2026, 6, 5)
    receipt = await b.voucher("customer_loss", recovery, Line("1930", 125), Line("3950", 0, 100), Line("2611", 0, 25), day=paid)
    await b.record(recovery, invoice, "recovered", day=paid, voucher=receipt, **recovered)

    loss_storno = await b.storno(voucher)
    async with b.rejects("CUSTOMER_LOSS_ANNUL_NOT_LATEST"):
      await b.annul(decision, invoice, loss_storno, **loss)
    receipt_storno = await b.storno(receipt)
    async with b.rejects("CUSTOMER_LOSS_VOUCHER_MISMATCH"):
      await b.annul(recovery, invoice, loss_storno, **recovered)
    assert await b.annul(recovery, invoice, receipt_storno, **recovered) == "written_off"
    assert await b.annul(decision, invoice, loss_storno, **loss) == "partially_paid"
    assert await b.status(invoice) == "partially_paid"
    async with b.rejects("CUSTOMER_LOSS_ANNUL_INVALID"):
      await b.annul(decision, invoice, loss_storno, **loss)


class TestTheVoucherIsLocked:
  async def test_refuses_an_inline_rattelse_or_a_new_date_on_a_kundforlust_voucher(self, b: Books) -> None:
    voucher = await b.confirmed_voucher(uuid4())
    async with refused(b.session, "CUSTOMER_LOSS_VOUCHER_LOCKED"), sanctioned(b.session, "gnubok.allow_metadata_rattelse"):
      await b.session.execute(text("UPDATE journal_entries SET entry_date = '2026-06-02' WHERE id = :e"), {"e": voucher})
    async with refused(b.session, "CUSTOMER_LOSS_VOUCHER_LOCKED"), sanctioned(b.session, "gnubok.allow_line_rattelse"):
      await insert_lines(b.session, voucher, [Line("6351", 1)])

    # Other vouchers keep their rättelse path.
    other = await insert_posted_journal_entry(b.session, b.s, voucher_number=next(b.numbers))
    async with sanctioned(b.session, "gnubok.allow_metadata_rattelse"):
      await b.session.execute(text("UPDATE journal_entries SET entry_date = '2026-06-02' WHERE id = :e"), {"e": other})
    async with sanctioned(b.session, "gnubok.allow_line_rattelse"):
      await insert_lines(b.session, other, [Line("1930", 1), Line("3001", 0, 1)])

  async def test_a_kundforlust_can_be_staged_as_a_pending_operation(self, b: Books) -> None:
    async with b.session.begin_nested():
      staged = await scalar(
        b.session,
        "INSERT INTO pending_operations (user_id, company_id, operation_type, title) "
        + "VALUES (:u, :c, 'record_customer_loss', 'Bokför kundförlust') RETURNING id",
        u=b.s.user_id,
        c=b.s.company_id,
      )
    assert staged is not None
