"""The marker-inspection and collectKontantmetodCutoff cases of
src/lib/core/bookkeeping/__tests__/kontantmetod-cutoff.test.ts, against the database. The per-invoice årsomföring
(#3440) is in test_kontantmetod_carries.py.

The TS fed fixture rows through a PostgREST stand-in; here they are real invoices, supplier invoices, payments,
verifikat and kontantmetod_cutoff_entries markers. reports' as-of helpers (fetchPaymentsAsOf, fetchCreditedAfter,
resolveOutstandingAsOf) and invoicing's customer share run as their TS bodies (year_end_fakes) until those modules
land. Ids are uuids, so where the TS relied on its fixture order the cases compare sorted.

The TS's paging case (1001 invoices past PostgREST's 1000-row page) has no counterpart: these reads have no page limit.
"""

from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import engine
from api.bookkeeping.kontantmetod_cutoff import (
  KONTANTMETOD_CUTOFF_DESCRIPTIONS,
  CutoffReceivable,
  build_cutoff_lines,
  collect_kontantmetod_cutoff,
  inspect_kontantmetod_cutoff_postings,
  reverse_lines,
)
from api.money import round_ore_double
from api.reports import service as reports
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.bookkeeping.supplier_fakes import fake_supplier_owner_stubs
from api.tests.bookkeeping.year_end_fakes import install_year_end_fakes
from api.tests.fixtures.pg import Line, Seeded, insert_company, insert_company_member, insert_fiscal_period, insert_posted_journal_entry, insert_user, scalar
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

at_pin = behind_pin("files", "src/lib/core/bookkeeping/kontantmetod-cutoff.ts", "written-off invoices as of period end; basis box and momskod per item")


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  install_year_end_fakes(monkeypatch)
  fake_supplier_owner_stubs(monkeypatch)


def total(lines: list[dict[str, Any]]) -> dict[str, float]:
  return {"debit": round_ore_double(sum(l["debit_amount"] for l in lines)), "credit": round_ore_double(sum(l["credit_amount"] for l in lines))}


async def company(session: AsyncSession, year: int = 2026) -> tuple[Seeded, UUID]:
  """A company with fiscal years `year` (fp-1) and `year + 1` (fp-2)."""
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  fp1 = await insert_fiscal_period(session, user_id, company_id, period_start=date(year, 1, 1), period_end=date(year, 12, 31), name=str(year))
  fp2 = await insert_fiscal_period(session, user_id, company_id, period_start=date(year + 1, 1, 1), period_end=date(year + 1, 12, 31), name=str(year + 1))
  return Seeded(user_id, company_id, fp1), fp2


async def customer_invoice(session: AsyncSession, s: Seeded, **cols: Any) -> UUID:
  customer = await scalar(session, "INSERT INTO customers (user_id, company_id, name) VALUES (:u, :c, 'Kund AB') RETURNING id", u=s.user_id, c=s.company_id)
  values: dict[str, Any] = {
    "invoice_number": "F-1",
    "invoice_date": date(2026, 12, 1),
    "status": "sent",
    "subtotal": None,
    "total": 1250,
    "total_sek": None,
    "vat_amount": 250,
    "vat_amount_sek": None,
    "vat_treatment": "standard_25",
    "document_type": "invoice",
    "currency": "SEK",
    "exchange_rate": None,
    "deduction_total": 0,
    "paid_amount": 0,
    "remaining_amount": None,
    "paid_at": None,
    "credited_invoice_id": None,
    **cols,
  }
  if values["subtotal"] is None:
    values["subtotal"] = values["total"] - values["vat_amount"]
  if values["remaining_amount"] is None:
    values["remaining_amount"] = values["total"] - values["paid_amount"]
  return await scalar(
    session,
    """
      INSERT INTO invoices (user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, subtotal, vat_amount, total, total_sek,
                            vat_amount_sek, vat_treatment, document_type, currency, exchange_rate, deduction_total, paid_amount, remaining_amount,
                            paid_at, credited_invoice_id)
      VALUES (:u, :c, :cu, :invoice_number, :invoice_date, :invoice_date, :status, :subtotal, :vat_amount, :total, :total_sek, :vat_amount_sek,
              :vat_treatment, :document_type, :currency, :exchange_rate, :deduction_total, :paid_amount, :remaining_amount, :paid_at,
              :credited_invoice_id)
      RETURNING id
    """,
    u=s.user_id,
    c=s.company_id,
    cu=customer,
    **values,
  )


