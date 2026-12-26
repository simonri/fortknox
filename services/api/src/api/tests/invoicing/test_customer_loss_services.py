"""Port of src/lib/customer-loss/__tests__/services.test.ts and reversal.test.ts. Where the TS handed the services a
made-up state, here the invoice, its issue verifikat and the earlier decisions are rows in Postgres, the engine books the voucher and
record_invoice_write_off records it: what the tests read is the posted verifikat and the decision row."""

import json
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.engine import reverse_entry
from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.service import BookkeepingDatabaseError
from api.invoices import customer_loss_record
from api.invoices.collections_rows import insert_row
from api.invoices.customer_loss import (
  build_customer_loss_view,
  load_customer_loss_state,
  plan_confirmed,
  record_confirmed_loss,
  record_invoice_write_off,
  record_recovered_loss,
)
from api.invoices.customer_loss_doubtful import record_doubtful_loss, release_doubtful_reserve, release_doubtful_reserve_after_change
from api.invoices.customer_loss_errors import CustomerLossReversalRefusedError
from api.invoices.customer_loss_reversal import assert_customer_loss_reversible, sync_customer_loss_after_reversal
from api.invoices.customer_loss_state import invoice_to_pay_rounding
from api.invoices.customer_loss_text import decision_description, invoice_label
from api.invoices.customer_loss_write_off import decision_id
from api.invoices.endpoints import _json
from api.models.platform import CollectionCase
from api.models.user import User
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry
from api.tests.invoicing.collections_world import insert_connection
from api.tests.invoicing.conftest import insert_document, insert_invoice, invoice_row, refuse, set_role, upsert_settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

D = Decimal
type Lines = list[tuple[str, Decimal, Decimal]]


def dec(*lines: tuple[str, Any, Any]) -> Lines:
  return [(account, D(str(debit)), D(str(credit))) for account, debit, credit in lines]


