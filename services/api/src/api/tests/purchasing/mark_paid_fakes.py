"""Seams and rows for the mark-paid route tests (POST /supplier-invoices/{id}/mark-paid and its preview).

The TS tests mocked createSupplierInvoicePaymentEntry, createSupplierInvoiceCashEntry, createJournalEntry,
anchorSupplierInvoiceDocument, clearSettledInvoiceSuggestions and recordSupplierInvoiceDuplicateGuardBypass; `Pay`
replaces the same functions and records their calls. A mocked generator that answered `{ id: 'je-1' }` answers a real
posted verifikat here (posted_entry), so the payment row's and the invoice's foreign keys hold.

The duplicate detector (invoicing's findDuplicatePaymentCandidatesForSupplierInvoice) is a stub until invoicing
lands. `Pay.candidates` is what it answers while it is: the TS route tests queued an empty or one-row page for it;
the cases that pin the detector's own sweep (needle, per-currency band) run against the real one as needs_stub.
"""

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import engine, supplier_invoice_underlag
from api.bookkeeping import supplier_invoice_entries as entries
from api.events.bus import event_bus
from api.invoices import service as invoices
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass
class Pay:
  session: AsyncSession
  company: UUID
  user: User
  # The generators' answer: "real" (a posted verifikat), None, or an exception to raise.
  entry_answer: Any = "real"
  candidates: list[dict[str, Any]] = field(default_factory=list)
  payment_calls: list[tuple[Any, ...]] = field(default_factory=list)
  cash_calls: list[tuple[Any, ...]] = field(default_factory=list)
  journal_calls: list[tuple[Any, ...]] = field(default_factory=list)
  detector_calls: list[dict[str, Any]] = field(default_factory=list)
  bypass_calls: list[dict[str, Any]] = field(default_factory=list)
  cleared: list[tuple[Any, ...]] = field(default_factory=list)
  anchor_calls: list[tuple[Any, ...]] = field(default_factory=list)
  entry_ids: list[str] = field(default_factory=list)
  events: list[Any] = field(default_factory=list)

  async def answer(self) -> Any:
    if isinstance(self.entry_answer, BaseException):
      raise self.entry_answer
    if self.entry_answer is None:
      return None
    entry_id = str(await posted_entry(self.session, self.company, self.user))
    self.entry_ids.append(entry_id)
    return {"id": entry_id}

  def paid_events(self) -> list[Any]:
    return [e for e in self.events if e.type == "supplier_invoice.paid"]


def install_pay(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User, *, fake_detector: bool = True) -> Pay:
  p = Pay(session, company, user)

  async def payment_entry(*args: Any, **kwargs: Any) -> Any:
    p.payment_calls.append(args)
    return await p.answer()

  async def cash_entry(*args: Any, **kwargs: Any) -> Any:
    p.cash_calls.append(args)
    return await p.answer()

  async def create_journal_entry(*args: Any, **kwargs: Any) -> Any:
    p.journal_calls.append(args)
    return await p.answer()

  async def detector(session: Any, params: dict[str, Any]) -> list[dict[str, Any]]:
    p.detector_calls.append(params)
    return list(p.candidates)

  async def bypass(session: Any, input_: dict[str, Any]) -> None:
    p.bypass_calls.append(input_)

  async def clear(session: Any, company_id: Any, kind: str, invoice_id: Any, options: Any = None) -> None:
    p.cleared.append((str(company_id), kind, str(invoice_id), options))

  async def anchor(*args: Any) -> None:
    p.anchor_calls.append(args)

  async def emit(evt: Any, *args: Any, **kwargs: Any) -> None:
    p.events.append(evt)

  monkeypatch.setattr(entries, "create_supplier_invoice_payment_entry", payment_entry)
  monkeypatch.setattr(entries, "create_supplier_invoice_cash_entry", cash_entry)
  monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
  monkeypatch.setattr(invoices, "record_supplier_invoice_duplicate_guard_bypass", bypass)
  monkeypatch.setattr(invoices, "clear_settled_invoice_suggestions", clear)
  monkeypatch.setattr(supplier_invoice_underlag, "anchor_supplier_invoice_document", anchor)
  monkeypatch.setattr(event_bus, "emit", emit)
  if fake_detector:
    monkeypatch.setattr(invoices, "find_duplicate_payment_candidates_for_supplier_invoice", detector)
  return p


@pytest.fixture
def pay(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User) -> Pay:
  return install_pay(monkeypatch, session, company, user)


@pytest.fixture
def pay_real_detector(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User) -> Pay:
  """The seams without the detector fake: the needs_stub cases run invoicing's real detector once it lands."""
  return install_pay(monkeypatch, session, company, user, fake_detector=False)


async def registration_voucher(session: AsyncSession, company: UUID, user: User, ap_credit_sek: Any) -> str:
  """A posted registration verifikat carrying `ap_credit_sek` on 2440 (the ledger the SEK resolver reads)."""
  return str(await posted_entry(session, company, user, [("6200", ap_credit_sek, 0), ("2440", 0, ap_credit_sek)]))