async def supplier_invoice(
  session: AsyncSession, s: Seeded, *, items: list[dict[str, Any]] | None = None, supplier_type: str = "swedish_business", **cols: Any
) -> UUID:
  supplier = await scalar(
    session,
    "INSERT INTO suppliers (user_id, company_id, name, supplier_type) VALUES (:u, :c, 'Lev AB', :t) RETURNING id",
    u=s.user_id,
    c=s.company_id,
    t=supplier_type,
  )
  arrival = await scalar(session, "SELECT count(*) + 1 FROM supplier_invoices WHERE company_id = :c", c=s.company_id)
  values: dict[str, Any] = {
    "supplier_invoice_number": f"L-{arrival}",
    "invoice_date": date(2026, 12, 1),
    "status": "registered",
    "total": 1250,
    "total_sek": None,
    "vat_amount": 250,
    "vat_amount_sek": None,
    "reverse_charge": False,
    "is_credit_note": False,
    "currency": "SEK",
    "exchange_rate": None,
    "paid_amount": 0,
    "remaining_amount": None,
    "paid_at": None,
    "credited_invoice_id": None,
    "reverse_charge_kind": None,
    **cols,
  }
  if values["remaining_amount"] is None:
    values["remaining_amount"] = values["total"] - values["paid_amount"]
  invoice_id = await scalar(
    session,
    """
      INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, status, total,
                                     total_sek, vat_amount, vat_amount_sek, reverse_charge, is_credit_note, currency, exchange_rate, paid_amount,
                                     remaining_amount, paid_at, credited_invoice_id, reverse_charge_kind)
      VALUES (:u, :c, :s, :a, :supplier_invoice_number, :invoice_date, :invoice_date, :status, :total, :total_sek, :vat_amount, :vat_amount_sek,
              :reverse_charge, :is_credit_note, :currency, :exchange_rate, :paid_amount, :remaining_amount, :paid_at, :credited_invoice_id,
              :reverse_charge_kind)
      RETURNING id
    """,
    u=s.user_id,
    c=s.company_id,
    s=supplier,
    a=arrival,
    **values,
  )
  for index, item in enumerate(items if items is not None else [{"account_number": "5410", "line_total": 1000}]):
    await session.execute(
      text("""
        INSERT INTO supplier_invoice_items (supplier_invoice_id, sort_order, description, account_number, line_total, unit_price, vat_rate,
                                            reverse_charge_rate)
        VALUES (:si, :i, 'Rad', :account, :total, :total, :rate, :rc)
      """),
      {
        "si": invoice_id,
        "i": index,
        "account": item["account_number"],
        "total": item["line_total"],
        "rate": str(item.get("vat_rate", 0.25)),
        "rc": None if item.get("reverse_charge_rate") is None else str(item["reverse_charge_rate"]),
      },
    )
  return invoice_id


async def customer_payment(session: AsyncSession, s: Seeded, invoice_id: UUID, amount: float, payment_date: date) -> None:
  await session.execute(
    text("INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount) VALUES (:u, :c, :i, :d, :a)"),
    {"u": s.user_id, "c": s.company_id, "i": invoice_id, "d": payment_date, "a": amount},
  )


async def supplier_payment(session: AsyncSession, s: Seeded, invoice_id: UUID, amount: float, payment_date: date) -> None:
  await session.execute(
    text("INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount) VALUES (:u, :c, :i, :d, :a)"),
    {"u": s.user_id, "c": s.company_id, "i": invoice_id, "d": payment_date, "a": amount},
  )


async def collect(session: AsyncSession, s: Seeded, start: str = "2026-01-01", end: str = "2026-12-31") -> Any:
  return await collect_kontantmetod_cutoff(session, s.company_id, start, end)


# ── inspectKontantmetodCutoffPostings ──────────────────────────────────────────────────────────────────────────────


def receivable(**over: Any) -> CutoffReceivable:
  return CutoffReceivable(**{"id": "inv-1", "reference": "F-1", "vat_treatment": "standard_25", "outstanding": 1250, "vat": 250, **over})


class Markers:
  def __init__(self, session: AsyncSession, s: Seeded, fp2: UUID) -> None:
    self.session, self.s, self.fp2 = session, s, fp2
    self.number = 0

  async def add(
    self, kind: str, lines: list[dict[str, Any]], *, next_period: bool = False, entry_date: date | None = None, description: str | None = None
  ) -> str:
    self.number += 1
    entry_id = await insert_posted_journal_entry(
      self.session,
      self.s,
      voucher_number=self.number,
      fiscal_period_id=self.fp2 if next_period else self.s.fiscal_period_id,
      entry_date=entry_date or (date(2027, 1, 1) if next_period else date(2026, 12, 31)),
      source_type="year_end",
      source_id=self.s.fiscal_period_id,
      description=description or "Kontantmetoden",
      lines=[Line(l["account_number"], debit_amount=str(l["debit_amount"]), credit_amount=str(l["credit_amount"])) for l in lines],
    )
    await self.session.execute(
      text("INSERT INTO kontantmetod_cutoff_entries (company_id, fiscal_period_id, kind, journal_entry_id) VALUES (:c, :p, :k, :e)"),
      {"c": self.s.company_id, "p": self.s.fiscal_period_id, "k": kind, "e": entry_id},
    )
    return str(entry_id)

  async def inspect(self, lines: Any) -> Any:
    return await inspect_kontantmetod_cutoff_postings(self.session, self.s.company_id, str(self.s.fiscal_period_id), str(self.fp2), "2026-12-31", lines)


async def markers(session: AsyncSession) -> Markers:
  s, fp2 = await company(session)
  return Markers(session, s, fp2)