@dataclass
class World:
  session: AsyncSession
  company: UUID
  user: UUID
  period: UUID
  invoice: UUID = field(default_factory=uuid4)
  vouchers: Any = field(default_factory=lambda: count(9001))

  async def voucher(self, *lines: Line, source_type: str = "manual", source_id: UUID | None = None, day: date = date(2026, 1, 15)) -> UUID:
    seeded = Seeded(user_id=self.user, company_id=self.company, fiscal_period_id=self.period)
    return await insert_posted_journal_entry(
      self.session, seeded, voucher_number=next(self.vouchers), voucher_series="B", entry_date=day, lines=lines, source_type=source_type, source_id=source_id
    )

  async def issue(self, *lines: Line, **invoice: Any) -> None:
    """The overdue invoice 1042 of 1 000 + 250 and its issue verifikat, with the changes a case names. No lines: never booked."""
    values = {"subtotal": D(1000), "vat_amount": D(250), "total": D(1250), "remaining_amount": D(1250), "paid_amount": D(0), **invoice}
    journal_entry_id = await self.voucher(*lines) if lines else None
    self.invoice = await insert_invoice(
      self.session,
      self.company,
      self.user,
      **{
        "status": "overdue",
        "invoice_number": "1042",
        "invoice_date": date(2026, 1, 15),
        "due_date": date(2026, 2, 14),
        "journal_entry_id": journal_entry_id,
        **values,
      },
    )

  async def change(self, **values: Any) -> None:
    sets = ", ".join(f"{k} = :{k}" for k in values)
    await self.session.execute(text(f"UPDATE invoices SET {sets} WHERE id = :i"), {**values, "i": self.invoice})

  async def doubtful(self, reason: str = "Kunden svarar inte") -> dict[str, Any]:
    params = {"invoiceId": str(self.invoice), "entryDate": "2026-06-01", "reason": reason, "decidedBy": self.user}
    return await record_doubtful_loss(self.session, self.company, self.user, params)

  async def confirmed(self, evidence: Any = None) -> dict[str, Any]:
    evidence = evidence or await insert_document(self.session, self.company, self.user)
    params = {"invoiceId": str(self.invoice), "entryDate": "2026-06-01", "reason": "Konkurs", "evidenceDocumentId": str(evidence), "decidedBy": self.user}
    return await record_confirmed_loss(self.session, self.company, self.user, params)

  async def recovered(self, amount: Any, **params: Any) -> dict[str, Any]:
    params = {
      "invoiceId": str(self.invoice),
      "amount": D(str(amount)),
      "entryDate": "2026-07-01",
      "paymentAccount": "1930",
      "reason": "Utdelning i konkursen",
      "decidedBy": self.user,
      **params,
    }
    return await record_recovered_loss(self.session, self.company, self.user, params)

  async def written_off(self, *lines: Line, **invoice: Any) -> None:
    await self.issue(*lines, **invoice)
    outcome = await self.confirmed()
    assert outcome["ok"], outcome

  async def view(self, *, enabled: bool = True) -> dict[str, Any]:
    state = await load_customer_loss_state(self.session, self.company, self.invoice)
    assert state is not None
    return build_customer_loss_view(state, enabled=enabled, today="2026-07-01")

  async def release(self) -> dict[str, Any] | None:
    params = {"invoiceId": str(self.invoice), "entryDate": "2026-06-05", "reason": "Betalning", "decidedBy": self.user}
    return await release_doubtful_reserve(self.session, self.company, self.user, params)

  async def entries(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(
      text("SELECT * FROM journal_entries WHERE company_id = :c AND source_type = 'customer_loss' ORDER BY voucher_number"), {"c": self.company}
    )
    return [dict(r) for r in rows.mappings()]

  async def lines(self, journal_entry_id: str) -> Lines:
    rows = await self.session.execute(
      text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(:e AS uuid) ORDER BY sort_order"),
      {"e": journal_entry_id},
    )
    return [(r.account_number, r.debit_amount, r.credit_amount) for r in rows]

  async def decisions(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(text("SELECT * FROM invoice_write_offs WHERE company_id = :c ORDER BY decided_at"), {"c": self.company})
    return [dict(r) for r in rows.mappings()]

  async def booked(self, outcome: dict[str, Any] | None) -> Lines:
    assert outcome is not None
    assert outcome["ok"], outcome
    return await self.lines(outcome["journalEntryId"])

  async def nothing_booked(self) -> None:
    assert await self.entries() == []
    assert await self.decisions() == []


PLAIN = (Line("1510", 1250), Line("3001", 0, 1000), Line("2611", 0, 250))


@pytest_asyncio.fixture
async def w(session: AsyncSession, company: UUID, user: User) -> World:
  await insert_accounts(session, company, user.id, "1510", "1519", "1689", "1930", "1931", "2611", "3001", "3740", "3950", "6351", "6352")
  await upsert_settings(session, company, user.id, accounting_method="accrual")
  period = (
    await session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c AND DATE '2026-06-01' BETWEEN period_start AND period_end"), {"c": company})
  ).scalar_one_or_none()
  if period is None:
    from api.tests.fixtures.pg import insert_fiscal_period

    period = await insert_fiscal_period(session, user.id, company)
  return World(session, company, user.id, period)


@pytest.mark.asyncio
class TestWhoRecordsADecision:
  async def test_records_it_for_the_acting_person_a_writer_in_the_company(self, w: World) -> None:
    await w.issue(*PLAIN)
    await set_role(w.session, w.company, w.user, "member")
    assert (await w.doubtful())["ok"]
    assert [d["decided_by"] for d in await w.decisions()] == [w.user]

  async def test_refuses_a_person_who_is_not_a_writer_before_anything_is_booked(self, w: World) -> None:
    await w.issue(*PLAIN)
    await set_role(w.session, w.company, w.user, "viewer")
    assert await w.doubtful() == {"ok": False, "code": "CUSTOMER_LOSS_FORBIDDEN"}
    await w.nothing_booked()


@pytest.mark.asyncio
class TestBefarad:
  async def test_books_the_open_part_net_of_vat_on_6352_1519_and_records_the_decision(self, w: World) -> None:
    await w.issue(*PLAIN)
    outcome = await w.doubtful()
    assert await w.booked(outcome) == dec(("6352", 1000, 0), ("1519", 0, 1000))
    [entry] = await w.entries()
    expected_id = decision_id(str(w.invoice), "doubtful", 0)
    assert (entry["status"], str(entry["source_id"])) == ("posted", expected_id)
    assert entry["description"] == "Befarad kundförlust faktura 1042 (Kunden svarar inte)"
    [row] = await w.decisions()
    assert (str(row["id"]), row["kind"], row["amount"], row["net_amount"], row["vat_amount"]) == (expected_id, "doubtful", 1250, 1000, 250)
    assert row["journal_entry_id"] == entry["id"]
    # The claim still stands: the invoice keeps its status.
    assert outcome["invoiceStatus"] == (await invoice_row(w.session, w.invoice))["status"] == "overdue"

  async def test_books_nothing_for_an_invoice_that_never_reached_the_ledger(self, w: World) -> None:
    await upsert_settings(w.session, w.company, w.user, accounting_method="cash")
    await w.issue()
    assert await w.doubtful() == {"ok": False, "code": "CUSTOMER_LOSS_DOUBTFUL_NOT_BOOKED"}
    await w.nothing_booked()

  async def test_refuses_a_second_reserve_for_the_same_open_part(self, w: World) -> None:
    await w.issue(*PLAIN)
    assert (await w.doubtful())["ok"]
    assert await w.doubtful() == {"ok": False, "code": "CUSTOMER_LOSS_ALREADY_RESERVED", "details": {"reserve": 1000}}
    assert len(await w.entries()) == 1

  async def test_a_second_reserve_books_only_what_the_open_claim_calls_for_beyond_the_first(self, w: World) -> None:
    await w.issue(*PLAIN, status="partially_paid", paid_amount=D(625), remaining_amount=D(625))
    assert await w.booked(await w.doubtful()) == dec(("6352", 500, 0), ("1519", 0, 500))
    # The payment was undone: the whole claim is open again.
    await w.change(status="overdue", paid_amount=D(0), remaining_amount=D(1250))
    assert await w.booked(await w.doubtful()) == dec(("6352", 500, 0), ("1519", 0, 500))
    second = (await w.decisions())[1]
    assert (second["amount"], second["net_amount"], second["vat_amount"]) == (625, 500, 125)
    assert second["vat_by_rate"] == [{"account": "2611", "rate": 25, "vat": 125, "base": 500}]

  @pytest.mark.parametrize(
    ("invoice", "booked", "code"),
    [
      ({"currency": "EUR"}, True, "CUSTOMER_LOSS_CURRENCY_UNSUPPORTED"),
      ({"deduction_total": D(500)}, True, "CUSTOMER_LOSS_DEDUCTION_UNSUPPORTED"),
      ({"status": "paid"}, True, "CUSTOMER_LOSS_INVOICE_NOT_OPEN"),
      ({"remaining_amount": D(1000)}, True, "CUSTOMER_LOSS_LEDGER_MISMATCH"),
      ({}, False, "CUSTOMER_LOSS_INVOICE_NOT_BOOKED"),
    ],
  )
  async def test_refuses(self, w: World, invoice: dict[str, Any], booked: bool, code: str) -> None:
    await w.issue(*(PLAIN if booked else ()), **invoice)
    assert await w.doubtful() == {"ok": False, "code": code}
    await w.nothing_booked()

  async def test_refuses_an_unknown_invoice_and_a_day_without_a_fiscal_year(self, w: World) -> None:
    assert await w.doubtful() == {"ok": False, "code": "CUSTOMER_LOSS_INVOICE_NOT_FOUND"}
    await w.issue(*PLAIN)
    params = {"invoiceId": str(w.invoice), "entryDate": "2031-06-01", "reason": "x", "decidedBy": w.user}
    assert await record_doubtful_loss(w.session, w.company, w.user, params) == {
      "ok": False,
      "code": "CUSTOMER_LOSS_NO_FISCAL_PERIOD",
      "details": {"entry_date": "2031-06-01"},
    }


@pytest.mark.asyncio
class TestReleaseOfABefaradReserve:
  async def test_releases_pro_rata_after_a_partial_payment(self, w: World) -> None:
    await w.issue(*PLAIN)
    await w.doubtful()
    await w.change(status="partially_paid", paid_amount=D(625), remaining_amount=D(625))
    assert await w.booked(await w.release()) == dec(("1519", 500, 0), ("6352", 0, 500))
    row = (await w.decisions())[-1]
    assert (row["kind"], row["amount"], row["net_amount"], row["vat_amount"], row["vat_by_rate"]) == ("reversed_doubtful", 500, 500, 0, [])
    # Nothing is in excess any more.
    assert await w.release() is None

  @pytest.mark.parametrize("status", ["paid", "credited"])
  async def test_releases_the_whole_reserve_once_the_invoice_is_paid_or_credited(self, w: World, status: str) -> None:
    await w.issue(*PLAIN)
    await w.doubtful()
    await w.change(status=status, paid_amount=D(1250) if status == "paid" else D(0), remaining_amount=D(0))
    assert await w.booked(await w.release()) == dec(("1519", 1000, 0), ("6352", 0, 1000))

  async def test_does_nothing_without_a_reserve(self, w: World) -> None:
    await w.issue(*PLAIN, status="paid", paid_amount=D(1250), remaining_amount=D(0))
    assert await w.release() is None
    await w.nothing_booked()

  @pytest.mark.parametrize(
    ("trigger", "description"),
    [
      ("payment", "Återförd befarad kundförlust faktura 1042 (Betalning efter befarad kundförlust)"),
      ("credit_note", "Återförd befarad kundförlust faktura 1042 (Kreditering efter befarad kundförlust)"),
    ],
  )
  async def test_the_hook_releases_after_a_payment_or_a_credit(self, w: World, trigger: str, description: str) -> None:
    await w.issue(*PLAIN)
    await w.doubtful()
    await w.change(status="paid", paid_amount=D(1250), remaining_amount=D(0))
    await release_doubtful_reserve_after_change(w.session, w.company, w.user, {"invoiceId": str(w.invoice), "entryDate": "2026-06-05", "trigger": trigger})
    assert [e["description"] for e in await w.entries()][1:] == [description]

  async def test_the_hook_never_raises_and_leaves_the_payments_transaction_usable(self, w: World) -> None:
    await w.issue(*PLAIN)
    await w.doubtful()
    await w.change(status="paid", paid_amount=D(1250), remaining_amount=D(0))
    async with refuse(w.session, "journal_entry_lines", "INSERT"):
      await release_doubtful_reserve_after_change(w.session, w.company, w.user, {"invoiceId": str(w.invoice), "entryDate": "2026-06-05", "trigger": "payment"})
    assert (await invoice_row(w.session, w.invoice))["status"] == "paid"
    assert [d["kind"] for d in await w.decisions()] == ["doubtful"]


@pytest.mark.asyncio
class TestKonstaterad:
  async def test_needs_evidence(self, w: World) -> None:
    await w.issue(*PLAIN)
    params = {"invoiceId": str(w.invoice), "entryDate": "2026-06-01", "reason": "Konkurs", "evidenceDocumentId": None, "decidedBy": w.user}
    assert await record_confirmed_loss(w.session, w.company, w.user, params) == {"ok": False, "code": "CUSTOMER_LOSS_EVIDENCE_REQUIRED"}
    assert await w.confirmed(evidence=uuid4()) == {"ok": False, "code": "CUSTOMER_LOSS_EVIDENCE_NOT_FOUND"}

  async def test_reverses_the_open_vat_clears_1510_releases_the_reserve_and_links_the_evidence(self, w: World) -> None:
    await w.issue(*PLAIN, status="partially_paid", paid_amount=D(625), remaining_amount=D(625))
    await w.doubtful()
    evidence = await insert_document(w.session, w.company, w.user)
    outcome = await w.confirmed(evidence)
    assert (outcome["invoiceStatus"], outcome["amount"]) == ("written_off", 625)
    assert await w.booked(outcome) == dec(("6351", 500, 0), ("2611", 125, 0), ("1510", 0, 625), ("1519", 500, 0), ("6352", 0, 500))
    row = (await w.decisions())[-1]
    assert (row["kind"], row["amount"], row["net_amount"], row["vat_amount"], row["reserve_released"]) == ("confirmed", 625, 500, 125, 500)
    assert (row["evidence_document_id"], row["vat_by_rate"]) == (evidence, [{"account": "2611", "rate": 25, "vat": 125, "base": 500}])
    assert (await invoice_row(w.session, w.invoice))["status"] == "written_off"
    linked = (await w.session.execute(text("SELECT journal_entry_id, link_basis FROM document_attachments WHERE id = :d"), {"d": evidence})).one()
    assert (str(linked.journal_entry_id), linked.link_basis) == (outcome["journalEntryId"], "user_created")

  async def test_records_the_decision_without_a_voucher_for_a_never_booked_kontantmetod_invoice(self, w: World) -> None:
    await upsert_settings(w.session, w.company, w.user, accounting_method="cash")
    await w.issue()
    outcome = await w.confirmed()
    assert (outcome["ok"], outcome["journalEntryId"], outcome["invoiceStatus"]) == (True, None, "written_off")
    assert await w.entries() == []
    [row] = await w.decisions()
    assert (row["journal_entry_id"], row["amount"], row["net_amount"], row["vat_amount"]) == (None, 1250, 1250, 0)

  async def test_answers_a_concurrent_click_with_race(self, w: World) -> None:
    await w.issue(*PLAIN)
    # The other click's voucher stands, its decision not yet seen by this one.
    await w.voucher(
      Line("6351", 1250), Line("1510", 0, 1250), source_type="customer_loss", source_id=UUID(decision_id(str(w.invoice), "confirmed", 0)), day=date(2026, 6, 1)
    )
    assert await w.confirmed() == {"ok": False, "code": "CUSTOMER_LOSS_RACE"}
    assert await w.decisions() == []

  async def test_lets_a_locked_period_refuse_the_whole_decision(self, w: World) -> None:
    await w.issue(*PLAIN)
    await w.session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p"), {"p": w.period})
    with pytest.raises(BookkeepingDatabaseError, match="locked/closed fiscal period"):
      await w.confirmed()
    assert await w.decisions() == []

  async def test_stornos_the_voucher_when_the_decision_cannot_be_recorded(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await w.issue(*PLAIN)
    reversed_: list[str] = []

    async def storno(_session: Any, _company: Any, _user: Any, journal_entry_id: str, explanation: str) -> None:
      reversed_.append(journal_entry_id)
      assert explanation == "Automatiskt återförd: kundförlusten kunde inte registreras på fakturan efter bokföringen"

    monkeypatch.setattr(customer_loss_record, "reverse_orphaned_journal_entry", storno)
    async with refuse(w.session, "invoice_write_offs", "INSERT", "boom"):
      outcome = await w.confirmed()
    [entry] = await w.entries()
    assert outcome == {"ok": False, "code": "CUSTOMER_LOSS_RECORD_FAILED", "details": {"journal_entry_id": str(entry["id"])}}
    assert reversed_ == [str(entry["id"])]
    # A refusal of the record's own keeps its code.
    async with refuse(w.session, "invoice_write_offs", "INSERT", "CUSTOMER_LOSS_INVOICE_NOT_OPEN: invoice status paid"):
      await w.session.execute(text("UPDATE invoices SET invoice_number = invoice_number WHERE id = :i"), {"i": w.invoice})
      assert (await w.doubtful())["code"] == "CUSTOMER_LOSS_INVOICE_NOT_OPEN"


# An issue verifikat that booked the invoice's öresavrundning: 1510 carries the rounded "Att betala" and the öre is on 3740, while the
# reskontra (total, remaining_amount) keeps the exact figure. A decision clears what 1510 carries; the VAT it moves is what the same invoice
# moves when its öre is booked at payment.
# 799.80 + 199.95 = 999.75, to pay 1 000.
ROUNDED_UP = (Line("1510", 1000), Line("3001", 0, "799.80"), Line("2611", 0, "199.95"), Line("3740", 0, "0.25"))
UP = {"subtotal": D("799.80"), "vat_amount": D("199.95"), "total": D("999.75"), "remaining_amount": D("999.75")}
PART_PAID = {**UP, "status": "partially_paid", "paid_amount": D(500), "remaining_amount": D("499.75")}
# 800.32 + 200.08 = 1 000.40, to pay 1 000.
ROUNDED_DOWN = (Line("1510", 1000), Line("3740", "0.40"), Line("3001", 0, "800.32"), Line("2611", 0, "200.08"))
DOWN = {"subtotal": D("800.32"), "vat_amount": D("200.08"), "total": D("1000.40"), "remaining_amount": D("1000.40")}


@pytest.mark.asyncio
class TestAnInvoiceWhoseIssueVerifikatBookedItsOresavrundning:
  async def test_konstaterad_writes_off_the_1000_on_1510_not_the_999_75_of_the_reskontra(self, w: World) -> None:
    await w.issue(*ROUNDED_UP, **UP)
    outcome = await w.confirmed()
    assert outcome["amount"] == 1000
    assert await w.booked(outcome) == dec(("6351", "800.05", 0), ("2611", "199.95", 0), ("1510", 0, 1000))
    [row] = await w.decisions()
    assert (row["amount"], row["net_amount"], row["vat_amount"]) == (1000, D("800.05"), D("199.95"))
    # The share is stored as the number it is.
    assert row["vat_by_rate"] == [{"account": "2611", "rate": 25, "vat": 199.95, "base": 799.8}]

  async def test_konstaterad_of_an_invoice_rounded_down_writes_off_the_1000_on_1510(self, w: World) -> None:
    await w.issue(*ROUNDED_DOWN, **DOWN)
    assert await w.booked(await w.confirmed()) == dec(("6351", "799.92", 0), ("2611", "200.08", 0), ("1510", 0, 1000))

  async def test_konstaterad_after_a_part_payment_writes_off_what_1510_carries_with_the_vat_of_the_reskontra(self, w: World) -> None:
    await w.issue(*ROUNDED_UP, **PART_PAID)
    # 199.95 x 499.75 / 999.75: the VAT the same invoice gives back when its öre is booked at payment.
    assert await w.booked(await w.confirmed()) == dec(("6351", "400.05", 0), ("2611", "99.95", 0), ("1510", 0, 500))

  async def test_moves_the_same_vat_as_the_same_invoice_whose_ore_is_booked_at_payment(self, w: World) -> None:
    plans = []
    for lines in (ROUNDED_UP, (Line("1510", "999.75"), Line("3001", 0, "799.80"), Line("2611", 0, "199.95"))):
      await w.issue(*lines, **PART_PAID, **({} if lines is ROUNDED_UP else {"invoice_number": "1043"}))
      state = await load_customer_loss_state(w.session, w.company, w.invoice)
      assert state is not None
      plans.append(plan_confirmed(state))
    at_issue, at_payment = plans
    assert at_issue.shares == at_payment.shares
    assert (at_issue.amount, at_payment.amount) == (500, D("499.75"))

  async def test_konstaterad_after_a_credit_note_writes_off_what_1510_still_carries(self, w: World) -> None:
    await w.issue(*ROUNDED_UP, **{**UP, "remaining_amount": D("899.75")})
    credited = await w.voucher(Line("1510", 0, 100), Line("3001", 80), Line("2611", 20))
    await insert_invoice(
      w.session,
      w.company,
      w.user,
      status="sent",
      invoice_number="1043",
      credited_invoice_id=w.invoice,
      journal_entry_id=credited,
      subtotal=D(-80),
      vat_amount=D(-20),
      total=D(-100),
    )
    state = await load_customer_loss_state(w.session, w.company, w.invoice)
    assert state is not None
    assert (state.basis, state.open_vat, state.to_pay_rounding) == (900, {"2611": D("179.95")}, None)
    assert await w.booked(await w.confirmed()) == dec(("6351", "720.05", 0), ("2611", "179.95", 0), ("1510", 0, 900))

  async def test_befarad_reserves_the_1000_on_1510_net_of_its_vat(self, w: World) -> None:
    await w.issue(*ROUNDED_UP, **UP)
    assert await w.booked(await w.doubtful()) == dec(("6352", "800.05", 0), ("1519", 0, "800.05"))

  async def test_a_part_payment_releases_the_reserve_down_to_what_1510_still_carries_net_of_vat(self, w: World) -> None:
    await w.issue(*ROUNDED_UP, **UP)
    await w.doubtful()
    await w.change(status="partially_paid", paid_amount=D(500), remaining_amount=D("499.75"))
    # 500 left on 1510, of which 99.95 VAT: the reserve stays at 400.05.
    assert await w.booked(await w.release()) == dec(("1519", 400, 0), ("6352", 0, 400))

  async def test_the_dialog_previews_what_is_booked(self, w: World) -> None:
    await w.issue(*ROUNDED_UP, **UP)
    view = await w.view()
    confirmed, doubtful = view["confirmed"], view["doubtful"]
    assert (confirmed["available"], confirmed["amount"], confirmed["net"], confirmed["vat"]) == (True, 1000, D("800.05"), D("199.95"))
    assert (doubtful["available"], doubtful["reserve"]) == (True, D("800.05"))
    assert await w.booked(await w.confirmed()) == [tuple(line.values()) for line in confirmed["lines"]]

  @pytest.mark.parametrize(
    "lines",
    [
      pytest.param([Line("1510", "1001.25"), Line("3001", 0, "801.05"), Line("2611", 0, "199.95"), Line("3740", 0, "0.25")], id="a krona or more"),
      pytest.param([Line("1510", "1000.75"), Line("3001", 0, "799.80"), Line("2611", 0, "199.95"), Line("3740", 0, 1)], id="exactly a krona on 3740"),
      pytest.param([Line("1510", "999.50"), Line("3001", 0, "799.55"), Line("2611", 0, "199.95")], id="no öre on 3740"),
      pytest.param([Line("1510", "999.50"), Line("3001", 0, "799.30"), Line("2611", 0, "199.95"), Line("3740", 0, "0.25")], id="3740 does not explain it"),
    ],
  )
  async def test_still_refuses_any_other_gap_between_1510_and_the_reskontra(self, w: World, lines: list[Line]) -> None:
    await w.issue(*lines, **UP)
    assert await w.confirmed() == await w.doubtful() == {"ok": False, "code": "CUSTOMER_LOSS_LEDGER_MISMATCH"}
    await w.nothing_booked()

  async def test_refuses_a_claim_1510_no_longer_carries(self, w: World) -> None:
    # Rounded down, paid 1 000 through a linked verifikat: 1510 is cleared, the reskontra still says 0.40.
    await w.issue(*ROUNDED_DOWN, **{**DOWN, "status": "partially_paid", "paid_amount": D(1000), "remaining_amount": D("0.40")})
    assert await w.confirmed() == {"ok": False, "code": "CUSTOMER_LOSS_LEDGER_MISMATCH"}
    await w.nothing_booked()

  # 1 000.40 to pay 1 000, paid 999.95: 1510 carries 0.05, the reskontra 0.45, and the reskontra's VAT (0.09) is more than 1510 carries.
  ALMOST_PAID = {"status": "partially_paid", "paid_amount": D("999.95"), "remaining_amount": D("0.45")}

  async def test_rounded_down_with_less_than_the_ore_left_refuses_konstaterad_and_befarad(self, w: World) -> None:
    await w.issue(*ROUNDED_DOWN, **{**DOWN, **self.ALMOST_PAID})
    assert await w.confirmed() == await w.doubtful() == {"ok": False, "code": "CUSTOMER_LOSS_LEDGER_MISMATCH"}
    await w.nothing_booked()

  async def test_rounded_down_with_less_than_the_ore_left_keeps_the_reserve_on_the_reskontra_figure(self, w: World) -> None:
    await w.issue(*ROUNDED_DOWN, **DOWN)
    assert await w.booked(await w.doubtful()) == dec(("6352", "799.92", 0), ("1519", 0, "799.92"))
    await w.change(**self.ALMOST_PAID)
    # The reskontra's 0.45 net of its 0.09 VAT stays reserved: 799.92 - 0.36.
    assert await w.booked(await w.release()) == dec(("1519", "799.56", 0), ("6352", 0, "799.56"))


SMALL = (Line("1510", 625), Line("3001", 0, 500), Line("2611", 0, 125))
SMALL_INVOICE = {"subtotal": D(500), "vat_amount": D(125), "total": D(625), "remaining_amount": D(625)}


async def open_collection_case(w: World) -> str:
  case = await insert_row(
    w.session,
    CollectionCase,
    {
      "company_id": str(w.company),
      "invoice_id": str(w.invoice),
      "connection_id": await insert_connection(w.session, w.company, w.user),
      "origin": "handover",
      "start_step": "reminder",
      "submission_status": "registered",
      "provider_case_ref": f"ref-{uuid4()}",
      "stage": "reminder",
      "claim_amount": 625,
      "bank_check": {"outcome": "pass"},
      "is_open": True,
    },
  )
  return str(case["id"])


@pytest.mark.asyncio
class TestAtervunnen:
  async def test_books_the_payment_on_3950_and_reports_the_vat_again(self, w: World) -> None:
    await w.written_off(*SMALL, **SMALL_INVOICE)
    outcome = await w.recovered(125)
    assert await w.booked(outcome) == dec(("1930", 125, 0), ("3950", 0, 100), ("2611", 0, 25))
    row = (await w.decisions())[-1]
    assert (row["kind"], row["net_amount"], row["vat_amount"], str(row["entry_date"])) == ("recovered", 100, 25, "2026-07-01")
    assert outcome["invoiceStatus"] == "written_off"
    assert (await w.entries())[-1]["description"] == "Återvunnen kundförlust faktura 1042 (Utdelning i konkursen)"

  @pytest.mark.parametrize("named", [{"paymentAccount": None}, {}])
  async def test_with_no_account_named_the_money_lands_on_the_primary_bank_account(self, w: World, named: dict[str, Any]) -> None:
    await w.session.execute(
      text("""
        INSERT INTO cash_accounts (company_id, bank_name, bankgiro, name, currency, ledger_account, enabled, is_primary, source)
        VALUES (:c, 'Testbanken', '5050-1055', 'Företagskonto', 'SEK', '1931', true, true, 'manual')
      """),
      {"c": w.company},
    )
    await w.written_off(*SMALL, **SMALL_INVOICE)
    params = {"invoiceId": str(w.invoice), "amount": D(125), "entryDate": "2026-07-01", "reason": "Utdelning", "decidedBy": w.user, **named}
    outcome = await record_recovered_loss(w.session, w.company, w.user, params)
    assert (await w.booked(outcome))[0] == ("1931", 125, 0)

  async def test_refuses_more_than_was_written_off_an_open_invoice_and_a_never_booked_write_off(self, w: World) -> None:
    await w.issue(*SMALL, **SMALL_INVOICE)
    assert await w.recovered(125) == {"ok": False, "code": "CUSTOMER_LOSS_NOT_WRITTEN_OFF"}
    await w.confirmed()
    assert await w.recovered("625.01") == {"ok": False, "code": "CUSTOMER_LOSS_RECOVERY_EXCEEDS", "details": {"left": 625}}
    await upsert_settings(w.session, w.company, w.user, accounting_method="cash")
    await w.written_off(invoice_number="1043")
    assert await w.recovered(125) == {"ok": False, "code": "CUSTOMER_LOSS_RECOVERY_NOT_BOOKED"}
    assert (await w.view())["recovery"] == {"booked": False, "left": 1250, "closing": [], "caseOpen": False, "available": False}
    assert await w.recovered(125, invoiceId=str(uuid4())) == {"ok": False, "code": "CUSTOMER_LOSS_INVOICE_NOT_FOUND"}
    assert [d["kind"] for d in await w.decisions()] == ["confirmed", "confirmed"]

  async def test_refuses_a_direct_payment_while_the_collection_case_is_open_and_books_one_the_agency_collected(self, w: World) -> None:
    await w.issue(*SMALL, **SMALL_INVOICE)
    case_id = await open_collection_case(w)
    await w.confirmed()
    # The agency must hear of a payment straight to the company first.
    assert await w.recovered(125) == {"ok": False, "code": "CUSTOMER_LOSS_RECOVERY_CASE_OPEN"}
    recovery = (await w.view())["recovery"]
    assert (recovery["caseOpen"], recovery["available"]) == (True, False)
    assert len(await w.entries()) == 1
    # Money the agency collected and reported is booked with the case open.
    record = await insert_document(w.session, w.company, w.user)
    outcome = await w.recovered(125, paymentAccount="1689", fromCollectedPayment=True, evidenceDocumentId=str(record))
    assert (await w.booked(outcome))[0] == ("1689", 125, 0)
    row = (await w.decisions())[-1]
    assert (row["evidence_document_id"], str(row["case_id"])) == (record, case_id)


@pytest.mark.asyncio
class TestARecoveryOfAnOreRoundedInvoice:
  # 999.75 to pay 1 000, its öre left for the payment: the write-off took 999.75 off 1510.
  UP_AT_PAYMENT = (Line("1510", "999.75"), Line("3001", 0, "799.80"), Line("2611", 0, "199.95"))
  # 1 000.40 to pay 1 000, its öre left for the payment: the write-off took 1 000.40 off 1510.
  DOWN_AT_PAYMENT = (Line("1510", "1000.40"), Line("3001", 0, "800.32"), Line("2611", 0, "200.08"))

  @staticmethod
  async def refused_with(w: World, amount: Any, left: Any) -> None:
    assert await w.recovered(amount) == {"ok": False, "code": "CUSTOMER_LOSS_RECOVERY_EXCEEDS", "details": {"left": D(str(left))}}

  @staticmethod
  async def last_amounts(w: World) -> tuple[Any, Any, Any]:
    row = (await w.decisions())[-1]
    return row["amount"], row["net_amount"], row["vat_amount"]

  async def test_a_payment_of_att_betala_closes_a_claim_rounded_up_the_ore_credited_to_3740(self, w: World) -> None:
    await w.written_off(*self.UP_AT_PAYMENT, **UP)
    outcome = await w.recovered(1000)
    assert outcome["amount"] == D("999.75")
    assert await w.booked(outcome) == dec(("1930", 1000, 0), ("3950", 0, "799.80"), ("2611", 0, "199.95"), ("3740", 0, "0.25"))
    assert await self.last_amounts(w) == (D("999.75"), D("799.80"), D("199.95"))

  async def test_a_payment_of_att_betala_closes_a_claim_rounded_down_reporting_every_vat_ore_again(self, w: World) -> None:
    await w.written_off(*self.DOWN_AT_PAYMENT, **DOWN)
    outcome = await w.recovered(1000)
    assert outcome["amount"] == D("1000.40")
    assert await w.booked(outcome) == dec(("1930", 1000, 0), ("3950", 0, "800.32"), ("2611", 0, "200.08"), ("3740", "0.40", 0))
    assert await self.last_amounts(w) == (D("1000.40"), D("800.32"), D("200.08"))

  async def test_the_agencys_last_part_payment_of_att_betala_closes_the_claim(self, w: World) -> None:
    await w.written_off(*self.UP_AT_PAYMENT, **UP)
    # 199.95 x 500 / 999.75 = 100 VAT. 499.75 left, the agency pays the last 500.
    await w.recovered(500)
    assert await self.last_amounts(w) == (500, 400, 100)
    outcome = await w.recovered(500, paymentAccount="1689", fromCollectedPayment=True)
    assert outcome["amount"] == D("499.75")
    assert await w.booked(outcome) == dec(("1689", 500, 0), ("3950", 0, "399.80"), ("2611", 0, "99.95"), ("3740", 0, "0.25"))

  async def test_with_the_ore_booked_at_issue_att_betala_closes_as_before_and_the_exact_total_closes_too(self, w: World) -> None:
    await w.written_off(*ROUNDED_UP, **UP)
    outcome = await w.recovered(1000)
    assert outcome["amount"] == 1000
    assert await w.booked(outcome) == dec(("1930", 1000, 0), ("3950", 0, "800.05"), ("2611", 0, "199.95"))
    await w.written_off(*ROUNDED_UP, **UP, invoice_number="1043")
    outcome = await w.recovered("999.75")
    assert outcome["amount"] == 1000
    assert await w.booked(outcome) == dec(("1930", "999.75", 0), ("3950", 0, "800.05"), ("2611", 0, "199.95"), ("3740", "0.25", 0))

  async def test_any_other_gap_is_not_rounding_above_what_is_left_is_refused_below_it_is_a_part_payment(self, w: World) -> None:
    await w.written_off(*self.UP_AT_PAYMENT, **UP)
    await self.refused_with(w, "1000.50", "999.75")
    await self.refused_with(w, "999.90", "999.75")
    assert len(await w.entries()) == 1
    # 999.50 is 0.25 short of what is left, and the invoice asked for 1 000: a part payment, no 3740.
    outcome = await w.recovered("999.50")
    assert outcome["amount"] == D("999.50")
    assert [account for account, _, _ in await w.booked(outcome)] == ["1930", "3950", "2611"]

  async def test_a_claim_already_recovered_in_full_takes_nothing_more_not_even_its_ore(self, w: World) -> None:
    await w.written_off(*self.UP_AT_PAYMENT, **UP)
    await w.recovered("999.75")
    await self.refused_with(w, "0.25", 0)
    assert len(await w.entries()) == 2

  async def test_once_a_credit_note_changed_what_the_invoice_asks_for_only_what_is_left_closes_the_claim(self, w: World) -> None:
    await w.issue(*self.UP_AT_PAYMENT, **{**UP, "remaining_amount": D("899.75")})
    credited = await w.voucher(Line("1510", 0, 100), Line("3001", 80), Line("2611", 20))
    await insert_invoice(
      w.session,
      w.company,
      w.user,
      status="sent",
      invoice_number="1043",
      credited_invoice_id=w.invoice,
      journal_entry_id=credited,
      subtotal=D(-80),
      vat_amount=D(-20),
      total=D(-100),
    )
    assert (await w.confirmed())["ok"]
    await self.refused_with(w, 900, "899.75")
    recovery = (await w.view())["recovery"]
    assert (recovery["left"], recovery["closing"]) == (D("899.75"), [])

  async def test_an_invoice_whose_total_is_whole_kronor_closes_only_on_what_is_left_whatever_3740_holds(self, w: World) -> None:
    # Imported: total 1 000 on 1510 with 0.25 on 3740 from the source system.
    await w.written_off(*ROUNDED_UP, subtotal=D("800.05"), vat_amount=D("199.95"), total=D(1000), remaining_amount=D(1000))
    recovery = (await w.view())["recovery"]
    assert (recovery["left"], recovery["closing"]) == (1000, [])
    outcome = await w.recovered("999.75")
    assert outcome["amount"] == D("999.75")
    assert [account for account, _, _ in await w.booked(outcome)] == ["1930", "3950", "2611"]

  async def test_the_dialog_may_send_att_betala_as_well_as_what_is_left(self, w: World) -> None:
    await w.written_off(*self.UP_AT_PAYMENT, **UP)
    assert (await w.view())["recovery"] == {"booked": True, "left": D("999.75"), "closing": [1000], "caseOpen": False, "available": True}
    await w.written_off(*ROUNDED_UP, **UP, invoice_number="1043")
    recovery = (await w.view())["recovery"]
    assert (recovery["left"], recovery["closing"]) == (1000, [D("999.75")])


@pytest.mark.asyncio
class TestTheView:
  """The rest of the view, whose shape the page reads; services.test.ts only asked for its amounts."""

  async def test_an_overdue_invoice_with_a_reserve(self, w: World) -> None:
    await w.issue(*PLAIN)
    reserved = await w.doubtful()
    view = json.loads(bytes(_json(await w.view()).body))
    assert view == {
      "enabled": True,
      "menuVisible": True,
      "invoiceStatus": "overdue",
      "accountingMethod": "accrual",
      "booked": True,
      "remaining": 1250,
      "reserve": 1000,
      "caseOpen": False,
      "doubtful": {"available": False, "refusal": "CUSTOMER_LOSS_ALREADY_RESERVED"},
      "confirmed": {
        "available": True,
        "amount": 1250,
        "net": 1000,
        "vat": 250,
        "shares": [{"account": "2611", "rate": 25, "vat": 250, "base": 1000}],
        "reserveReleased": 1000,
        "lines": [
          {"account_number": "6351", "debit_amount": 1000, "credit_amount": 0},
          {"account_number": "2611", "debit_amount": 250, "credit_amount": 0},
          {"account_number": "1510", "debit_amount": 0, "credit_amount": 1250},
          {"account_number": "1519", "debit_amount": 1000, "credit_amount": 0},
          {"account_number": "6352", "debit_amount": 0, "credit_amount": 1000},
        ],
      },
      "recovery": None,
      "decisions": [
        {
          "id": reserved["writeOffId"],
          "kind": "doubtful",
          "entry_date": "2026-06-01",
          "amount": 1250,
          "net_amount": 1000,
          "vat_amount": 250,
          "journal_entry_id": reserved["journalEntryId"],
          "evidence_document_id": None,
          "reason": "Kunden svarar inte",
          "annulled": False,
        }
      ],
    }
    assert (await w.view(enabled=False))["menuVisible"] is False

  async def test_a_never_booked_kontantmetod_invoice_previews_no_voucher_and_a_written_off_one_only_a_recovery(self, w: World) -> None:
    await upsert_settings(w.session, w.company, w.user, accounting_method="cash")
    await w.issue()
    view = await w.view()
    assert view["doubtful"] == {"available": False, "refusal": "CUSTOMER_LOSS_DOUBTFUL_NOT_BOOKED"}
    assert (view["confirmed"]["amount"], view["confirmed"]["lines"]) == (1250, None)
    await w.confirmed()
    assert (await w.view())["confirmed"] == {"available": False, "refusal": "CUSTOMER_LOSS_INVOICE_NOT_OPEN"}


@pytest.mark.asyncio
class TestStornoOfAKundforlustVoucher:
  async def reverse(self, w: World, outcome: dict[str, Any], day: str = "2026-07-10") -> dict[str, Any]:
    return dict(await reverse_entry(w.session, w.company, w.user, outcome["journalEntryId"], day))

  async def test_is_refused_while_a_later_decision_stands_and_allowed_for_the_latest(self, w: World) -> None:
    await w.issue(*SMALL, **SMALL_INVOICE)
    loss, recovery = await w.confirmed(), await w.recovered(125)
    with pytest.raises(CustomerLossReversalRefusedError):
      await assert_customer_loss_reversible(w.session, w.company, loss["journalEntryId"])
    await assert_customer_loss_reversible(w.session, w.company, recovery["journalEntryId"])
    # reverse_entry() asks before a voucher number is spent.
    with pytest.raises(CustomerLossReversalRefusedError):
      await self.reverse(w, loss)
    assert [e["status"] for e in await w.entries()] == ["posted", "posted"]

  async def test_is_allowed_once_the_later_decision_is_annulled_and_for_a_voucher_without_a_decision(self, w: World) -> None:
    await w.issue(*SMALL, **SMALL_INVOICE)
    loss, recovery = await w.confirmed(), await w.recovered(125)
    await self.reverse(w, recovery)
    await assert_customer_loss_reversible(w.session, w.company, loss["journalEntryId"])
    assert [d["annulled"] for d in (await w.view())["decisions"]] == [False, True, False]
    assert (await w.view())["recovery"]["left"] == 625
    await assert_customer_loss_reversible(w.session, w.company, str(uuid4()))

  async def test_records_the_annulment_on_the_storno_voucher_and_date(self, w: World) -> None:
    await w.issue(*SMALL, **SMALL_INVOICE)
    loss = await w.confirmed()
    storno = await self.reverse(w, loss, "2026-06-10")
    row = (await w.decisions())[-1]
    assert str(row["id"]) == decision_id(str(w.invoice), "annulled", 0)
    assert (row["kind"], str(row["reverses_id"]), str(row["journal_entry_id"])) == ("annulled", loss["writeOffId"], str(storno["id"]))
    assert (str(row["entry_date"]), row["amount"], row["decided_by"]) == ("2026-06-10", 625, w.user)
    assert row["vat_by_rate"] == [{"account": "2611", "rate": 25, "vat": 125, "base": 500}]
    assert row["reason"] == "Verifikationen återförd (storno)"
    assert (await invoice_row(w.session, w.invoice))["status"] == "overdue"

  async def test_is_not_recorded_for_a_person_who_may_not_write_and_never_raises(self, w: World) -> None:
    await w.issue(*SMALL, **SMALL_INVOICE)
    loss = await w.confirmed()
    await set_role(w.session, w.company, w.user, "viewer")
    # The storno stands; the annulment is not recorded (and logged).
    storno = {"id": str(uuid4()), "entry_date": "2026-06-10"}
    await sync_customer_loss_after_reversal(w.session, w.company, w.user, loss["journalEntryId"], storno)
    assert [d["kind"] for d in await w.decisions()] == ["confirmed"]
    assert (await invoice_row(w.session, w.invoice))["status"] == "written_off"

  async def test_a_database_failure_leaves_the_stornos_transaction_usable(self, w: World) -> None:
    await w.issue(*SMALL, **SMALL_INVOICE)
    loss = await w.confirmed()
    async with refuse(w.session, "invoice_write_offs", "INSERT"):
      storno = await self.reverse(w, loss)
    assert storno["status"] == "posted"
    # Also when the failure is a read of its own.
    await w.session.execute(text("ALTER TABLE invoice_write_offs RENAME TO invoice_write_offs_gone"))
    await sync_customer_loss_after_reversal(w.session, w.company, w.user, loss["journalEntryId"], storno)
    await w.session.execute(text("ALTER TABLE invoice_write_offs_gone RENAME TO invoice_write_offs"))
    assert [d["kind"] for d in await w.decisions()] == ["confirmed"]


class TestTheInvoicesOwnOresavrundning:
  INVOICE: dict[str, Any] = {"total": D("999.75"), "currency": "SEK", "ore_rounding": None}

  def rounding(self, company: bool | None, credited: bool = False, **invoice: Any) -> Decimal | None:
    return invoice_to_pay_rounding({**self.INVOICE, **invoice}, company_ore_rounding=company, credited=credited)

  def test_is_att_betala_less_the_total_on_by_default(self) -> None:
    assert self.rounding(None) == D("0.25")
    assert self.rounding(True, total=D("1000.40")) == D("-0.4")

  def test_follows_the_invoices_own_flag_before_the_companys_setting(self) -> None:
    assert self.rounding(False) == 0
    assert self.rounding(False, ore_rounding=True) == D("0.25")
    assert self.rounding(True, ore_rounding=False) == 0

  def test_is_0_in_another_currency_or_on_whole_kronor_and_unknown_once_credited(self) -> None:
    assert self.rounding(True, currency="EUR") == 0
    assert self.rounding(True, total=D(1000)) == 0
    assert self.rounding(True, credited=True) is None


class TestDecisionDescription:
  def test_names_the_invoice_and_the_reason_capped_for_the_voucher_text(self) -> None:
    assert decision_description("Konstaterad kundförlust", "1042", "  Konkurs \n beslutad ") == "Konstaterad kundförlust faktura 1042 (Konkurs beslutad)"
    assert decision_description("Konstaterad kundförlust", "1042", " ") == "Konstaterad kundförlust faktura 1042"
    capped = decision_description("Konstaterad kundförlust", "1042", "x" * 300)
    assert (len(capped), capped[-3:]) == (250, "x…)")
    assert invoice_label({"id": "0123456789", "invoice_number": None}) == "utkast 01234567"


@pytest.mark.asyncio
class TestRecordInvoiceWriteOff:
  """What the SQL function refused: the decision row can never say something else than its voucher."""

  @staticmethod
  async def record(w: World, entry: UUID | None, **overrides: Any) -> dict[str, Any]:
    source = None if entry is None else (await w.session.execute(text("SELECT source_id FROM journal_entries WHERE id = :e"), {"e": entry})).scalar_one()
    values: dict[str, Any] = {
      "write_off_id": source or uuid4(),
      "company_id": w.company,
      "invoice_id": w.invoice,
      "kind": "confirmed",
      "entry_date": date(2026, 6, 1),
      "amount": D(1250),
      "net_amount": D(1000),
      "vat_amount": D(250),
      "vat_by_rate": [{"account": "2611", "rate": 25, "vat": D(250), "base": D(1000)}],
      "reserve_released": D(0),
      "journal_entry_id": entry,
      "evidence_document_id": await insert_document(w.session, w.company, w.user),
      "reason": "Konkurs",
      "case_id": None,
      "reverses_id": None,
      "decided_by": w.user,
      **overrides,
    }
    return await record_invoice_write_off(w.session, **values)

  @staticmethod
  async def loss_voucher(w: World) -> UUID:
    lines = (Line("6351", 1000), Line("2611", 250), Line("1510", 0, 1250))
    return await w.voucher(*lines, source_type="customer_loss", source_id=uuid4(), day=date(2026, 6, 1))

  @pytest.mark.parametrize(
    ("overrides", "message"),
    [
      ({"entry_date": date(2026, 6, 2)}, "CUSTOMER_LOSS_VOUCHER_MISMATCH: the row date must be the voucher date"),
      ({"write_off_id": UUID(int=1)}, "CUSTOMER_LOSS_VOUCHER_MISMATCH: the voucher is not this decision's posted customer_loss voucher"),
      ({"journal_entry_id": UUID(int=1)}, "CUSTOMER_LOSS_VOUCHER_MISMATCH: voucher"),
      ({"amount": D("1249.99")}, "CUSTOMER_LOSS_VOUCHER_MISMATCH: the voucher's 1519 and 151x lines do not carry the decision's amounts"),
      ({"reserve_released": D(1)}, "CUSTOMER_LOSS_VOUCHER_MISMATCH: the voucher's 1519 and 151x lines do not carry the decision's amounts"),
      ({"kind": "recovered"}, "CUSTOMER_LOSS_VOUCHER_MISMATCH: the voucher's 1519 and 151x lines do not carry the decision's amounts"),
      ({"vat_amount": D(249)}, "CUSTOMER_LOSS_VAT_MISMATCH: vat_by_rate does not add up to vat_amount"),
      (
        {"vat_by_rate": [{"account": "2611", "rate": 25, "vat": D(250), "base": D(999)}]},
        "CUSTOMER_LOSS_VAT_MISMATCH: vat_by_rate does not add up to vat_amount",
      ),
      ({"vat_by_rate": [{"account": "2611", "rate": 25, "vat": D(250)}]}, "CUSTOMER_LOSS_VAT_MISMATCH: vat_by_rate does not add up to vat_amount"),
      (
        {"vat_by_rate": [{"account": "2621", "rate": 25, "vat": D(250), "base": D(1000)}]},
        "CUSTOMER_LOSS_VAT_MISMATCH: the voucher's output VAT lines differ from vat_by_rate",
      ),
      ({"evidence_document_id": UUID(int=1)}, "CUSTOMER_LOSS_EVIDENCE_NOT_FOUND: document"),
      ({"case_id": UUID(int=1)}, "CUSTOMER_LOSS_CASE_MISMATCH: case"),
      ({"invoice_id": UUID(int=1)}, "CUSTOMER_LOSS_INVOICE_NOT_FOUND: invoice"),
      ({"kind": "annulled"}, "CUSTOMER_LOSS_ANNUL_INVALID: nothing to annul"),
      ({"kind": "other"}, "CUSTOMER_LOSS_KIND_INVALID: other"),
    ],
  )
  async def test_refuses_a_decision_its_voucher_does_not_carry(self, w: World, overrides: dict[str, Any], message: str) -> None:
    await w.issue(*PLAIN)
    with pytest.raises(RpcError) as refused:
      await self.record(w, await self.loss_voucher(w), **overrides)
    assert refused.value.message.startswith(message)
    assert await w.decisions() == []
    assert (await invoice_row(w.session, w.invoice))["status"] == "overdue"

  async def test_a_claim_on_the_ledger_is_written_off_by_a_voucher(self, w: World) -> None:
    await w.issue(*PLAIN)
    with pytest.raises(RpcError, match="a claim on the ledger is written off by a voucher"):
      await self.record(w, None, net_amount=D(1250), vat_amount=D(0), vat_by_rate=[])

  async def test_an_annulment_gives_the_invoice_its_open_status_back_the_latest_decision_first(self, w: World) -> None:
    await w.issue(*PLAIN)
    first, loss = await w.doubtful(), await w.confirmed()
    storno = await w.voucher(Line("1510", 1250), Line("6351", 0, 1000), Line("2611", 0, 250), source_type="storno", day=date(2026, 6, 2))
    annulment: dict[str, Any] = {"kind": "annulled", "entry_date": date(2026, 6, 2), "evidence_document_id": None, "write_off_id": uuid4()}
    with pytest.raises(RpcError, match="an annulment names the storno of the decision's voucher"):
      await self.record(w, None, **annulment, journal_entry_id=storno, reverses_id=loss["writeOffId"])

    async def storno_of(outcome: dict[str, Any]) -> UUID:
      """The voucher's storno, as reverse_entry() leaves it."""
      lines = [Line(account, credit, debit) for account, debit, credit in await w.lines(outcome["journalEntryId"])]
      seeded = Seeded(user_id=w.user, company_id=w.company, fiscal_period_id=w.period)
      return await insert_posted_journal_entry(
        w.session,
        seeded,
        voucher_number=next(w.vouchers),
        voucher_series="B",
        entry_date=date(2026, 6, 2),
        lines=lines,
        source_type="storno",
        reverses_id=UUID(outcome["journalEntryId"]),
      )

    with pytest.raises(RpcError, match="CUSTOMER_LOSS_ANNUL_NOT_LATEST"):
      await self.record(w, None, **annulment, journal_entry_id=await storno_of(first), reverses_id=first["writeOffId"])
    of_loss = await storno_of(loss)
    answer = await self.record(w, None, **annulment, journal_entry_id=of_loss, reverses_id=loss["writeOffId"], amount=D(1))
    assert answer == {"id": str(annulment["write_off_id"]), "invoice_status": "overdue"}
    row = (await w.decisions())[-1]
    # The annulment undoes exactly what the decision recorded.
    assert (row["amount"], row["vat_amount"], row["reserve_released"], row["vat_by_rate"][0]["vat"]) == (1250, 250, 1000, 250)
    assert (await invoice_row(w.session, w.invoice))["status"] == "overdue"
    with pytest.raises(RpcError, match="already annulled"):
      await self.record(w, None, **annulment, journal_entry_id=of_loss, reverses_id=loss["writeOffId"])
