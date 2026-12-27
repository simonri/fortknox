"""Port of src/lib/invoices/__tests__/book-customer-bank-match.test.ts (21 cases): what only bookCustomerBankMatch can be
asked, the compare-and-sets, the unwind, and what stands afterwards. The doors' own suites pin what each door answers.

The TS answered from queued rows and read the update payloads; here the bank row, the invoice, the payment rows and the
verifikat are database rows and the cases read what stands. The seams the TS mocked (the engine, the chart check, the
duplicate detector, the match log, the retired suggestions, the underlag step, the filed VAT warning) are the match route
suite's (`mi`, `recorder`) or replaced here. A concurrent request's write runs inside the faked engine call, between the
gate's read and the claim. TestThePostingPort is Fortknox's own: the TS pinned the payment's event in the pg parity suite.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping import engine, invoice_entries
from api.bookkeeping.fiscal_year_service import OperationContext
from api.invoices import book_customer_bank_match as match_module
from api.models.user import User
from api.settings import settings
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import fetch_row, insert_document, insert_transaction, refuse, replica
from api.tests.banking.match_fakes import Recorder, insert_invoice, insert_items, recorder
from api.tests.banking.test_transaction_match_invoice_route import MI, issued, mi, payments
from api.tests.bookkeeping.test_invoice_payment_entries_engine_input import events_of
from api.tests.invoicing.conftest import upsert_settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio
__all__ = ["mi", "recorder"]

DAY = date(2024, 6, 15)
# The mi fixture replaces the kontantmetoden builder; the posting port cases run the real one.
CREATE_INVOICE_CASH_ENTRY = invoice_entries.create_invoice_cash_entry


@dataclass
class World:
  session: AsyncSession
  company: UUID
  user: User
  mi: MI
  tx: UUID
  invoice: UUID
  registration: UUID
  # filedPeriodVoucherWarning's answer (an exception it rejects with), and what it was asked.
  filed: Any = None
  filed_calls: list[tuple[str, str, str]] = field(default_factory=list)
  underlag: list[tuple[str, str, str]] = field(default_factory=list)

  async def book(self, **args: Any) -> dict[str, Any]:
    ctx = OperationContext(session=self.session, company_id=self.company, user_id=self.user.id, log=structlog.get_logger("test"))
    return await match_module.book_customer_bank_match(ctx, {"transactionId": self.tx, "invoiceId": self.invoice, "overrideVia": "dashboard_force", **args})

  async def set_row(self, **columns: Any) -> None:
    async with replica(self.session):
      sets = ", ".join(f"{k} = :{k}" for k in columns)
      await self.session.execute(text(f"UPDATE transactions SET {sets} WHERE id = :id"), {**columns, "id": self.tx})

  async def stale_pointer(self) -> UUID:
    """The row still points at its own categorization, reversed since."""
    entry = await posted_entry(self.session, self.company, self.user, [("1930", 1500, 0), ("3001", 0, 1500)])
    async with replica(self.session):
      await self.session.execute(
        text("UPDATE journal_entries SET status = 'reversed', source_type = 'bank_transaction', source_id = :t WHERE id = :id"), {"t": self.tx, "id": entry}
      )
    await self.set_row(journal_entry_id=entry)
    return entry

  async def row(self) -> dict[str, Any]:
    return await fetch_row(self.session, "transactions", self.tx)

  async def invoice_row(self) -> dict[str, Any]:
    return await fetch_row(self.session, "invoices", self.invoice)

  @property
  def payment_entry(self) -> str:
    return self.mi.ids[self.mi.entry_label]

  def cancelled(self) -> list[str]:
    return [entry_id for _, _, entry_id in self.mi.cancelled]


@pytest_asyncio.fixture
async def w(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User, mi: MI, recorder: Recorder) -> World:
  await upsert_settings(session, company, user.id, accounting_method="accrual", entity_type="aktiebolag")
  registration = await issued(session, company, user, 1500, [("3001", 1200), ("2611", 300)])
  invoice = await insert_invoice(
    session, company, user.id, total=1500, subtotal=1200, vat_amount=300, invoice_date=date(2024, 6, 1), journal_entry_id=registration
  )
  async with replica(session):
    tx = await insert_transaction(session, company, user.id, amount=1500, tx_date=DAY, category="income_products", potential_invoice_id=invoice)
  world = World(session, company, user, mi, tx, invoice, registration)

  async def propagate(_session: Any, company_id: Any, tx_id: Any, entry_id: Any) -> None:
    world.underlag.append((str(company_id), str(tx_id), str(entry_id)))

  async def filed(_session: Any, company_id: Any, posting: Any, subject: str) -> Any:
    world.filed_calls.append((str(company_id), posting["entry_date"], subject))
    if isinstance(world.filed, Exception):
      raise world.filed
    return world.filed

  monkeypatch.setattr(match_module, "propagate_underlag_for_booked_transaction", propagate)
  monkeypatch.setattr(match_module, "filed_period_voucher_warning", filed)
  return world


@pytest.fixture
def meanwhile(monkeypatch: pytest.MonkeyPatch, w: World) -> Callable[[Callable[[], Awaitable[Any]]], None]:
  """Runs another request's write after the gate's reads, right before the payment verifikat posts."""
  create = engine.create_journal_entry

  def install(write: Callable[[], Awaitable[Any]]) -> None:
    async def raced(*args: Any, **kwargs: Any) -> Any:
      await write()
      return await create(*args, **kwargs)

    monkeypatch.setattr(engine, "create_journal_entry", raced)

  return install


async def settle_elsewhere(w: World) -> None:
  async with replica(w.session):
    await w.session.execute(text("UPDATE invoices SET status = 'paid' WHERE id = :i"), {"i": w.invoice})


class TestTheClaim:
  async def test_claims_a_free_row_by_a_compare_and_set_on_its_empty_pointer_keeping_its_own_category(self, w: World) -> None:
    outcome = await w.book()
    assert outcome["ok"] is True, outcome
    assert (outcome["journalEntryId"], outcome["invoiceStatus"], outcome["category"]) == (w.payment_entry, "paid", "income_products")
    row = await w.row()
    assert (row["invoice_id"], str(row["journal_entry_id"]), row["potential_invoice_id"], row["reconciliation_method"], row["category"]) == (
      w.invoice,
      w.payment_entry,
      None,
      None,
      "income_products",
    )

  async def test_claims_a_stale_pointer_by_that_pointer_and_reverses_nothing(self, w: World) -> None:
    await w.stale_pointer()
    assert (await w.book())["ok"] is True
    assert str((await w.row())["journal_entry_id"]) == w.payment_entry
    assert w.mi.reversed == []

  async def test_cancels_the_verifikat_when_another_booking_took_the_row_between_the_gate_and_the_claim(self, w: World, meanwhile: Any) -> None:
    other = await posted_entry(w.session, w.company, w.user)
    meanwhile(lambda: w.set_row(journal_entry_id=other))
    before = await w.invoice_row()
    outcome = await w.book()
    assert (outcome["ok"], outcome["code"]) == (False, "MATCH_INVOICE_TX_ALREADY_BOOKED")
    assert (outcome["details"]["via"], outcome["details"]["voucher"]) == ("concurrent", None)
    assert w.cancelled() == [w.payment_entry]
    assert await w.invoice_row() == before
    assert (await w.row())["journal_entry_id"] == other

  async def test_cancels_the_verifikat_when_the_claim_fails_the_rows_guards_are_the_databases_last_word(self, w: World) -> None:
    async with refuse(w.session, "transactions", "UPDATE", "already booked on verifikat"):
      outcome = await w.book()
    assert (outcome["ok"], outcome["code"]) == (False, "MATCH_INVOICE_LINK_TX_FAILED")
    assert w.cancelled() == [w.payment_entry]


class TestAMatchThatStopsAfterTheVerifikatPosted:
  async def test_releases_the_row_and_cancels_the_verifikat_when_a_concurrent_request_settled_the_invoice(self, w: World, meanwhile: Any) -> None:
    meanwhile(lambda: settle_elsewhere(w))
    outcome = await w.book()
    assert (outcome["ok"], outcome["code"]) == (False, "MATCH_INVOICE_ALREADY_PAID")
    row = await w.row()
    assert (row["invoice_id"], row["journal_entry_id"], row["is_business"]) == (None, None, None)
    assert w.cancelled() == [w.payment_entry]

  @pytest.mark.parametrize(
    ("errcode", "code"), [("23505", "MATCH_INVOICE_DUPLICATE_PAYMENT"), ("XX000", "MATCH_INVOICE_RECORD_PAYMENT_FAILED")], ids=["duplicate", "failed"]
  )
  @pytest.mark.parametrize(
    ("status", "paid", "remaining"),
    # 100.10 and 1399.90 have no exact double: the undo must write back the amounts, not their binary expansions.
    [("sent", Decimal("0"), Decimal("1500")), ("partially_paid", Decimal("100.10"), Decimal("1399.90")), ("sent", None, Decimal("1500"))],
    ids=["unpaid", "ore", "null_paid"],
  )
  async def test_on_a_23505_payment_row_undoes_the_invoice_and_the_claim_and_cancels_the_verifikat(
    self, w: World, errcode: str, code: str, status: str, paid: Decimal | None, remaining: Decimal
  ) -> None:
    async with replica(w.session):
      await w.session.execute(
        text("UPDATE invoices SET status = :s, paid_amount = :p, remaining_amount = :r WHERE id = :i"), {"s": status, "p": paid, "r": remaining, "i": w.invoice}
      )
    await w.set_row(amount=remaining)
    async with refuse(w.session, "invoice_payments", "INSERT", "refused", errcode):
      outcome = await w.book()
    assert (outcome["ok"], outcome["code"]) == (False, code)
    invoice = await w.invoice_row()
    assert (invoice["status"], invoice["paid_at"], invoice["paid_amount"], invoice["remaining_amount"]) == (status, None, paid, remaining)
    row = await w.row()
    assert (row["invoice_id"], row["journal_entry_id"]) == (None, None)
    assert w.cancelled() == [w.payment_entry]

  async def test_restores_a_stale_pointer_and_a_suggestion_on_the_released_row(self, w: World, meanwhile: Any) -> None:
    stale = await w.stale_pointer()
    meanwhile(lambda: settle_elsewhere(w))
    assert (await w.book())["code"] == "MATCH_INVOICE_ALREADY_PAID"
    row = await w.row()
    assert (row["journal_entry_id"], row["potential_invoice_id"]) == (stale, w.invoice)

  async def test_names_the_verifikat_when_it_could_not_be_cancelled_a_partial_commit_never_a_clean_refusal(
    self, w: World, meanwhile: Any, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def refused(*_: Any, **__: Any) -> dict[str, Any]:
      return {"message": "refused"}

    monkeypatch.setattr(engine, "cancel_orphaned_entry", refused)
    meanwhile(lambda: settle_elsewhere(w))
    outcome = await w.book()
    assert (outcome["ok"], outcome["code"]) == (False, "MATCH_INVOICE_ALREADY_PAID")
    assert outcome["partialPostedIds"] == {"payment_journal_entry_id": w.payment_entry}
    assert outcome["details"]["posted_ids"] == {"payment_journal_entry_id": w.payment_entry}


class TestTheRowsOwnUnderlag:
  async def test_runs_the_one_step_on_the_payment_verifikat_once(self, w: World) -> None:
    assert (await w.book())["ok"] is True
    assert w.underlag == [(str(w.company), str(w.tx), w.payment_entry)]

  async def test_anchors_nothing_on_a_verifikat_the_match_cancels_anchoring_cannot_be_undone(self, w: World) -> None:
    async with refuse(w.session, "invoice_payments", "INSERT", errcode="XX000"):
      assert (await w.book())["ok"] is False
    assert w.cancelled() == [w.payment_entry]
    assert w.underlag == []

  async def test_a_refused_match_runs_no_step(self, w: World) -> None:
    await w.set_row(journal_entry_id=await posted_entry(w.session, w.company, w.user))
    assert (await w.book())["ok"] is False
    assert w.underlag == []


class TestWhatEveryDoorNowGets:
  @staticmethod
  def candidate(entry_id: UUID) -> dict[str, Any]:
    return {
      "journal_entry_id": str(entry_id),
      "voucher_label": "A9",
      "entry_date": "2024-06-15",
      "description": "Inbetalning",
      "amount": 1500,
      "bank_account_number": "1930",
      "reason": "exact_amount_same_date",
      "amount_verified": True,
      "unverified_reason": None,
    }

  async def test_records_an_honoured_duplicate_override_in_behandlingshistorik_naming_the_door(self, w: World) -> None:
    manual = await posted_entry(w.session, w.company, w.user)
    w.mi.duplicate = self.candidate(manual)
    outcome = await w.book(force=True, expectedJournalEntryId=str(manual), overrideVia="v1_force")
    assert outcome["ok"] is True, outcome
    found = await w.session.execute(text("SELECT event_type, payload FROM processing_history WHERE company_id = :c"), {"c": w.company})
    [(event_type, payload)] = found.all()
    assert event_type == "BankTransactionDuplicateDismissed"
    assert (payload["dismissed_journal_entry_id"], payload["via"]) == (str(manual), "v1_force")

  async def test_refuses_an_override_it_cannot_re_verify_a_failed_detection_with_force_books_nothing(self, w: World) -> None:
    w.mi.duplicate = RuntimeError("scan failed")
    outcome = await w.book(force=True, expectedJournalEntryId=str(w.registration))
    assert (outcome["ok"], outcome["code"]) == (False, "MATCH_INVOICE_FORCE_CANDIDATE_MISMATCH")
    assert w.mi.created == []

  async def test_writes_the_match_log_and_the_invoice_pdf_on_the_payment_verifikat(self, w: World, recorder: Recorder) -> None:
    await insert_document(w.session, w.company, w.user.id, journal_entry_id=w.registration, file_name="b.pdf")
    assert (await w.book())["ok"] is True
    copies = await w.session.execute(
      text("SELECT file_name, upload_source, link_basis, link_evidence FROM document_attachments WHERE journal_entry_id = :je"), {"je": w.payment_entry}
    )
    assert [tuple(row) for row in copies] == [("b.pdf", "system", "system_derived", {"rule_id": "invoice_document_on_payment"})]
    [(user_id, tx_id, action, opts)] = recorder.match_log
    assert (user_id, tx_id, action) == (str(w.user.id), str(w.tx), "matched")
    assert (opts["invoiceId"], opts["matchMethod"]) == (str(w.invoice), "manual_confirm")

  async def test_refuses_when_the_excess_shown_is_no_longer_the_excess_there_is(self, w: World) -> None:
    await w.set_row(amount=2000)
    outcome = await w.book(overpaymentAccount="2420", overpaymentAmount=400)
    assert (outcome["ok"], outcome["code"]) == (False, "MATCH_OVERPAYMENT_CHANGED")
    assert outcome["details"] == {"shown_excess": 400, "current_excess": 500}
    assert w.mi.created == []

  async def test_refuses_an_excess_the_approver_saw_that_is_gone_a_payment_landed_since(self, w: World) -> None:
    outcome = await w.book(overpaymentAccount="2420", overpaymentAmount=500)
    assert (outcome["ok"], outcome["code"]) == (False, "MATCH_OVERPAYMENT_CHANGED")
    assert outcome["details"] == {"shown_excess": 500, "current_excess": 0}


class TestAMatchNobodyConfirmed:
  """crm#2226."""

  UNATTENDED = {
    "match": {"method": "auto_exact_reference", "confidence": 0.99},
    "linkBasis": {"basis": "rule_ocr_reference", "evidence": {"rule_id": "customer_payment_exact_reference", "score": 0.99}},
  }

  async def test_books_with_the_rule_as_the_link_basis_and_logs_it_as_auto_matched(self, w: World, recorder: Recorder) -> None:
    outcome = await w.book(unattended=self.UNATTENDED)
    assert outcome["ok"] is True, outcome
    assert (outcome["journalEntryId"], outcome["invoiceStatus"]) == (w.payment_entry, "paid")
    row = await w.row()
    assert (row["invoice_id"], row["link_basis"], row["link_evidence"]) == (
      w.invoice,
      "rule_ocr_reference",
      {"rule_id": "customer_payment_exact_reference", "score": 0.99},
    )
    [(_, _, action, opts)] = recorder.match_log
    assert (action, opts["invoiceId"], opts["matchMethod"], opts["matchConfidence"]) == ("auto_matched", str(w.invoice), "auto_exact_reference", 0.99)
    assert w.filed_calls == [(str(w.company), "2024-06-15", "bank_row")]

  async def test_a_persons_match_keeps_user_confirmed_and_manual_confirm_and_asks_nothing_about_filed_periods(self, w: World, recorder: Recorder) -> None:
    assert (await w.book())["ok"] is True
    assert (await w.row())["link_basis"] == "user_confirmed"
    [(_, _, action, opts)] = recorder.match_log
    assert (action, opts["matchMethod"]) == ("matched", "manual_confirm")
    assert w.filed_calls == []

  async def test_refuses_before_anything_is_written_when_the_verifikat_would_move_a_filed_momsdeklaration(self, w: World) -> None:
    w.filed = {
      "code": "VAT_PERIOD_ALREADY_FILED",
      "message_sv": "",
      "message_en": "",
      "details": {"entry_date": "2024-06-15", "filed_periods": [{"tax_period": "2024-06"}]},
    }
    before = (await w.row(), await w.invoice_row())
    outcome = await w.book(unattended=self.UNATTENDED)
    assert (outcome["ok"], outcome["code"]) == (False, "MATCH_INVOICE_UNATTENDED_FILED_VAT_PERIOD")
    assert w.mi.created == []
    assert (await w.row(), await w.invoice_row()) == before

  async def test_refuses_when_the_filed_period_check_cannot_be_made(self, w: World) -> None:
    w.filed = RuntimeError("read failed")
    outcome = await w.book(unattended=self.UNATTENDED)
    assert (outcome["ok"], outcome["code"]) == (False, "MATCH_INVOICE_UNATTENDED_FILED_VAT_PERIOD")
    assert outcome["details"]["check_failed"] is True
    assert w.mi.created == []

  async def test_keeps_every_refusal_a_persons_match_has_an_excess_of_a_krona_or_more_is_not_booked(self, w: World) -> None:
    await w.set_row(amount=1600)
    assert (await w.book(unattended=self.UNATTENDED))["ok"] is False
    assert w.mi.created == []