def payable_lines() -> Any:
  from api.bookkeeping.kontantmetod_cutoff import CutoffPayable

  return CutoffPayable(id="si-1", reference="L-1", outstanding=1250, vat=250, net_by_account=[{"account": "5410", "amount": 1000}])


class TestInspectKontantmetodCutoffPostings:
  async def test_requires_exact_cut_off_lines_and_exact_next_period_reversals(self, session: AsyncSession) -> None:
    m = await markers(session)
    lines = build_cutoff_lines([receivable()], [payable_lines()], "aktiebolag")
    ar = await m.add("receivable", lines.receivable_lines)
    ar_rev = await m.add("receivable_reversal", reverse_lines(lines.receivable_lines), next_period=True)
    ap = await m.add("payable", lines.payable_lines)
    ap_rev = await m.add("payable_reversal", reverse_lines(lines.payable_lines), next_period=True)
    status = await m.inspect(lines)
    assert (status.complete, status.has_any, status.missing) == (True, True, [])
    assert (status.receivable_entry_id, status.receivable_reversal_id, status.payable_entry_id, status.payable_reversal_id) == (ar, ar_rev, ap, ap_rev)

  async def test_treats_a_single_stale_immutable_marker_as_a_conflict(self, session: AsyncSession) -> None:
    m = await markers(session)
    lines = build_cutoff_lines([receivable()], [], "aktiebolag")
    # The TS bent one line to 999; a posted verifikat must balance, so the stale marker is a whole earlier cut-off.
    stale = build_cutoff_lines([receivable(outstanding=999, vat=199.8)], [], "aktiebolag")
    await m.add("receivable", stale.receivable_lines)
    await m.add("receivable_reversal", reverse_lines(lines.receivable_lines), next_period=True)
    status = await m.inspect(lines)
    assert status.complete is False
    assert "receivable" in status.missing
    assert KONTANTMETOD_CUTOFF_DESCRIPTIONS["receivable"] in status.duplicates

  async def test_treats_an_otherwise_exact_marker_on_the_wrong_date_as_a_conflict(self, session: AsyncSession) -> None:
    m = await markers(session)
    lines = build_cutoff_lines([receivable()], [], "aktiebolag")
    await m.add("receivable", lines.receivable_lines, entry_date=date(2026, 12, 30))
    status = await m.inspect(lines)
    assert status.complete is False
    assert "receivable" in status.missing
    assert KONTANTMETOD_CUTOFF_DESCRIPTIONS["receivable"] in status.duplicates

  async def test_treats_multiple_exact_markers_as_a_duplicate_conflict(self, session: AsyncSession) -> None:
    m = await markers(session)
    lines = build_cutoff_lines([receivable()], [], "aktiebolag")
    await m.add("receivable", lines.receivable_lines)
    await m.add("receivable", lines.receivable_lines)
    await m.add("receivable_reversal", reverse_lines(lines.receivable_lines), next_period=True)
    status = await m.inspect(lines)
    assert status.complete is False
    assert "receivable" in status.missing
    assert KONTANTMETOD_CUTOFF_DESCRIPTIONS["receivable"] in status.duplicates

  async def test_finds_the_pair_through_its_markers_whatever_the_grundbok_text_says(self, session: AsyncSession) -> None:
    m = await markers(session)
    lines = build_cutoff_lines([receivable()], [], "aktiebolag")
    ar = await m.add("receivable", lines.receivable_lines, description="Omformulerad text 2027")
    ar_rev = await m.add("receivable_reversal", reverse_lines(lines.receivable_lines), next_period=True, description="Helt annan text")
    status = await m.inspect(lines)
    assert (status.complete, status.receivable_entry_id, status.receivable_reversal_id, status.missing, status.duplicates) == (True, ar, ar_rev, [], [])

  async def test_reads_a_stornoed_cut_off_as_absent_so_a_replacement_pair_can_be_posted(self, session: AsyncSession) -> None:
    m = await markers(session)
    lines = build_cutoff_lines([receivable()], [], "aktiebolag")
    await insert_accounts(session, m.s.company_id, m.s.user_id, "1510", "2618", "3001")
    ar = await m.add("receivable", lines.receivable_lines)
    await session.execute(
      text("INSERT INTO voucher_sequences (company_id, user_id, fiscal_period_id, voucher_series, last_number) VALUES (:c, :u, :p, 'A', 1)"),
      {"c": m.s.company_id, "u": m.s.user_id, "p": m.s.fiscal_period_id},
    )
    await engine.reverse_entry(session, m.s.company_id, m.s.user_id, ar)
    status = await m.inspect(lines)
    assert status.has_any is False
    assert status.receivable_entry_id is None
    assert status.duplicates == []
    assert status.missing == ["receivable", "receivable_reversal"]

  async def test_fails_closed_when_the_marked_cut_off_cannot_be_inspected(self, session: AsyncSession) -> None:
    s, _ = await company(session)
    # The database refuses the read (a malformed period id here; a lost connection in the TS).
    with pytest.raises(RuntimeError, match="(?i)kunde inte kontrolleras"):
      await inspect_kontantmetod_cutoff_postings(session, s.company_id, "fp-1", "fp-2", "2026-12-31", build_cutoff_lines([], [], "aktiebolag"))


