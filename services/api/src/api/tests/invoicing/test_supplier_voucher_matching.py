"""src/lib/invoices/__tests__/supplier-voucher-matching.test.ts and supplier-voucher-matching-kontantmetod.test.ts
(invoicing.api.13, at f55bc8614 by invoicing.delta.12): validateVoucherForSupplierInvoiceLink,
linkSupplierInvoiceToVoucher and findMatchingVouchersForSupplierInvoice on both settlement sides.

The TS queued Supabase answers; here the invoices, vouchers and payment rows are inserted. Purchasing's
supplier_invoice_settlement_side and the engine door of its link_supplier_invoice_to_voucher RPC are faked as the TS mocked
them: the side is answered as the TS tests stubbed resolveSupplierSettlementSide, and the RPC as the TS tests queued its
jsonb answer. The signed bank payment and the registration-first step are banking's and purchasing's, faked where a case
is about them. A queued `{ error }` on a read is a statement that raises."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import engine
from api.bookkeeping.fiscal_year_service import OperationContext
from api.events.bus import event_bus
from api.invoices import supplier_voucher_matching as svm
from api.invoices.supplier_voucher_matching import (
  find_matching_vouchers_for_supplier_invoice,
  link_supplier_invoice_to_voucher,
  validate_voucher_for_supplier_invoice_link,
)
from api.models.user import User
from api.supplier_invoices import registration_first
from api.supplier_invoices import service as supplier_invoices_service
from api.tests.banking.match_fakes import insert_supplier_invoice
from api.tests.integrity.test_pg_sql_posting_business_events import posted_voucher, seed
from api.tests.integrity.test_pg_sql_posting_business_events import supplier_invoice as posting_supplier_invoice
from api.tests.ledger.conftest import insert_entry, insert_period
from api.tests.tenancy.conftest import make_company
from api.transactions.payments import signed_payment
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

AP_DEBIT = {"settlement_side": "ap_debit", "account_prefix": "244", "entry_side": "debit"}
BANK_CREDIT = {"settlement_side": "bank_credit", "account_prefix": "19", "entry_side": "credit"}


class Side:
  """supplier_invoice_settlement_side as the TS mocked it: the answer the TS tests stubbed, and the calls made."""

  def __init__(self, answer: dict[str, str]) -> None:
    self.answer = answer
    self.calls: list[tuple[Any, Any]] = []

  async def __call__(self, _session: AsyncSession, supplier_invoice_id: Any, company_id: Any) -> dict[str, str]:
    self.calls.append((str(company_id), str(supplier_invoice_id)))
    return self.answer


@pytest.fixture
def side(monkeypatch: pytest.MonkeyPatch) -> Side:
  fake = Side(AP_DEBIT)
  monkeypatch.setattr(supplier_invoices_service, "supplier_invoice_settlement_side", fake)
  return fake


async def invoice_row(session: AsyncSession, invoice_id: UUID) -> dict[str, Any]:
  """The supplier invoice as the callers read it (the route's and the MCP tools' projection, supplier embedded)."""
  row = (
    (
      await session.execute(
        text("""
          SELECT si.id::text AS id, si.supplier_invoice_number, si.arrival_number, si.status, si.currency, si.total, si.paid_amount,
                 si.remaining_amount, si.due_date::text AS due_date, si.exchange_rate, jsonb_build_object('name', s.name) AS supplier
          FROM supplier_invoices si JOIN suppliers s ON s.id = si.supplier_id WHERE si.id = :id
        """),
        {"id": invoice_id},
      )
    )
    .mappings()
    .one()
  )
  return dict(row)


async def supplier_invoice(session: AsyncSession, company: UUID, user: User, **columns: Any) -> dict[str, Any]:
  return await invoice_row(session, await insert_supplier_invoice(session, company, user.id, **columns))


async def payment_row(session: AsyncSession, company: UUID, user: User, invoice_id: Any, entry: Any, amount: float, currency: str = "SEK") -> None:
  await session.execute(
    text("""
      INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency, journal_entry_id)
      VALUES (:u, :c, :si, '2026-04-28', :a, :cur, :je)
    """),
    {"u": user.id, "c": company, "si": invoice_id, "a": Decimal(str(amount)), "cur": currency, "je": entry},
  )


def cash_payment_lines(total: float) -> list[tuple[str, Any, Any]]:
  """Kontantmetoden: the cost and the ingående moms against the bank account."""
  return [("4010", Decimal(str(total)) * Decimal("0.8"), 0), ("2641", Decimal(str(total)) * Decimal("0.2"), 0), ("1930", 0, Decimal(str(total)))]


def failing(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, fragment: str) -> None:
  """A statement containing `fragment` raises, as a queued `{ error }` answered that read."""
  real = session.execute

  async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
    if fragment in str(statement):
      raise DBAPIError(str(statement), {}, Exception("column does not exist"))
    return await real(statement, *args, **kwargs)

  monkeypatch.setattr(session, "execute", execute)


# ── supplier-voucher-matching.test.ts: a bank payment signed for the invoice still executes ─────────────────────────


@pytest.fixture
def signed_order(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
  """findSignedBankPayment answering a signed order, and the invoices asked about."""
  asked: list[tuple[str, str]] = []

  async def find(_session: AsyncSession, company_id: Any, supplier_invoice_id: Any) -> signed_payment.SignedBankPayment:
    asked.append((str(company_id), str(supplier_invoice_id)))
    return {"id": "order-1", "status": "accepted", "requested_execution_date": "2026-11-03"}

  monkeypatch.setattr(signed_payment, "find_signed_bank_payment", find)
  return asked


class TestABankPaymentSignedForTheInvoiceStillExecutes:
  DETAILS = {"payment_order_id": "order-1", "payment_order_status": "accepted", "requested_execution_date": "2026-11-03"}

  async def test_the_link_refuses_before_the_rpc(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, signed_order: list[tuple[str, str]]
  ) -> None:
    # The "Befintlig verifikation" tab pays the supplier twice otherwise.
    fake = Rpc(ok_answer("sip-1", "paid", 1000, 0, 1000))
    rpc(monkeypatch, fake)
    invoice = str(uuid4())
    outcome = await link_supplier_invoice_to_voucher(session, user.id, company, supplier_invoice_id=invoice, journal_entry_id="je-1")
    assert (outcome.ok, outcome.code, outcome.details) == (False, "SI_BANK_PAYMENT_UNDER_WAY", self.DETAILS)
    assert signed_order == [(str(company), invoice)]
    assert fake.calls == []

  @pytest.mark.usefixtures("signed_order")
  async def test_the_validator_refuses_it_at_staging_the_way_the_commit_will(self, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await supplier_invoice(session, company, user, total=1000, remaining_amount=1000)
    result = await validate_voucher_for_supplier_invoice_link(session, company, invoice, str(uuid4()))
    assert (result.ok, result.code, result.details) == (False, "SI_BANK_PAYMENT_UNDER_WAY", self.DETAILS)


# ── supplier-voucher-matching.test.ts: validateVoucherForSupplierInvoiceLink (the 244x side) ────────────────────────


@pytest.mark.usefixtures("side")
class TestValidateVoucherForSupplierInvoiceLink:
  async def world(self, session: AsyncSession, company: UUID, user: User, **invoice: Any) -> tuple[UUID, dict[str, Any]]:
    period = await insert_period(session, company, user.id)
    return period, await supplier_invoice(session, company, user, **{"total": 1000, "remaining_amount": 1000, **invoice})

  async def test_rejects_when_the_invoice_has_nothing_remaining(self, session: AsyncSession, company: UUID, user: User) -> None:
    _period, invoice = await self.world(session, company, user, status="paid", remaining_amount=0, paid_amount=1000)
    result = await validate_voucher_for_supplier_invoice_link(session, company, invoice, str(uuid4()))
    assert (result.ok, result.code) == (False, "LINK_SI_VOUCHER_INVOICE_FULLY_PAID")

  async def test_rejects_when_the_stored_remainder_is_0_though_total_minus_paid_amount_is_not(self, session: AsyncSession, company: UUID, user: User) -> None:
    # A stored 0 is paid, as the RPC reads it: rounding drift across payments is not a tiny amount still owed.
    _period, invoice = await self.world(session, company, user, remaining_amount=0, paid_amount=999.99)
    result = await validate_voucher_for_supplier_invoice_link(session, company, invoice, str(uuid4()))
    assert (result.ok, result.code, result.details) == (False, "LINK_SI_VOUCHER_INVOICE_FULLY_PAID", None)

  async def test_rejects_when_the_voucher_is_missing(self, session: AsyncSession, company: UUID, user: User) -> None:
    _period, invoice = await self.world(session, company, user)
    result = await validate_voucher_for_supplier_invoice_link(session, company, invoice, str(uuid4()))
    assert (result.ok, result.code) == (False, "LINK_SI_VOUCHER_VOUCHER_NOT_FOUND")

  async def test_rejects_when_the_voucher_is_not_posted(self, session: AsyncSession, company: UUID, user: User) -> None:
    period, invoice = await self.world(session, company, user)
    entry, _ = await insert_entry(session, company, user.id, period, [("2440", 1000, 0), ("1930", 0, 1000)], status="draft")
    result = await validate_voucher_for_supplier_invoice_link(session, company, invoice, str(entry))
    assert (result.ok, result.code, result.details) == (False, "LINK_SI_VOUCHER_NOT_POSTED", {"status": "draft"})

  async def test_rejects_when_the_voucher_has_no_ap_debit_on_2440(self, session: AsyncSession, company: UUID, user: User) -> None:
    period, invoice = await self.world(session, company, user)
    entry, _ = await insert_entry(session, company, user.id, period, [("1930", 0, 1000), ("4010", 1000, 0)])
    result = await validate_voucher_for_supplier_invoice_link(session, company, invoice, str(entry))
    assert (result.ok, result.code) == (False, "LINK_SI_VOUCHER_NO_AP_DEBIT")

  async def test_rejects_when_the_ap_debit_exceeds_invoice_remaining(self, session: AsyncSession, company: UUID, user: User) -> None:
    period, invoice = await self.world(session, company, user)
    # 5 000 debit on 2440: overshoots a 1 000 invoice
    entry, _ = await insert_entry(session, company, user.id, period, [("2440", 5000, 0), ("1930", 0, 5000)])
    result = await validate_voucher_for_supplier_invoice_link(session, company, invoice, str(entry))
    assert (result.ok, result.code) == (False, "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING")
    assert result.details is not None and (result.details["ap_debit"], result.details["remaining"]) == (5000, 1000)

  async def test_accepts_an_exact_amount_match_and_reports_payment_amount_and_is_fully_paid(self, session: AsyncSession, company: UUID, user: User) -> None:
    period, invoice = await self.world(session, company, user)
    entry, _ = await insert_entry(session, company, user.id, period, [("2440", 1000, 0), ("1930", 0, 1000)])
    result = await validate_voucher_for_supplier_invoice_link(session, company, invoice, str(entry))
    assert result.ok
    assert (result.ap_debit_amount, result.payment_amount, result.is_fully_paid, result.remaining_after) == (1000, 1000, True, 0)
    assert result.voucher is not None and result.voucher["id"] == str(entry)

  async def test_accepts_a_partial_payment_voucher_and_reports_partially_paid_math(self, session: AsyncSession, company: UUID, user: User) -> None:
    period, invoice = await self.world(session, company, user)
    entry, _ = await insert_entry(session, company, user.id, period, [("2440", 400, 0), ("1930", 0, 400)])
    result = await validate_voucher_for_supplier_invoice_link(session, company, invoice, str(entry))
    assert result.ok
    assert (result.payment_amount, result.is_fully_paid, result.remaining_after) == (400, False, 600)

  async def test_rejects_currency_mismatch(self, session: AsyncSession, company: UUID, user: User) -> None:
    period, invoice = await self.world(session, company, user, total=200, remaining_amount=200, currency="EUR")
    entry, _ = await insert_entry(session, company, user.id, period, [("2440", 200, 0), ("1930", 0, 200)])
    result = await validate_voucher_for_supplier_invoice_link(session, company, invoice, str(entry))
    assert (result.ok, result.code) == (False, "LINK_SI_VOUCHER_CURRENCY_MISMATCH")


# ── supplier-voucher-matching.test.ts: linkSupplierInvoiceToVoucher (the RPC answer translated) ─────────────────────


class Rpc:
  """The engine door of link_supplier_invoice_to_voucher answering as the TS mocked the RPC: the queued jsonb answer, or
  `raises` as a database error. `calls` keeps what the link asked for."""

  def __init__(self, answer: dict[str, Any] | None = None, raises: str | None = None) -> None:
    self.answer, self.raises = answer, raises
    self.calls: list[tuple[Any, Any, dict[str, Any]]] = []

  async def __call__(self, session: AsyncSession, company_id: Any, user_id: Any, input_: dict[str, Any]) -> dict[str, Any] | None:
    self.calls.append((company_id, user_id, dict(input_)))
    if self.raises is not None:
      await session.execute(text(f"DO $$ BEGIN RAISE EXCEPTION '{self.raises}'; END $$"))
    return self.answer


class Tail:
  """The link's tail as the TS mocked it: the event bus spied, the suggestion clearing and document anchoring
  recorded."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.emitted: list[Any] = []
    self.cleared: list[tuple[Any, ...]] = []
    self.anchored: list[tuple[Any, ...]] = []

    async def emit(evt: Any, **_kwargs: Any) -> None:
      self.emitted.append(evt)

    async def clear(_session: AsyncSession, *args: Any) -> None:
      self.cleared.append(args)

    async def anchor(_session: AsyncSession, *args: Any) -> None:
      self.anchored.append(args)

    monkeypatch.setattr(event_bus, "emit", emit)
    monkeypatch.setattr(svm, "clear_settled_invoice_suggestions", clear)
    monkeypatch.setattr(svm, "anchor_supplier_invoice_document", anchor)