class TestThePostingPort:
  """While POSTING_EVENTS is on, every shape hands the port the debt settled and why the bank line was linked."""

  OWN_ROWS = [
    {"account_number": "1930", "debit_amount": 1500, "credit_amount": 0},
    {"account_number": "1510", "debit_amount": 0, "credit_amount": 1500},
  ]

  @pytest.fixture
  def links(self, monkeypatch: pytest.MonkeyPatch, w: World) -> list[dict[str, Any]]:
    """The event link of each engine call, with POSTING_EVENTS=shadow."""
    seen: list[dict[str, Any]] = []
    create = engine.create_journal_entry

    async def recorded(*args: Any, **kwargs: Any) -> Any:
      seen.append((kwargs.get("options") or next(iter(args[6:]), None) or {})["businessEvent"])
      return await create(*args, **kwargs)

    monkeypatch.setattr(engine, "create_journal_entry", recorded)
    monkeypatch.setattr(invoice_entries, "create_invoice_cash_entry", CREATE_INVOICE_CASH_ENTRY)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    return seen

  async def event(self, w: World, links: list[dict[str, Any]]) -> dict[str, Any]:
    [link] = links
    assert (link["role"], link["onFailure"]) == ("produced", "log")
    [event] = await events_of(w.session, [link["id"]])
    assert (event["kind"], event["subject_id"], event["occurred_on"], event["amount"]) == ("sale.payment_received", str(w.invoice), "2024-06-15", 1500)
    return event

  async def test_the_generated_clearing(self, w: World, links: list[dict[str, Any]]) -> None:
    assert (await w.book(unattended=TestAMatchNobodyConfirmed.UNATTENDED))["ok"] is True
    event = await self.event(w, links)
    assert event["evidence"] == {
      "direction": "in",
      "link_basis": "rule_ocr_reference",
      "link_evidence": {"rule_id": "customer_payment_exact_reference", "score": 0.99},
    }
    assert (event["amount_sek"], event["tax_amounts"]) == (1500, [])
    assert event["mapping_version"].startswith("se.customer-payment-lines@")

  async def test_a_persons_own_rows_name_no_rule_and_no_payment_account(self, w: World, links: list[dict[str, Any]]) -> None:
    assert (await w.book(customLines=self.OWN_ROWS))["ok"] is True
    event = await self.event(w, links)
    assert event["evidence"] == {"direction": "in", "link_basis": "user_confirmed"}
    assert (event["amount_sek"], event["mapping_version"]) == (None, None)

  async def test_the_kontantmetoden_verifikat(self, w: World, links: list[dict[str, Any]]) -> None:
    await upsert_settings(w.session, w.company, w.user.id, accounting_method="cash")
    async with replica(w.session):
      await w.session.execute(text("UPDATE invoices SET journal_entry_id = NULL, vat_amount_sek = 300 WHERE id = :i"), {"i": w.invoice})
    await insert_items(w.session, w.invoice, [{"quantity": 1, "unit_price": 1200, "line_total": 1200, "vat_rate": 25, "vat_amount": 300}])
    outcome = await w.book()
    assert outcome["ok"] is True, outcome
    event = await self.event(w, links)
    assert event["evidence"] == {"direction": "in", "link_basis": "user_confirmed"}
    assert (event["amount_sek"], [tax["amount_sek"] for tax in event["tax_amounts"]]) == (1500, [300])
    assert len(await payments(w.session, w.invoice)) == 1