# ── collectKontantmetodCutoff ──────────────────────────────────────────────────────────────────────────────────────


def failing(name: str, message: str) -> Any:
  async def fake(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError(message)

  return fake


class TestCollectKontantmetodCutoff:
  async def test_fails_closed_when_either_reskontra_query_fails(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s, _ = await company(session)
    import api.bookkeeping.kontantmetod_cutoff as cutoff

    real = cutoff._rows

    async def rows(session_: Any, sql: str, params: Any) -> Any:
      if "FROM invoices" in sql:
        raise RuntimeError("read failed")
      return await real(session_, sql, params)

    monkeypatch.setattr(cutoff, "_rows", rows)
    with pytest.raises(RuntimeError, match="(?i)kunde inte läsa reskontran"):
      await collect(session, s)

  async def test_fails_closed_when_payment_history_cannot_be_reconstructed(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s, _ = await company(session)
    await customer_invoice(session, s)
    monkeypatch.setattr(reports, "fetch_payments_as_of", failing("fetch_payments_as_of", "payment read failed"))
    with pytest.raises(RuntimeError, match="(?i)kunde inte läsa betalningar"):
      await collect(session, s)

  async def test_keeps_payments_in_invoice_currency_until_the_sek_balance_is_scaled(self, session: AsyncSession) -> None:
    s, _ = await company(session)
    fx = {"total": 1000, "total_sek": 11500, "vat_amount": 200, "vat_amount_sek": 2300, "currency": "EUR", "exchange_rate": 11.5, "status": "partially_paid"}
    invoice = await customer_invoice(session, s, invoice_number="F-EUR", **fx)
    await customer_payment(session, s, invoice, 200, date(2026, 12, 15))
    supplier = await supplier_invoice(session, s, supplier_invoice_number="L-EUR", items=[{"account_number": "5410", "line_total": 800}], **fx)
    await supplier_payment(session, s, supplier, 200, date(2026, 12, 15))
    result = await collect(session, s)
    assert (result.receivables[0].outstanding, result.receivables[0].vat) == (9200, 1840)
    assert (result.payables[0].outstanding, result.payables[0].vat) == (9200, 1840)

  @at_pin
  async def test_counts_an_invoice_written_off_after_period_end_and_not_one_written_off_by_then(self, session: AsyncSession) -> None:
    s, _ = await company(session)
    # The write-off's own guards (its verifikat, its evidence) are not what this case is about.
    await session.execute(text("SET LOCAL session_replication_role = replica"))
    for number, amount, written_off in (("101", 12500, date(2027, 2, 1)), ("102", 6250, date(2026, 11, 15))):
      cols = {"invoice_number": number, "invoice_date": date(2026, 9, 1), "status": "written_off", "total": amount, "vat_amount": amount / 5}
      invoice = await customer_invoice(session, s, **cols)
      await session.execute(
        text("""
          INSERT INTO invoice_write_offs (id, company_id, invoice_id, kind, entry_date, amount, net_amount, vat_amount, evidence_document_id, reason)
          VALUES (gen_random_uuid(), :c, :i, 'confirmed', :d, :amount, :net, :vat, gen_random_uuid(), 'Konkurs')
        """),
        {"c": s.company_id, "i": invoice, "d": written_off, "amount": amount, "net": amount * 0.8, "vat": amount * 0.2},
      )
    result = await collect(session, s)
    assert [(r.reference, r.outstanding, r.vat) for r in result.receivables] == [("101", 12500, 2500)]

  async def test_treats_a_transaction_less_manual_payment_as_settling_the_fordran(self, session: AsyncSession) -> None:
    s, _ = await company(session)
    invoice = await customer_invoice(
      session, s, invoice_number="001", invoice_date=date(2026, 8, 1), status="paid", total=12500, vat_amount=2500, paid_amount=12500
    )
    await customer_payment(session, s, invoice, 12500, date(2026, 8, 28))
    assert (await collect(session, s)).receivables == []


MIGRATED_SUPPLIER = {
  "supplier_invoice_number": "L-MIG",
  "invoice_date": date(2026, 12, 10),
  "status": "paid",
  "paid_amount": 1250,
  "remaining_amount": 0,
}


class TestMigratedSupplierInvoiceSettledWithoutAPaymentRow:
  async def test_leaves_it_out_and_discloses_it_as_undated_while_nothing_dates_the_settlement(self, session: AsyncSession) -> None:
    s, _ = await company(session)
    await supplier_invoice(session, s, **MIGRATED_SUPPLIER)
    result = await collect(session, s)
    assert result.payables == []
    assert result.undated_settlements == ["L-MIG"]

  async def test_keeps_it_when_paid_at_says_it_was_settled_after_period_end(self, session: AsyncSession) -> None:
    s, _ = await company(session)
    await supplier_invoice(session, s, **{**MIGRATED_SUPPLIER, "paid_at": datetime(2027, 1, 15, 8, tzinfo=UTC)})
    result = await collect(session, s)
    assert (result.payables[0].outstanding, result.payables[0].vat) == (1250, 250)
    assert result.undated_settlements == []

  async def test_drops_it_once_the_evidence_row_is_dated_on_or_before_period_end(self, session: AsyncSession) -> None:
    s, _ = await company(session)
    invoice = await supplier_invoice(session, s, **MIGRATED_SUPPLIER)
    await supplier_payment(session, s, invoice, 1250, date(2026, 12, 20))
    result = await collect(session, s)
    assert (result.payables, result.undated_settlements) == ([], [])

  async def test_keeps_it_when_the_verifikat_that_paid_it_is_dated_after_period_end(self, session: AsyncSession) -> None:
    s, _ = await company(session)
    invoice = await supplier_invoice(session, s, **MIGRATED_SUPPLIER)
    await supplier_payment(session, s, invoice, 1250, date(2027, 1, 8))
    result = await collect(session, s)
    assert (result.payables[0].outstanding, result.payables[0].vat) == (1250, 250)
    assert result.undated_settlements == []

  async def test_does_not_disclose_an_unpaid_invoice(self, session: AsyncSession) -> None:
    s, _ = await company(session)
    await supplier_invoice(session, s, **{**MIGRATED_SUPPLIER, "status": "registered", "paid_amount": 0, "remaining_amount": 1250})
    result = await collect(session, s)
    assert (result.payables[0].outstanding, result.payables[0].vat) == (1250, 250)
    assert result.undated_settlements == []


MIGRATED_CUSTOMER = {"invoice_number": "F-MIG", "invoice_date": date(2026, 11, 30), "status": "paid", "paid_amount": 1250, "remaining_amount": 0}


class TestCustomerInvoiceSettledWithoutAPaymentRow:
  async def test_leaves_a_migrated_paid_invoice_out_of_the_cut_off_and_discloses_it_as_undated(self, session: AsyncSession) -> None:
    s, _ = await company(session)
    await customer_invoice(session, s, **MIGRATED_CUSTOMER)
    result = await collect(session, s)
    assert (result.receivables, result.undated_settlements) == ([], ["F-MIG"])

  async def test_keeps_it_when_paid_at_says_it_was_paid_after_period_end(self, session: AsyncSession) -> None:
    s, _ = await company(session)
    invoice = await customer_invoice(session, s, **{**MIGRATED_CUSTOMER, "paid_at": datetime(2027, 1, 20, 9, tzinfo=UTC)})
    result = await collect(session, s)
    assert [(r.id, r.outstanding, r.vat) for r in result.receivables] == [(str(invoice), 1250, 250)]
    assert result.undated_settlements == []

  async def test_drops_it_without_a_disclosure_when_paid_at_is_on_or_before_period_end(self, session: AsyncSession) -> None:
    s, _ = await company(session)
    await customer_invoice(session, s, **{**MIGRATED_CUSTOMER, "paid_at": datetime(2026, 12, 31, 10, tzinfo=UTC)})
    result = await collect(session, s)
    assert (result.receivables, result.undated_settlements) == ([], [])

  async def test_still_counts_it_as_outstanding_when_a_real_payment_row_is_dated_after_period_end(self, session: AsyncSession) -> None:
    s, _ = await company(session)
    invoice = await customer_invoice(session, s, **MIGRATED_CUSTOMER)
    await customer_payment(session, s, invoice, 1250, date(2027, 1, 8))
    result = await collect(session, s)
    assert [(r.id, r.outstanding, r.vat) for r in result.receivables] == [(str(invoice), 1250, 250)]
    assert result.undated_settlements == []

  async def test_carries_only_the_undated_remainder_of_a_partial_payment_and_discloses_it(self, session: AsyncSession) -> None:
    s, _ = await company(session)
    await customer_invoice(session, s, **{**MIGRATED_CUSTOMER, "status": "partially_paid", "paid_amount": 500, "remaining_amount": 750})
    result = await collect(session, s)
    assert [(r.outstanding, r.vat) for r in result.receivables] == [(750, 150)]
    assert result.undated_settlements == ["F-MIG"]

  async def test_does_not_disclose_an_unpaid_invoice(self, session: AsyncSession) -> None:
    s, _ = await company(session)
    await customer_invoice(session, s, **{**MIGRATED_CUSTOMER, "status": "sent", "paid_amount": 0, "remaining_amount": 1250})
    result = await collect(session, s)
    assert [r.outstanding for r in result.receivables] == [1250]
    assert result.undated_settlements == []

  async def test_treats_a_migrated_credit_note_as_settled_with_the_invoice_it_was_netted_into(self, session: AsyncSession) -> None:
    s, _ = await company(session)
    await customer_invoice(session, s, **{**MIGRATED_CUSTOMER, "invoice_number": "10", "total": 133750, "vat_amount": 26750, "paid_amount": 133750})
    await customer_invoice(
      session,
      s,
      **{
        **MIGRATED_CUSTOMER,
        "invoice_number": "11",
        "invoice_date": date(2026, 12, 3),
        "status": "credited",
        "total": -133750,
        "vat_amount": -26750,
        "paid_amount": 0,
        "remaining_amount": 0,
      },
    )
    result = await collect(session, s)
    assert result.receivables == []
    assert sorted(result.undated_settlements) == ["10", "11"]
    assert build_cutoff_lines(result.receivables, [], "aktiebolag").receivable_lines == []


class TestOriginalCreditedAfterPeriodEnd:
  async def collect(self, session: AsyncSession, s: Seeded) -> Any:
    return await collect(session, s, "2025-01-01", "2025-12-31")

  async def supplier_pair(self, session: AsyncSession, s: Seeded, credit_date: date) -> UUID:
    original = await supplier_invoice(
      session,
      s,
      supplier_invoice_number="L-10",
      invoice_date=date(2025, 12, 10),
      status="credited",
      total=1000,
      total_sek=1000,
      vat_amount=200,
      vat_amount_sek=200,
      remaining_amount=0,
      items=[{"account_number": "5410", "line_total": 800}],
    )
    await supplier_invoice(
      session,
      s,
      supplier_invoice_number="KREDIT-L-10",
      invoice_date=credit_date,
      status="credited",
      total=1000,
      total_sek=1000,
      vat_amount=200,
      vat_amount_sek=200,
      remaining_amount=0,
      is_credit_note=True,
      credited_invoice_id=original,
      items=[{"account_number": "5410", "line_total": 800}],
    )
    return original

  async def customer_pair(self, session: AsyncSession, s: Seeded, credit_date: date, *, migrated: bool, credit_status: str | None = None) -> UUID:
    original = await customer_invoice(
      session,
      s,
      invoice_number="10",
      invoice_date=date(2025, 12, 10),
      status="paid" if migrated else "credited",
      total=1000,
      total_sek=1000,
      vat_amount=200,
      vat_amount_sek=200,
      paid_amount=1000 if migrated else 0,
      remaining_amount=0 if migrated else 1000,
    )
    await customer_invoice(
      session,
      s,
      invoice_number="KR-10",
      invoice_date=credit_date,
      status=credit_status or ("credited" if migrated else "sent"),
      total=-1000,
      total_sek=-1000,
      vat_amount=-200,
      vat_amount_sek=-200,
      paid_amount=0,
      remaining_amount=0,
      credited_invoice_id=original,
    )
    return original

  async def test_keeps_a_supplier_invoice_credited_with_kreditera_after_period_end_at_its_full_total(self, session: AsyncSession) -> None:
    s, _ = await company(session, 2025)
    original = await self.supplier_pair(session, s, date(2026, 1, 15))
    result = await self.collect(session, s)
    assert [(p.id, p.outstanding, p.vat) for p in result.payables] == [(str(original), 1000, 200)]
    assert result.undated_settlements == []

  async def test_still_nets_a_supplier_invoice_credited_on_or_before_period_end_to_zero(self, session: AsyncSession) -> None:
    s, _ = await company(session, 2025)
    await self.supplier_pair(session, s, date(2025, 12, 20))
    result = await self.collect(session, s)
    assert result.payables == []
    assert build_cutoff_lines([], result.payables, "aktiebolag").payable_lines == []

  @pytest.mark.parametrize("migrated", [False, True])
  async def test_keeps_a_customer_invoice_credited_after_period_end_at_its_full_total(self, session: AsyncSession, migrated: bool) -> None:
    s, _ = await company(session, 2025)
    original = await self.customer_pair(session, s, date(2026, 1, 15), migrated=migrated)
    result = await self.collect(session, s)
    assert [(r.id, r.outstanding, r.vat) for r in result.receivables] == [(str(original), 1000, 200)]
    assert result.undated_settlements == []

  @pytest.mark.parametrize("migrated", [False, True])
  async def test_still_nets_a_customer_invoice_credited_on_or_before_period_end_to_zero(self, session: AsyncSession, migrated: bool) -> None:
    s, _ = await company(session, 2025)
    await self.customer_pair(session, s, date(2025, 12, 20), migrated=migrated)
    result = await self.collect(session, s)
    assert build_cutoff_lines(result.receivables, [], "aktiebolag").receivable_lines == []

  async def test_does_not_count_a_credit_note_that_never_took_effect(self, session: AsyncSession) -> None:
    s, _ = await company(session, 2025)
    await self.customer_pair(session, s, date(2026, 1, 15), migrated=True, credit_status="draft")
    result = await self.collect(session, s)
    assert result.receivables == []
    assert result.undated_settlements == ["10"]

  async def test_fails_closed_when_the_credit_notes_cannot_be_read(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s, _ = await company(session, 2025)
    monkeypatch.setattr(reports, "fetch_credited_after", failing("fetch_credited_after", "credit note read failed"))
    with pytest.raises(RuntimeError, match="(?i)kunde inte läsa kreditfakturor"):
      await self.collect(session, s)


ROT = {
  "invoice_number": "F-ROT",
  "invoice_date": date(2026, 8, 1),
  "status": "paid",
  "subtotal": 20000,
  "vat_amount": 5000,
  "total": 25000,
  "deduction_total": 7500,
  "remaining_amount": 0,
}


class TestRotRutDeduction:
  async def rot(self, session: AsyncSession, s: Seeded, *, paid: float | None = None, **over: Any) -> UUID:
    invoice = await customer_invoice(session, s, **{**ROT, **over})
    if paid is not None:
      await customer_payment(session, s, invoice, paid, date(2026, 8, 28))
    return invoice

  async def test_books_nothing_for_a_rot_invoice_the_customer_has_settled_in_full(self, session: AsyncSession) -> None:
    s, _ = await company(session)
    await self.rot(session, s, paid=17500)
    result = await collect(session, s)
    assert result.receivables == []
    assert build_cutoff_lines(result.receivables, [], "aktiebolag").receivable_lines == []

  async def test_carries_only_the_customer_residual_on_a_part_paid_rot_invoice(self, session: AsyncSession) -> None:
    s, _ = await company(session)
    invoice = await self.rot(session, s, paid=10000, status="partially_paid", remaining_amount=7500)
    result = await collect(session, s)
    assert [(r.id, r.outstanding, r.vat) for r in result.receivables] == [(str(invoice), 7500, 2142.86)]
    lines = build_cutoff_lines(result.receivables, [], "aktiebolag").receivable_lines
    by_account = {l["account_number"]: l for l in lines}
    assert by_account["1510"]["debit_amount"] == 7500
    assert by_account["2618"]["credit_amount"] == 2142.86
    assert by_account["3001"]["credit_amount"] == 5357.14
    assert total(lines) == {"debit": 7500, "credit": 7500}

  async def test_puts_the_whole_invoice_moms_into_the_final_period_for_an_unpaid_rot_invoice(self, session: AsyncSession) -> None:
    s, _ = await company(session)
    await self.rot(session, s, status="sent", remaining_amount=17500)
    result = await collect(session, s)
    assert [(r.outstanding, r.vat) for r in result.receivables] == [(17500, 5000)]

  async def test_floors_an_over_collected_customer_share_at_zero(self, session: AsyncSession) -> None:
    s, _ = await company(session)
    await self.rot(session, s, paid=17500.4)
    assert (await collect(session, s)).receivables == []

  async def test_nets_an_unpaid_rot_invoice_and_its_credit_note_to_zero_as_of_period_end(self, session: AsyncSession) -> None:
    s, _ = await company(session)
    original = await self.rot(session, s, status="credited", remaining_amount=17500)
    await self.rot(
      session,
      s,
      invoice_number="K-ROT",
      invoice_date=date(2026, 12, 1),
      status="sent",
      subtotal=-20000,
      vat_amount=-5000,
      total=-25000,
      remaining_amount=-17500,
      credited_invoice_id=original,
    )
    result = await collect(session, s)
    assert sorted(r.outstanding for r in result.receivables) == [-17500, 17500]
    assert sorted(r.vat for r in result.receivables) == [-5000, 5000]
    assert build_cutoff_lines(result.receivables, [], "aktiebolag").receivable_lines == []

  @pytest.mark.parametrize("deduction", [0])
  async def test_leaves_a_plain_invoice_with_the_same_figures_exactly_as_before(self, session: AsyncSession, deduction: float | None) -> None:
    # The TS also ran null and undefined; invoices.deduction_total is NOT NULL here, so 0 is the only plain value.
    s, _ = await company(session)
    invoice = await self.rot(session, s, paid=17500, status="partially_paid", remaining_amount=7500, deduction_total=deduction)
    result = await collect(session, s)
    assert [(r.id, r.outstanding, r.vat) for r in result.receivables] == [(str(invoice), 7500, 1500)]
    by_account = {l["account_number"]: l for l in build_cutoff_lines(result.receivables, [], "aktiebolag").receivable_lines}
    assert (by_account["1510"]["debit_amount"], by_account["3001"]["credit_amount"], by_account["2618"]["credit_amount"]) == (7500, 6000, 1500)


class TestCollectReverseChargeAndCredits:
  @at_pin
  async def test_collects_reverse_charge_rate_supplier_type_and_scaled_declaration_basis(self, session: AsyncSession) -> None:
    s, _ = await company(session)
    invoice = await supplier_invoice(
      session,
      s,
      supplier_type="eu_business",
      supplier_invoice_number="L-RC",
      status="partially_paid",
      total=1000,
      total_sek=11500,
      vat_amount=0,
      vat_amount_sek=0,
      reverse_charge=True,
      currency="EUR",
      exchange_rate=11.5,
      items=[{"account_number": "6540", "line_total": 1000, "vat_rate": 0, "reverse_charge_rate": 0.12}],
    )
    await supplier_payment(session, s, invoice, 200, date(2026, 12, 15))
    result = await collect(session, s)
    payable = result.payables[0]
    assert (payable.outstanding, payable.vat, payable.reverse_charge) == (9200, 0, True)
    assert payable.reverse_charge_groups == [{"rate": 0.12, "base": 9200, "nonBasisBase": 9200, "kind": "eu_services"}]
    lines = {l["account_number"]: l for l in build_cutoff_lines([], result.payables, "aktiebolag").payable_lines}
    assert lines["2624"]["credit_amount"] == 1104
    assert lines["2645"]["debit_amount"] == 1104
    assert lines["4536"]["debit_amount"] == 9200

  async def reverse_charge_invoice(self, session: AsyncSession, s: Seeded, *accounts: tuple[str, int], **cols: Any) -> None:
    items = [{"account_number": account, "line_total": amount, "vat_rate": 0} for account, amount in accounts]
    await supplier_invoice(session, s, supplier_type="eu_business", total=1000, vat_amount=0, reverse_charge=True, items=items, **cols)

  async def set_momskod(self, session: AsyncSession, s: Seeded, account: str, rate: str | None) -> None:
    await insert_accounts(session, s.company_id, s.user_id, account)
    await session.execute(
      text("""
        UPDATE chart_of_accounts SET default_vat_treatment = 'reverse_charge_eu_goods', default_vat_rate = CAST(:rate AS numeric)
         WHERE company_id = :c AND account_number = :account
      """),
      {"c": s.company_id, "account": account, "rate": rate},
    )

  @at_pin
  async def test_carries_an_eu_goods_purchase_to_its_own_basis_box_apart_from_eu_services(self, session: AsyncSession) -> None:
    # crm#1323.
    s, _ = await company(session)
    await self.reverse_charge_invoice(session, s, ("4010", 1000), supplier_invoice_number="si-goods", reverse_charge_kind="eu_goods")
    await self.reverse_charge_invoice(session, s, ("4010", 1000), supplier_invoice_number="si-services")
    result = await collect(session, s)
    assert {p.reference: p.reverse_charge_groups[0]["kind"] for p in result.payables} == {"si-goods": "eu_goods", "si-services": "eu_services"}
    lines = build_cutoff_lines([], result.payables, "aktiebolag").payable_lines
    debits = {l["account_number"]: l["debit_amount"] for l in lines}
    assert (debits["4515"], debits["4535"]) == (1000, 1000)
    assert sum(l["credit_amount"] for l in lines if l["account_number"] == "2614") == 500

  @at_pin
  async def test_takes_no_basis_pair_for_an_item_on_an_account_whose_momskod_reports_the_ruta_itself(self, session: AsyncSession) -> None:
    # crm#1096: rutor 20 to 24.
    s, _ = await company(session)
    await self.set_momskod(session, s, "4056", None)
    await self.reverse_charge_invoice(session, s, ("4056", 600), ("6540", 400))
    result = await collect(session, s)
    assert result.payables[0].reverse_charge_groups == [{"rate": 0.25, "base": 1000, "nonBasisBase": 400, "kind": "eu_services"}]
    lines = {l["account_number"]: l for l in build_cutoff_lines([], result.payables, "aktiebolag").payable_lines}
    assert lines["2614"]["credit_amount"] == 250
    assert lines["4535"]["debit_amount"] == 400
    assert lines["4598"]["credit_amount"] == 400

  @at_pin
  async def test_self_assesses_an_item_on_an_account_at_12_percent_at_that_sats_without_a_pair(self, session: AsyncSession) -> None:
    # crm#1096.
    s, _ = await company(session)
    await self.set_momskod(session, s, "4057", "0.12")
    await self.reverse_charge_invoice(session, s, ("4057", 600), ("6540", 400))
    result = await collect(session, s)
    assert result.payables[0].reverse_charge_groups == [
      {"rate": 0.12, "base": 600, "nonBasisBase": 0, "kind": "eu_services"},
      {"rate": 0.25, "base": 400, "nonBasisBase": 400, "kind": "eu_services"},
    ]
    lines = {l["account_number"]: l for l in build_cutoff_lines([], result.payables, "aktiebolag").payable_lines}
    assert lines["2624"]["credit_amount"] == 72
    assert lines["2614"]["credit_amount"] == 100
    assert lines["4535"]["debit_amount"] == 400
    assert "4516" not in lines

  async def test_nets_customer_and_supplier_credits_to_zero_as_of_period_end(self, session: AsyncSession) -> None:
    s, _ = await company(session)
    original = await customer_invoice(session, s, invoice_number="F-1", invoice_date=date(2026, 11, 1), status="credited", total_sek=1250, vat_amount_sek=250)
    await customer_invoice(
      session,
      s,
      invoice_number="K-1",
      status="sent",
      total=-1250,
      total_sek=-1250,
      vat_amount=-250,
      vat_amount_sek=-250,
      remaining_amount=0,
      credited_invoice_id=original,
    )
    supplier_original = await supplier_invoice(
      session, s, supplier_invoice_number="L-1", invoice_date=date(2026, 11, 1), status="credited", total_sek=1250, vat_amount_sek=250, remaining_amount=0
    )
    await supplier_invoice(
      session,
      s,
      supplier_invoice_number="LK-1",
      status="credited",
      total_sek=1250,
      vat_amount_sek=250,
      remaining_amount=0,
      is_credit_note=True,
      credited_invoice_id=supplier_original,
    )
    result = await collect(session, s)
    assert sorted(r.outstanding for r in result.receivables) == [-1250, 1250]
    assert result.payables == []
    assert sorted(result.undated_settlements) == ["L-1", "LK-1"]
    lines = build_cutoff_lines(result.receivables, result.payables, "aktiebolag")
    assert (lines.receivable_lines, lines.payable_lines) == ([], [])