def rpc(monkeypatch: pytest.MonkeyPatch, fake: Rpc) -> Tail:
  monkeypatch.setattr(engine, "commit_supplier_invoice_voucher_link", fake)
  return Tail(monkeypatch)


def ok_answer(payment_id: str, status: str, paid: float, remaining: float, amount: float) -> dict[str, Any]:
  return {
    "ok": True,
    "payment_id": payment_id,
    "invoice_status": status,
    "paid_amount": paid,
    "remaining_amount": remaining,
    "payment_amount": amount,
    "journal_entry_id": "je-1",
    "currency": "SEK",
  }


class TestLinkSupplierInvoiceToVoucher:
  async def test_rejects_with_invoice_not_found_when_the_rpc_reports_the_invoice_is_missing(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    tail = rpc(monkeypatch, Rpc({"ok": False, "code": "LINK_SI_VOUCHER_INVOICE_NOT_FOUND"}))
    outcome = await link_supplier_invoice_to_voucher(session, user.id, company, supplier_invoice_id=str(uuid4()), journal_entry_id="je-1")
    assert (outcome.ok, outcome.code) == (False, "LINK_SI_VOUCHER_INVOICE_NOT_FOUND")
    assert tail.anchored == []

  async def test_hands_a_doors_named_basis_to_the_rpc_and_sends_none_for_a_person(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    fake = Rpc({"ok": False, "code": "LINK_SI_VOUCHER_INVOICE_NOT_FOUND"})
    rpc(monkeypatch, fake)
    invoice = str(uuid4())
    await link_supplier_invoice_to_voucher(session, user.id, company, supplier_invoice_id=invoice, journal_entry_id="je-1", link_basis="rule_counterparty")
    await link_supplier_invoice_to_voucher(session, user.id, company, supplier_invoice_id=invoice, journal_entry_id="je-1")
    [(_, _, named), (_, _, person)] = fake.calls
    assert named["link_basis"] == "rule_counterparty"
    assert "link_basis" not in person

  async def test_rejects_with_invoice_fully_paid_when_the_rpc_reports_the_invoice_is_already_paid(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    rpc(monkeypatch, Rpc({"ok": False, "code": "LINK_SI_VOUCHER_INVOICE_FULLY_PAID", "details": {"status": "paid"}}))
    outcome = await link_supplier_invoice_to_voucher(session, user.id, company, supplier_invoice_id=str(uuid4()), journal_entry_id="je-1")
    assert (outcome.ok, outcome.code, outcome.details) == (False, "LINK_SI_VOUCHER_INVOICE_FULLY_PAID", {"status": "paid"})

  async def test_returns_db_error_when_the_rpc_raises_an_error(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    rpc(monkeypatch, Rpc(raises="connection lost"))
    outcome = await link_supplier_invoice_to_voucher(session, user.id, company, supplier_invoice_id=str(uuid4()), journal_entry_id="je-1")
    assert (outcome.ok, outcome.code) == (False, "LINK_SI_VOUCHER_DB_ERROR")
    assert outcome.details == {"reason": "connection lost"}

  async def test_returns_success_and_emits_supplier_invoice_paid_on_the_happy_path(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    invoice = await insert_supplier_invoice(session, company, user.id, status="paid", total=1000, paid_amount=1000, remaining_amount=0)
    tail = rpc(monkeypatch, Rpc(ok_answer("sip-1", "paid", 1000, 0, 1000)))

    outcome = await link_supplier_invoice_to_voucher(session, user.id, company, supplier_invoice_id=str(invoice), journal_entry_id="je-1")

    assert outcome.ok and outcome.result is not None
    assert {k: outcome.result[k] for k in ("invoiceStatus", "paidAmount", "remainingAmount", "paymentAmount", "journalEntryId", "paymentId")} == {
      "invoiceStatus": "paid",
      "paidAmount": 1000,
      "remainingAmount": 0,
      "paymentAmount": 1000,
      "journalEntryId": "je-1",
      "paymentId": "sip-1",
    }
    [paid] = tail.emitted
    assert paid.type == "supplier_invoice.paid"
    assert (paid.payload.payment_amount, paid.payload.user_id) == (1000, str(user.id))
    # Issue #1259: the invoice is settled, so no transaction may keep pointing at it as a match suggestion.
    assert tail.cleared == [(company, "supplier_invoice", str(invoice))]
    # The invoice's retained document is anchored to its verifikat right away.
    assert tail.anchored == [(company, str(invoice))]

  async def test_announces_the_kursdifferens_verifikat_the_link_posts_with_journal_entry_committed(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The link posts nothing of its own, except the kursdifferens verifikat (3960/7960) a foreign invoice settled on 244x at
    # another rate needs: the engine door announces it. The real RPC, where the TS queued its answer.
    c = await seed(session)
    invoice = await posting_supplier_invoice(session, c, "EUR", Decimal("11.5"), 1000)
    voucher = await posted_voucher(session, c, "2440", "1930", 11200)
    tail = Tail(monkeypatch)

    outcome = await link_supplier_invoice_to_voucher(session, c.user_id, c.company_id, supplier_invoice_id=str(invoice), journal_entry_id=str(voucher))

    assert outcome.ok
    [committed] = [e for e in tail.emitted if e.type == "journal_entry.committed"]
    posted = "SELECT id::text FROM journal_entries WHERE company_id = :c AND id <> :v AND status = 'posted' ORDER BY created_at DESC LIMIT 1"
    fx = await session.scalar(text(posted), {"c": c.company_id, "v": voucher})
    assert committed.payload.entry["id"] == fx
    assert (committed.payload.user_id, committed.payload.company_id) == (str(c.user_id), str(c.company_id))

  async def test_still_returns_success_even_if_the_post_link_invoice_re_fetch_is_empty(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    tail = rpc(monkeypatch, Rpc(ok_answer("sip-2", "partially_paid", 400, 600, 400)))
    outcome = await link_supplier_invoice_to_voucher(session, user.id, company, supplier_invoice_id=str(uuid4()), journal_entry_id="je-1")
    assert outcome.ok and outcome.result is not None
    assert (outcome.result["invoiceStatus"], outcome.result["remainingAmount"]) == ("partially_paid", 600)
    # Event NOT emitted when the re-fetch found nothing; a partially paid invoice keeps its suggestions.
    assert tail.emitted == []
    assert tail.cleared == []

  async def test_does_not_emit_supplier_invoice_paid_when_the_link_only_pays_part_of_the_invoice(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    invoice = await insert_supplier_invoice(session, company, user.id, status="partially_paid", total=1000, paid_amount=400, remaining_amount=600)
    tail = rpc(monkeypatch, Rpc(ok_answer("sip-3", "partially_paid", 400, 600, 400)))
    outcome = await link_supplier_invoice_to_voucher(session, user.id, company, supplier_invoice_id=str(invoice), journal_entry_id="je-1")
    assert outcome.ok
    assert tail.emitted == []


# ── supplier-voucher-matching.test.ts: findMatchingVouchersForSupplierInvoice (the 244x side) ──────────────────────


@pytest.mark.usefixtures("side")
class TestFindMatchingVouchersForSupplierInvoice:
  async def world(self, session: AsyncSession, company: UUID, user: User, **invoice: Any) -> tuple[UUID, dict[str, Any]]:
    period = await insert_period(session, company, user.id)
    columns = {"total": 1000, "remaining_amount": 1000, "due_date": date(2026, 3, 12), "supplier_invoice_number": "F-9001", **invoice}
    return period, await supplier_invoice(session, company, user, **columns)

  async def ap_entry(self, session: AsyncSession, company: UUID, user: User, period: UUID, debit: float, description: str, **kwargs: Any) -> UUID:
    lines = kwargs.pop("lines", None) or [("2440", debit, 0), ("1930", 0, debit)]
    entry, _ = await insert_entry(
      session,
      company,
      user.id,
      period,
      lines,
      entry_date=kwargs.pop("entry_date", date(2026, 3, 10)),
      description=description,
      source_type=kwargs.pop("source_type", "manual"),
      voucher_number=kwargs.pop("voucher_number", 42),
      **kwargs,
    )
    return entry

  async def test_returns_a_scored_candidate_built_from_the_reattached_parent_entry(self, session: AsyncSession, company: UUID, user: User) -> None:
    period, invoice = await self.world(session, company, user)
    entry = await self.ap_entry(session, company, user, period, 1000, "Betalning faktura F-9001")

    [candidate] = await find_matching_vouchers_for_supplier_invoice(session, company, invoice)

    assert candidate["journal_entry_id"] == str(entry)
    assert (candidate["voucher_series"], candidate["voucher_number"], candidate["entry_date"]) == ("A", 42, "2026-03-10")
    assert (candidate["ap_debit_amount"], candidate["ap_line_currency"], candidate["period_locked"]) == (1000, "SEK", False)

  async def test_sums_several_244x_debits_on_the_same_samlingsverifikat_into_one_candidate(self, session: AsyncSession, company: UUID, user: User) -> None:
    period, invoice = await self.world(session, company, user)
    await self.ap_entry(session, company, user, period, 0, "Betalning leverantor", lines=[("2440", 600, 0), ("2441", 400, 0), ("1930", 0, 1000)])
    await session.execute(text("UPDATE fiscal_periods SET locked_at = '2026-04-01T00:00:00Z' WHERE id = :p"), {"p": period})

    [candidate] = await find_matching_vouchers_for_supplier_invoice(session, company, invoice)

    assert (candidate["ap_debit_amount"], candidate["period_locked"]) == (1000, True)

  async def test_drops_storno_and_opening_balance_vouchers(self, session: AsyncSession, company: UUID, user: User) -> None:
    period, invoice = await self.world(session, company, user)
    await self.ap_entry(session, company, user, period, 1000, "Betalning leverantor", source_type="storno")
    await self.ap_entry(session, company, user, period, 1000, "Betalning leverantor", source_type="opening_balance", voucher_number=43)
    assert await find_matching_vouchers_for_supplier_invoice(session, company, invoice) == []

  async def test_reads_the_fiscal_periods_columns_that_actually_exist(self, session: AsyncSession, company: UUID, user: User) -> None:
    # The TS pinned the select string (fiscal_periods has no `status` column); against the real table a phantom
    # column is an error, which would flag every candidate as locked.
    period, invoice = await self.world(session, company, user)
    await self.ap_entry(session, company, user, period, 1000, "Betalning leverantor")
    [candidate] = await find_matching_vouchers_for_supplier_invoice(session, company, invoice)
    assert candidate["period_locked"] is False

  async def test_flags_a_candidate_whose_period_is_closed(self, session: AsyncSession, company: UUID, user: User) -> None:
    period, invoice = await self.world(session, company, user)
    await self.ap_entry(session, company, user, period, 1000, "Betalning leverantor")
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true WHERE id = :p"), {"p": period})
    [candidate] = await find_matching_vouchers_for_supplier_invoice(session, company, invoice)
    assert candidate["period_locked"] is True

  async def test_does_not_claim_the_period_is_open_when_the_lock_lookup_fails(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period, invoice = await self.world(session, company, user)
    await self.ap_entry(session, company, user, period, 1000, "Betalning leverantor")
    failing(session, monkeypatch, "FROM fiscal_periods")
    # The candidate still surfaces (linking mutates no journal entry), but the advisory flag stays conservative.
    [candidate] = await find_matching_vouchers_for_supplier_invoice(session, company, invoice)
    assert candidate["period_locked"] is True

  async def test_returns_nothing_when_no_entry_matches_the_window(self, session: AsyncSession, company: UUID, user: User) -> None:
    period, invoice = await self.world(session, company, user)
    await self.ap_entry(session, company, user, period, 1000, "Betalning leverantor", entry_date=date(2026, 9, 1))
    assert await find_matching_vouchers_for_supplier_invoice(session, company, invoice) == []

  # Reference matching: whole numbers, and the amount has to agree (desk crm#64).

  async def test_does_not_read_ankomstnummer_14_inside_1814(self, session: AsyncSession, company: UUID, user: User) -> None:
    period, postronic = await self.world(
      session, company, user, total=3156, remaining_amount=3156, due_date=date(2026, 5, 20), supplier_invoice_number="1813", arrival_number=14
    )
    await self.ap_entry(session, company, user, period, 859, "Levbet Tele2 Sverige AB (1814)", entry_date=date(2026, 5, 18))
    assert await find_matching_vouchers_for_supplier_invoice(session, company, postronic) == []

  async def test_counts_an_ankomstnummer_only_when_the_amount_settles_the_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    period, inv14 = await self.world(session, company, user, supplier_invoice_number="LF-88010", arrival_number=14)
    await self.ap_entry(session, company, user, period, 400, "Levbet faktura 14")
    assert await find_matching_vouchers_for_supplier_invoice(session, company, inv14) == []

    # A fresh ledger, as the TS's second queued search: the full payment alone.
    other = await make_company(session, user)
    period, inv14 = await self.world(session, other, user, supplier_invoice_number="LF-88010", arrival_number=14)
    await self.ap_entry(session, other, user, period, 1000, "Levbet faktura 14")
    [full] = await find_matching_vouchers_for_supplier_invoice(session, other, inv14)
    assert full["confidence"] == 0.99
    assert "Ankomstnummer 14" in full["match_reason"]
    assert "beloppet stämmer" in full["match_reason"]

  async def test_keeps_an_invoice_number_with_another_amount_as_a_0_90_hint(self, session: AsyncSession, company: UUID, user: User) -> None:
    period, invoice = await self.world(session, company, user)
    await self.ap_entry(session, company, user, period, 400, "Betalning faktura F-9001")
    [candidate] = await find_matching_vouchers_for_supplier_invoice(session, company, invoice)
    assert candidate["confidence"] == 0.9
    assert "Fakturanummer F-9001" in candidate["match_reason"]
    assert "avviker" in candidate["match_reason"]

  async def test_does_not_read_invoice_number_f_900_inside_f_9001(self, session: AsyncSession, company: UUID, user: User) -> None:
    period, invoice = await self.world(session, company, user, supplier_invoice_number="F-900")
    await self.ap_entry(session, company, user, period, 1000, "Betalning faktura F-9001")
    # The amount alone still matches (0.80): the reference must not lift it.
    [candidate] = await find_matching_vouchers_for_supplier_invoice(session, company, invoice)
    assert candidate["confidence"] < 0.9
    assert "Fakturanummer" not in candidate["match_reason"]

  async def test_still_matches_an_ocr_typed_in_groups_against_the_same_digits_run_together(self, session: AsyncSession, company: UUID, user: User) -> None:
    period, invoice = await self.world(session, company, user, supplier_invoice_number="1234 5678")
    await self.ap_entry(session, company, user, period, 1000, "OCR 12345678")
    [candidate] = await find_matching_vouchers_for_supplier_invoice(session, company, invoice)
    assert candidate["confidence"] == 0.99


# ── supplier-voucher-matching.test.ts: a deferring company whose invoice is not booked yet ──────────────────────────


class Registration:
  """registration-first.ts as the TS mocked it: the queued plan and booking, and the calls made."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch, plan: dict[str, Any], booked: dict[str, Any] | None = None) -> None:
    self.planned: list[tuple[OperationContext, Any]] = []
    self.booked: list[dict[str, Any]] = []

    async def plan_by_id(ctx: OperationContext, invoice_id: Any, _options: Any = None) -> dict[str, Any]:
      self.planned.append((ctx, invoice_id))
      return plan

    async def book(_ctx: OperationContext, given: dict[str, Any]) -> dict[str, Any]:
      self.booked.append(given)
      assert booked is not None
      return booked

    monkeypatch.setattr(registration_first, "plan_registration_before_settlement_by_id", plan_by_id)
    monkeypatch.setattr(registration_first, "book_registration_before_settlement", book)


@pytest.mark.usefixtures("side")
class TestLinkBooksADeferredRegistrationFirst:
  REQUIRED = {"ok": True, "required": True, "supplierInvoiceId": "si-1", "payableSek": 1000}

  async def world(self, session: AsyncSession, company: UUID, user: User) -> tuple[str, str]:
    period = await insert_period(session, company, user.id)
    invoice = await insert_supplier_invoice(session, company, user.id, total=1000, remaining_amount=1000, paid_amount=0)
    entry, _ = await insert_entry(session, company, user.id, period, [("2440", 1000, 0), ("1930", 0, 1000)])
    return str(invoice), str(entry)

  async def test_validates_the_link_books_the_registration_then_links_the_voucher(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    invoice, entry = await self.world(session, company, user)
    fake = Rpc(ok_answer("sip-1", "paid", 1000, 0, 1000))
    rpc(monkeypatch, fake)
    first = Registration(monkeypatch, self.REQUIRED, {"ok": True, "journalEntryId": "je-registration", "bookedHere": True, "warnings": []})

    outcome = await link_supplier_invoice_to_voucher(session, user.id, company, supplier_invoice_id=invoice, journal_entry_id=entry)

    assert outcome.ok and outcome.result is not None
    assert outcome.result["registrationJournalEntryId"] == "je-registration"
    [(ctx, planned)] = first.planned
    assert (ctx.company_id, ctx.user_id, planned) == (company, user.id, invoice)
    assert first.booked == [self.REQUIRED]
    assert len(fake.calls) == 1

  async def test_a_registration_booked_elsewhere_is_not_reported_as_this_links(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Port-only: bookedHere false (a concurrent Bokför won) answers None.
    invoice, entry = await self.world(session, company, user)
    rpc(monkeypatch, Rpc(ok_answer("sip-1", "paid", 1000, 0, 1000)))
    Registration(monkeypatch, self.REQUIRED, {"ok": True, "journalEntryId": "je-registration", "bookedHere": False, "warnings": []})
    outcome = await link_supplier_invoice_to_voucher(session, user.id, company, supplier_invoice_id=invoice, journal_entry_id=entry)
    assert outcome.ok and outcome.result is not None and outcome.result["registrationJournalEntryId"] is None

  async def test_a_voucher_that_does_not_fit_refuses_before_the_registration_is_booked(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    invoice, _entry = await self.world(session, company, user)
    fake = Rpc(ok_answer("sip-1", "paid", 1000, 0, 1000))
    rpc(monkeypatch, fake)
    first = Registration(monkeypatch, self.REQUIRED)
    outcome = await link_supplier_invoice_to_voucher(session, user.id, company, supplier_invoice_id=invoice, journal_entry_id=str(uuid4()))
    assert (outcome.ok, outcome.code) == (False, "LINK_SI_VOUCHER_VOUCHER_NOT_FOUND")
    assert (first.booked, fake.calls) == ([], [])

  async def test_a_refused_registration_refuses_the_link_with_the_bokfor_code_no_voucher_is_linked(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    fake = Rpc(ok_answer("sip-1", "paid", 1000, 0, 1000))
    tail = rpc(monkeypatch, fake)
    details = {"invoice_date": "2024-06-01", "registration_first": True, "supplier_invoice_id": "si-1"}
    Registration(monkeypatch, {"ok": False, "code": "PERIOD_LOCKED", "details": details})
    outcome = await link_supplier_invoice_to_voucher(session, user.id, company, supplier_invoice_id=str(uuid4()), journal_entry_id="je-1")
    assert (outcome.ok, outcome.code, outcome.details) == (False, "PERIOD_LOCKED", details)
    assert (fake.calls, tail.anchored) == ([], [])

  async def test_a_typed_bookkeeping_error_from_the_registration_answers_with_its_own_code(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    error = Exception("accrual month locked")
    error.code = "SI_ACCRUED_COST_PERIOD_LOCKED"  # type: ignore[attr-defined]
    Registration(monkeypatch, {"ok": False, "code": "SI_BOOK_FAILED", "error": error, "details": {"registration_first": True}})
    outcome = await link_supplier_invoice_to_voucher(session, user.id, company, supplier_invoice_id=str(uuid4()), journal_entry_id="je-1")
    assert (outcome.ok, outcome.code) == (False, "SI_ACCRUED_COST_PERIOD_LOCKED")

  async def test_the_provider_migration_pass_never_books_a_registration_it_came_in_with_the_sie_journal(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    invoice, entry = await self.world(session, company, user)
    rpc(monkeypatch, Rpc(ok_answer("sip-1", "paid", 1000, 0, 1000)))
    first = Registration(monkeypatch, self.REQUIRED)
    outcome = await link_supplier_invoice_to_voucher(
      session, user.id, company, supplier_invoice_id=invoice, journal_entry_id=entry, registration_in_ledger=True
    )
    assert outcome.ok and outcome.result is not None and outcome.result["registrationJournalEntryId"] is None
    assert first.planned == []


# ── supplier-voucher-matching-kontantmetod.test.ts: the 19xx-credit side (issue #2854) ──────────────────────────────


@pytest.fixture
def bank_side(side: Side) -> Side:
  side.answer = BANK_CREDIT
  return side


@pytest.mark.usefixtures("bank_side")
class TestValidateBankCreditSide:
  async def validate(
    self,
    session: AsyncSession,
    company: UUID,
    user: User,
    lines: list[tuple[str, Any, Any]],
    *,
    remaining: float = 1250,
    total: float | None = None,
    **kwargs: Any,
  ) -> tuple[Any, dict[str, Any], UUID]:
    period = await insert_period(session, company, user.id)
    total = remaining if total is None else total
    invoice = await supplier_invoice(
      session, company, user, total=total, remaining_amount=remaining, paid_amount=total - remaining, **kwargs.pop("invoice", {})
    )
    entry, _ = await insert_entry(
      session, company, user.id, period, lines, entry_date=date(2026, 4, 28), source_type=kwargs.pop("source_type", "manual"), description="Betalning"
    )
    for row in kwargs.pop("rows", []):
      other = invoice["id"] if row[0] == "self" else await insert_supplier_invoice(session, company, user.id, total=row[1], remaining_amount=0)
      await payment_row(session, company, user, other, entry, row[1], row[2])
    return await validate_voucher_for_supplier_invoice_link(session, company, invoice, str(entry)), invoice, entry

  async def test_accepts_the_bank_first_payment_verifikat(self, session: AsyncSession, company: UUID, user: User, bank_side: Side) -> None:
    result, invoice, _ = await self.validate(session, company, user, cash_payment_lines(1250))
    assert result.ok
    assert (result.settlement_side, result.ap_debit_amount, result.payment_amount, result.is_fully_paid) == ("bank_credit", 1250, 1250, True)
    assert bank_side.calls == [(str(company), invoice["id"])]

  async def test_reads_the_credit_column_only(self, session: AsyncSession, company: UUID, user: User) -> None:
    result, _, _ = await self.validate(session, company, user, [("1930", 1250, 0), ("4010", 0, 1250)])
    assert (result.ok, result.code) == (False, "LINK_SI_VOUCHER_NO_BANK_CREDIT")

  # A purchase the owner paid privately (crm#1817).

  @staticmethod
  def owner_paid_lines(total: int, account: str) -> list[tuple[str, Any, Any]]:
    return [("6230", total * Decimal("0.8"), 0), ("2641", total * Decimal("0.2"), 0), (account, 0, total)]

  async def invoice_line(self, session: AsyncSession, invoice_id: Any, account: str) -> None:
    await session.execute(
      text("""
        INSERT INTO supplier_invoice_items (supplier_invoice_id, description, quantity, unit_price, line_total, account_number)
        VALUES (:si, 'Rad', 1, 1000, 1000, :a)
      """),
      {"si": invoice_id, "a": account},
    )

  @pytest.mark.parametrize("account", ["2018", "2893"])
  async def test_owner_accepts_cost_and_moms_against_the_owners_funds_without_reading_the_invoice_lines(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, account: str
  ) -> None:
    failing(session, monkeypatch, "FROM supplier_invoice_items")
    result, _, _ = await self.validate(session, company, user, self.owner_paid_lines(1250, account))
    assert (result.ok, result.settlement_side, result.payment_amount, result.is_fully_paid) == (True, "bank_credit", 1250, True)

  @pytest.mark.parametrize(
    "lines",
    [
      pytest.param([("1930", 1250, 0), ("2018", 0, 1250)], id="an owner deposit"),
      pytest.param([("2440", 1250, 0), ("2893", 0, 1250)], id="a skuld the owner cleared"),
    ],
  )
  async def test_owner_refuses_when_no_purchase_is_booked_also_after_reading_the_invoice_lines(
    self, session: AsyncSession, company: UUID, user: User, lines: list[tuple[str, Any, Any]]
  ) -> None:
    _, invoice, entry = await self.validate(session, company, user, lines)
    await self.invoice_line(session, invoice["id"], "6230")
    result = await validate_voucher_for_supplier_invoice_link(session, company, invoice, str(entry))
    assert (result.ok, result.code, result.details) == (False, "LINK_SI_VOUCHER_NO_BANK_CREDIT", None)

  async def test_owner_accepts_an_inventarie_on_the_account_the_invoice_line_posts_to(self, session: AsyncSession, company: UUID, user: User) -> None:
    refused, invoice, entry = await self.validate(session, company, user, [("1220", 1000, 0), ("2641", 250, 0), ("2893", 0, 1250)])
    assert not refused.ok
    await self.invoice_line(session, invoice["id"], "1220")
    result = await validate_voucher_for_supplier_invoice_link(session, company, invoice, str(entry))
    assert (result.ok, result.payment_amount) == (True, 1250)

  async def test_owner_a_failed_read_of_the_invoice_lines_is_a_db_error(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Port-only: the catch of supplierInvoiceLinePostingAccounts.
    failing(session, monkeypatch, "FROM supplier_invoice_items")
    result, _, _ = await self.validate(session, company, user, [("1930", 1250, 0), ("2018", 0, 1250)])
    assert (result.ok, result.code, result.details) == (False, "LINK_SI_VOUCHER_DB_ERROR", {"reason": "column does not exist"})

  async def test_owner_counts_only_the_19xx_part_of_a_verifikat_that_books_no_purchase(self, session: AsyncSession, company: UUID, user: User) -> None:
    result, _, _ = await self.validate(session, company, user, [("2440", 1250, 0), ("1930", 0, 800), ("2018", 0, 450)])
    assert (result.ok, result.ap_debit_amount, result.payment_amount, result.is_fully_paid) == (True, 800, 800, False)

  async def test_owner_an_employee_utlagg_2820_and_a_2890_credit_are_not_read(self, session: AsyncSession, company: UUID, user: User) -> None:
    for account in ("2820", "2890"):
      async with session.begin_nested() as case:
        result, _, _ = await self.validate(session, company, user, self.owner_paid_lines(1250, account))
        await case.rollback()
      assert (result.ok, result.code) == (False, "LINK_SI_VOUCHER_NO_BANK_CREDIT")

  async def test_names_the_bank_side_when_the_voucher_type_is_excluded(self, session: AsyncSession, company: UUID, user: User) -> None:
    result, _, _ = await self.validate(session, company, user, cash_payment_lines(1250), source_type="storno")
    assert (result.ok, result.code, result.details) == (False, "LINK_SI_VOUCHER_NO_BANK_CREDIT", {"source_type": "storno"})

  async def test_records_a_smaller_payout_as_a_partial_payment(self, session: AsyncSession, company: UUID, user: User) -> None:
    result, _, _ = await self.validate(session, company, user, cash_payment_lines(500))
    assert result.ok
    assert (result.payment_amount, result.remaining_after, result.is_fully_paid) == (500, 750, False)

  async def test_refuses_a_payout_larger_than_the_remainder_and_says_which_side_it_read(self, session: AsyncSession, company: UUID, user: User) -> None:
    result, _, _ = await self.validate(session, company, user, cash_payment_lines(5000))
    assert (result.ok, result.code, result.details) == (False, "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING", {"bank_credit": 5000, "remaining": 1250})

  async def test_refuses_a_voucher_whose_payout_another_invoice_has_already_used(self, session: AsyncSession, company: UUID, user: User) -> None:
    result, _, _ = await self.validate(session, company, user, cash_payment_lines(1250), rows=[("other", 1250, "SEK")])
    assert (result.ok, result.code, result.details) == (False, "LINK_SI_VOUCHER_FULLY_ALLOCATED", {"bank_credit": 1250, "already_linked": 1250})

  async def test_settles_with_what_the_payout_has_left_after_other_invoices_rows(self, session: AsyncSession, company: UUID, user: User) -> None:
    result, _, _ = await self.validate(session, company, user, cash_payment_lines(10000), remaining=4000, rows=[("other", 6000, "SEK")])
    assert result.ok
    assert (result.ap_debit_amount, result.payment_amount, result.is_fully_paid) == (4000, 4000, True)

  async def test_leaves_this_invoices_own_row_to_the_already_linked_guard(self, session: AsyncSession, company: UUID, user: User) -> None:
    result, _, _ = await self.validate(session, company, user, cash_payment_lines(500), remaining=750, total=1250, rows=[("self", 500, "SEK")])
    assert (result.ok, result.code) == (False, "LINK_SI_VOUCHER_ALREADY_LINKED")

  async def test_refuses_a_voucher_whose_rows_are_in_another_currency(self, session: AsyncSession, company: UUID, user: User) -> None:
    result, _, _ = await self.validate(session, company, user, cash_payment_lines(1250), rows=[("other", 100, "EUR")])
    assert (result.ok, result.code) == (False, "LINK_SI_VOUCHER_CURRENCY_MISMATCH")
    assert result.details is not None and result.details["reason"] == "voucher_settles_other_currency"

  # A foreign invoice paid by a plain kronor voucher.
  EUR = {"currency": "EUR", "exchange_rate": Decimal("11.5")}

  async def test_eur_settles_the_full_remaining(self, session: AsyncSession, company: UUID, user: User) -> None:
    result, _, _ = await self.validate(session, company, user, cash_payment_lines(1180), remaining=100, invoice=self.EUR)
    assert result.ok
    assert (result.payment_amount, result.is_fully_paid) == (100, True)

  async def test_eur_refuses_when_the_kronor_voucher_already_carries_a_row_for_another_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    result, _, _ = await self.validate(session, company, user, cash_payment_lines(1180), remaining=100, invoice=self.EUR, rows=[("other", 100, "EUR")])
    assert (result.ok, result.code, result.details) == (False, "LINK_SI_VOUCHER_FULLY_ALLOCATED", {"linked_rows": 1})

  async def test_eur_still_refuses_a_kronor_voucher_far_off_the_invoice_value(self, session: AsyncSession, company: UUID, user: User) -> None:
    result, _, _ = await self.validate(session, company, user, cash_payment_lines(100), remaining=100, invoice=self.EUR)
    assert (result.ok, result.code) == (False, "LINK_SI_VOUCHER_CURRENCY_MISMATCH")
    assert result.details is not None and result.details["reason"] == "fx_deviation_too_large"


@pytest.mark.usefixtures("bank_side")
class TestFindBankCreditSide:
  async def world(self, session: AsyncSession, company: UUID, user: User) -> tuple[UUID, dict[str, Any]]:
    period = await insert_period(session, company, user.id)
    invoice = await supplier_invoice(
      session, company, user, total=1250, remaining_amount=1250, due_date=date(2026, 5, 1), supplier_invoice_number="F-9001", supplier_name="Leverantor AB"
    )
    return period, invoice

  async def payout(self, session: AsyncSession, company: UUID, user: User, period: UUID, credit: float) -> UUID:
    entry, _ = await insert_entry(
      session, company, user.id, period, cash_payment_lines(credit), entry_date=date(2026, 4, 28), description="Betalning Leverantor AB", source_type="manual"
    )
    return entry

  async def test_searches_19xx_credits_inside_the_amount_band_and_offers_the_payout(self, session: AsyncSession, company: UUID, user: User) -> None:
    period, invoice = await self.world(session, company, user)
    entry = await self.payout(session, company, user, period, 1250)
    # candidateAmountBand(1250, 1250) is 1237.48 .. 1262.52: a payout outside it is not searched.
    await self.payout(session, company, user, period, 1262.53)

    [candidate] = await find_matching_vouchers_for_supplier_invoice(session, company, invoice)

    assert (candidate["journal_entry_id"], candidate["settlement_side"], candidate["ap_debit_amount"]) == (str(entry), "bank_credit", 1250)

  async def test_does_not_offer_last_months_payment_of_the_same_amount(self, session: AsyncSession, company: UUID, user: User) -> None:
    period, invoice = await self.world(session, company, user)
    used = await self.payout(session, company, user, period, 1250)
    free = await self.payout(session, company, user, period, 1250)
    last_month = await insert_supplier_invoice(session, company, user.id, total=1250, remaining_amount=0)
    await payment_row(session, company, user, last_month, used, 1250)

    candidates = await find_matching_vouchers_for_supplier_invoice(session, company, invoice)

    assert [c["journal_entry_id"] for c in candidates] == [str(free)]

  async def owner_entry(self, session: AsyncSession, company: UUID, user: User, period: UUID, lines: list[tuple[str, Any, Any]]) -> UUID:
    entry, _ = await insert_entry(session, company, user.id, period, lines, entry_date=date(2026, 4, 28), description="Verifikat", source_type="manual")
    return entry

  async def test_owner_offers_the_verifikat_that_books_the_purchase_not_an_owner_deposit_of_the_same_amount(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    period, invoice = await self.world(session, company, user)
    purchase = await self.owner_entry(session, company, user, period, [("6230", 1000, 0), ("2641", 250, 0), ("2018", 0, 1250)])
    await self.owner_entry(session, company, user, period, [("1930", 1250, 0), ("2018", 0, 1250)])
    [candidate] = await find_matching_vouchers_for_supplier_invoice(session, company, invoice)
    assert (candidate["journal_entry_id"], candidate["settlement_side"], candidate["ap_debit_amount"]) == (str(purchase), "bank_credit", 1250)

  async def test_owner_offers_only_the_19xx_part_of_a_voucher_that_books_no_purchase(self, session: AsyncSession, company: UUID, user: User) -> None:
    # Port-only: the bankPart branch of the finder.
    period, invoice = await self.world(session, company, user)
    entry = await self.owner_entry(session, company, user, period, [("2440", 2495, 0), ("1930", 0, 1250), ("2018", 0, 1245)])
    [candidate] = await find_matching_vouchers_for_supplier_invoice(session, company, invoice)
    assert (candidate["journal_entry_id"], candidate["ap_debit_amount"]) == (str(entry), 1250)

  async def test_owner_reads_no_further_voucher_lines_when_every_candidate_is_a_plain_19xx_credit(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period, invoice = await self.world(session, company, user)
    await self.payout(session, company, user, period, 1250)
    reads: list[str] = []
    real = session.execute

    async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
      reads.append(str(statement))
      return await real(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", execute)
    assert len(await find_matching_vouchers_for_supplier_invoice(session, company, invoice)) == 1
    # One read of journal_entry_lines: the candidate search itself.
    assert len([sql for sql in reads if "FROM journal_entry_lines" in sql]) == 1

  async def test_takes_a_side_the_caller_already_resolved_instead_of_looking_it_up_again(
    self, session: AsyncSession, company: UUID, user: User, bank_side: Side
  ) -> None:
    from api.invoices.supplier_settlement_side import SupplierSettlementSide

    _period, invoice = await self.world(session, company, user)
    resolved = SupplierSettlementSide(side="bank_credit", account_prefix="19", entry_side="credit")
    await find_matching_vouchers_for_supplier_invoice(session, company, invoice, settlement_side=resolved)
    assert bank_side.calls == []
