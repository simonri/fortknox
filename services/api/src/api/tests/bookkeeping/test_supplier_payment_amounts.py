"""lib/bookkeeping/__tests__/supplier-payment-amounts.test.ts (#2955): a manual payment of a foreign-currency supplier
invoice clears the SEK its linked vouchers carry on 244x, never the invoice-currency figure.

At f55bc8614 the door asks public.document_carried_sek (api.documents.carried_sek, module documents) what the ledger
carries, and the test mocks that RPC's answer: `carried` is the same mock. Until supplier-payment-amounts.ts lands
(bookkeeping.delta.22) the old-pin port still reads the vouchers itself, so each such case also builds the ledger that
makes the answer true, and runs against both; the case the old port cannot meet is marked HEAD.

The OLD PIN sections test the loader f55bc8614 removed (its cases moved to tests/pg/document-carried-sek.pg.test.ts)
and the overpayment refusal that moved to planSupplierPayment; they go with that code in bookkeeping.delta.22.
Accounted ran the loader against a queued Supabase mock; here every case builds the same ledger as real rows: the
registration and payment vouchers posted with the accounting guards on, a storno as correctEntry leaves it (original
reversed by a storno, its correction linked by correction_of_id), the supplier invoice and its payment rows. Where the
TS counted the reads (company scoping, the payment-row cap, no line read after a refusal) the port checks what those
reads decide, and spies on the line read.
"""

from datetime import date
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import supplier_payment_amounts as amounts
from api.bookkeeping.correction_chain import MAX_CHAIN_WALK
from api.bookkeeping.supplier_invoice_entries import build_supplier_invoice_payment_lines
from api.bookkeeping.supplier_payment_amounts import (
  CHAIN_HOP_BUDGET,
  MAX_PAYMENT_ROWS,
  load_supplier_invoice_remaining_sek,
  prorate_supplier_payment_sek,
  resolve_supplier_payment_sek,
  supplier_payment_sek_input_issue,
)
from api.documents import carried_sek
from api.money import js_math_round, to_double
from api.tests.bookkeeping.supplier_fakes import fake_supplier_owner_stubs
from api.tests.fixtures.accounted_rows import make_supplier_invoice
from api.tests.fixtures.pg import Line, Seeded, insert_lines, insert_posted_journal_entry, post, scalar, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

HEAD = behind_pin("files", "src/lib/bookkeeping/supplier-payment-amounts.ts", "the ledger's figure comes from document_carried_sek")


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_supplier_owner_stubs(monkeypatch)


class Carried:
  """document_carried_sek's queued answers and the arguments it was asked with. An unqueued read answers the RPC's null."""

  def __init__(self) -> None:
    self.answers: list[dict[str, Any]] = []
    self.calls: list[tuple[str, str, str]] = []

  def sek(self, sek: Any) -> None:
    self.answers.append({"ok": True, "sek": Decimal(str(sek))})


@pytest.fixture(autouse=True)
def carried(monkeypatch: pytest.MonkeyPatch) -> Carried:
  state = Carried()

  async def document_carried_sek(_session: Any, company_id: Any, side: str, document_id: Any) -> dict[str, Any] | None:
    state.calls.append((str(company_id), side, str(document_id)))
    return state.answers.pop(0) if state.answers else None

  monkeypatch.setattr(carried_sek, "document_carried_sek", document_carried_sek)
  return state


class Ledger:
  """One company's supplier ledger, as real rows."""

  def __init__(self, session: AsyncSession, s: Seeded, carried: Carried) -> None:
    self.session = session
    self.s = s
    self.carried = carried
    self._numbers = count(1)

  async def _entry(self, lines: tuple[Line, ...], **kw: Any) -> UUID:
    return await insert_posted_journal_entry(self.session, self.s, voucher_number=next(self._numbers), lines=lines, **kw)

  async def registration(self, credit_sek: Any) -> UUID:
    return await self._entry((Line("6540", debit_amount=Decimal(str(credit_sek))), Line("2440", credit_amount=Decimal(str(credit_sek)))))

  async def payment_voucher(self, debit_sek: Any) -> UUID:
    return await self._entry((Line("2440", debit_amount=Decimal(str(debit_sek))), Line("1930", credit_amount=Decimal(str(debit_sek)))))

  async def _lines_of(self, entry_id: UUID) -> list[Any]:
    return list(
      (
        await self.session.execute(
          text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :e"), {"e": entry_id}
        )
      )
      .mappings()
      .all()
    )

  async def storno(self, original: UUID, correction_lines: tuple[Line, ...] | None = None) -> UUID | None:
    """correctEntry's end state: the original reversed by a storno, and (with lines) a correction naming it."""
    reversal = tuple(
      Line(row["account_number"], debit_amount=row["credit_amount"], credit_amount=row["debit_amount"]) for row in await self._lines_of(original)
    )
    storno = await self._entry(reversal, source_type="storno", reverses_id=original)
    correction: UUID | None = None
    if correction_lines is not None:
      correction = uuid4()
      await self.session.execute(
        text("""
          INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description,
                                       source_type, status, correction_of_id)
          VALUES (:id, :u, :c, :fp, :n, 'A', DATE '2026-06-01', 'Rättelse', 'correction', 'draft', :orig)
        """),
        {"id": correction, "u": self.s.user_id, "c": self.s.company_id, "fp": self.s.fiscal_period_id, "n": next(self._numbers), "orig": original},
      )
      await insert_lines(self.session, correction, correction_lines)
      await post(self.session, correction)
    await self.session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :o"), {"s": storno, "o": original})
    return correction

  async def invoice(self, registration: UUID | None, *, paid_amount: Any = 0, remaining_amount: Any = 37.5, total: Any = 37.5) -> UUID:
    supplier = await scalar(
      self.session, "INSERT INTO suppliers (user_id, company_id, name) VALUES (:u, :c, 'Lev Inc') RETURNING id", u=self.s.user_id, c=self.s.company_id
    )
    arrival = await scalar(self.session, "SELECT count(*) + 1 FROM supplier_invoices WHERE company_id = :c", c=self.s.company_id)
    return await scalar(
      self.session,
      """
        INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, status,
                                       total, vat_amount, currency, exchange_rate, paid_amount, remaining_amount, registration_journal_entry_id)
        VALUES (:u, :c, :sup, :a, :n, DATE '2026-06-01', DATE '2099-12-31', :status, :total, 0, 'USD', 9.6414, :paid, :remaining, :reg)
        RETURNING id
      """,
      u=self.s.user_id,
      c=self.s.company_id,
      sup=supplier,
      a=arrival,
      n=f"L-{arrival}",
      status="partially_paid" if paid_amount else "registered",
      total=Decimal(str(total)),
      paid=Decimal(str(paid_amount)),
      remaining=Decimal(str(remaining_amount)),
      reg=registration,
    )

  async def payment_row(self, invoice_id: UUID, amount: Any, entry_id: UUID | None) -> UUID:
    return await scalar(
      self.session,
      """
        INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, journal_entry_id)
        VALUES (:u, :c, :i, :d, :a, :je) RETURNING id
      """,
      u=self.s.user_id,
      c=self.s.company_id,
      i=invoice_id,
      d=date(2026, 6, 15),
      a=Decimal(str(amount)),
      je=entry_id,
    )


@pytest_asyncio.fixture
async def ledger(session: AsyncSession, carried: Carried) -> Ledger:
  s = await seed_company(session)
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
      VALUES (:u, :c, '6540', 'IT-tjänster', 6, 'expense', 'debit'),
             (:u, :c, '2440', 'Leverantörsskulder', 2, 'liability', 'credit'),
             (:u, :c, '1930', 'Företagskonto', 1, 'asset', 'debit')
      ON CONFLICT DO NOTHING
    """),
    {"u": s.user_id, "c": s.company_id},
  )
  return Ledger(session, s, carried)


def usd_invoice(invoice_id: Any, registration: Any, **overrides: Any) -> dict[str, Any]:
  """The ticket's invoice: 37.50 USD at 9.6414, registered at 361.55 kr on 2440."""
  return make_supplier_invoice(
    **{
      "id": str(invoice_id),
      "currency": "USD",
      "exchange_rate": 9.6414,
      "subtotal": 37.5,
      "vat_amount": 0,
      "total": 37.5,
      "total_sek": 361.55,
      "remaining_amount": 37.5,
      "paid_amount": 0,
      "registration_journal_entry_id": str(registration) if registration else None,
      **overrides,
    }
  )


async def fresh(ledger: Ledger, credit_sek: Any, **overrides: Any) -> dict[str, Any]:
  """ledgerCarries(sek): an open invoice whose registration is posted and that has no payments yet."""
  ledger.carried.sek(credit_sek)
  registration = await ledger.registration(credit_sek)
  invoice_id = await ledger.invoice(registration, total=overrides.get("total", 37.5), remaining_amount=overrides.get("remaining_amount", 37.5))
  return usd_invoice(invoice_id, registration, **overrides)


def load_input(invoice: dict[str, Any]) -> dict[str, Any]:
  return {"id": invoice["id"], "paid_amount": invoice["paid_amount"], "registration_journal_entry_id": invoice["registration_journal_entry_id"]}


def spy_line_reads(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
  reads: list[list[str]] = []
  real = amounts.fetch_lines_by_entry_ids

  async def spy(session: AsyncSession, entry_ids: list[str], *args: Any) -> Any:
    reads.append(list(entry_ids))
    return await real(session, entry_ids, *args)

  monkeypatch.setattr(amounts, "fetch_lines_by_entry_ids", spy)
  return reads


def shape(lines: list[dict[str, Any]]) -> list[list[Any]]:
  return [[line["account_number"], to_double(line["debit_amount"]), to_double(line["credit_amount"])] for line in lines]


# OLD PIN: prorateSupplierPaymentSek


async def test_prorate_a_full_settlement_clears_exactly_the_sek_left() -> None:
  assert prorate_supplier_payment_sek(amount=37.5, remaining=37.5, remaining_sek=361.55) == Decimal("361.55")


async def test_prorate_a_partial_then_the_rest_leaves_nothing_on_244x() -> None:
  first = prorate_supplier_payment_sek(amount=12.5, remaining=37.5, remaining_sek=361.55)
  assert first == Decimal("120.52")
  rest = prorate_supplier_payment_sek(amount=25, remaining=25, remaining_sek=361.55 - to_double(first))
  assert rest == Decimal("241.03")
  assert js_math_round((to_double(first) + to_double(rest)) * 100) / 100 == 361.55


# supplierPaymentSekInputIssue


async def test_input_issue_accepts_amount_sek_on_a_foreign_invoice_and_anything_without_it() -> None:
  assert supplier_payment_sek_input_issue(currency="USD", amount_sek=365) is None
  assert supplier_payment_sek_input_issue(currency="SEK", exchange_rate_difference=0) is None


@pytest.mark.parametrize(
  "issue_input",
  [
    {"currency": "SEK", "amount_sek": 100},
    {"currency": "USD", "amount_sek": 100, "exchange_rate_difference": 0},
    {"currency": "USD", "amount_sek": 100, "has_lines": True},
  ],
)
async def test_input_issue_refuses(issue_input: dict[str, Any]) -> None:
  issue = supplier_payment_sek_input_issue(**issue_input)
  assert issue is not None
  assert issue["field"] == "amount_sek"


# resolveSupplierPaymentSek


async def test_a_sek_invoice_passes_its_amount_through_without_reading_the_ledger(carried: Carried) -> None:
  # A None session: any read would raise.
  result = await resolve_supplier_payment_sek(None, "company-1", make_supplier_invoice(), {"amount": 10000})  # type: ignore[arg-type]
  assert result == {"ok": True, "clearingSek": 10000, "exchangeRateDifference": None}
  assert carried.calls == []


async def test_the_ticket_37_50_usd_fully_settled_clears_361_55_kr(ledger: Ledger) -> None:
  invoice = await fresh(ledger, 361.55)
  result = await resolve_supplier_payment_sek(ledger.session, ledger.s.company_id, invoice, {"amount": 37.5})
  assert result == {"ok": True, "clearingSek": Decimal("361.55"), "exchangeRateDifference": None}
  built = build_supplier_invoice_payment_lines(
    invoice, {"paymentAmount": result["clearingSek"], "exchangeRateDifference": result["exchangeRateDifference"], "paymentAccount": "1686"}
  )
  assert shape(built["lines"]) == [["2440", 361.55, 0], ["1686", 0, 361.55]]


async def test_reads_244x_off_the_vouchers_not_the_rate(ledger: Ledger) -> None:
  # Registration credited 742.12 (per-line rounding) while 76.97 x 9.6418 rounds to 742.13.
  invoice = await fresh(ledger, 742.12, total=76.97, remaining_amount=76.97, exchange_rate=9.6418)
  result = await resolve_supplier_payment_sek(ledger.session, ledger.s.company_id, invoice, {"amount": 76.97})
  assert result["ok"] is True
  assert result["clearingSek"] == Decimal("742.12")


@pytest.mark.parametrize(("amount_sek", "diff", "account"), [(365, -3.45, "7960"), (358, 3.55, "3960")])
async def test_amount_sek_books_the_difference_to_the_cleared_sek(ledger: Ledger, amount_sek: int, diff: float, account: str) -> None:
  invoice = await fresh(ledger, 361.55)
  result = await resolve_supplier_payment_sek(ledger.session, ledger.s.company_id, invoice, {"amount": 37.5, "amountSek": amount_sek})
  assert result == {"ok": True, "clearingSek": Decimal("361.55"), "exchangeRateDifference": Decimal(repr(diff))}
  lines = build_supplier_invoice_payment_lines(
    invoice, {"paymentAccount": "1930", "paymentAmount": result["clearingSek"], "exchangeRateDifference": result["exchangeRateDifference"]}
  )["lines"]
  assert next(line for line in lines if line["account_number"] == "2440")["debit_amount"] == Decimal("361.55")
  assert next(line for line in lines if line["account_number"] == "1930")["credit_amount"] == amount_sek
  fx = next(line for line in lines if line["account_number"] == account)
  assert to_double(fx["debit_amount"] or fx["credit_amount"]) == abs(diff)


async def test_keeps_a_legacy_exchange_rate_difference_on_the_sek_cleared_from_the_ledger(ledger: Ledger) -> None:
  invoice = await fresh(ledger, 361.55)
  result = await resolve_supplier_payment_sek(ledger.session, ledger.s.company_id, invoice, {"amount": 37.5, "exchangeRateDifference": -2})
  assert result == {"ok": True, "clearingSek": Decimal("361.55"), "exchangeRateDifference": -2}


@HEAD
async def test_asks_the_ledger_for_this_invoice_on_this_company(ledger: Ledger, carried: Carried) -> None:
  invoice = await fresh(ledger, 361.55)
  await resolve_supplier_payment_sek(ledger.session, ledger.s.company_id, invoice, {"amount": 37.5})
  assert carried.calls == [(str(ledger.s.company_id), "supplier", invoice["id"])]


async def test_a_part_payment_clears_its_share_and_the_rest_what_is_left(ledger: Ledger, carried: Carried) -> None:
  invoice = await fresh(ledger, 361.55)
  part = await resolve_supplier_payment_sek(ledger.session, ledger.s.company_id, invoice, {"amount": 12.5})
  assert part["ok"] is True
  assert part["clearingSek"] == Decimal("120.52")
  await ledger.payment_row(UUID(invoice["id"]), 12.5, await ledger.payment_voucher(120.52))
  carried.sek(241.03)
  rest = await resolve_supplier_payment_sek(
    ledger.session, ledger.s.company_id, {**invoice, "paid_amount": 12.5, "remaining_amount": 25, "status": "partially_paid"}, {"amount": 25}
  )
  assert rest["ok"] is True
  assert rest["clearingSek"] == Decimal("241.03")


async def test_a_ledger_skuld_far_from_the_invoice_rate_is_refused(ledger: Ledger, carried: Carried) -> None:
  # 99.58 USD at 9.2738 owes 923.49 kr, but the registration was corrected to omvänd skattskyldighet and its rättelse
  # credits 2440 only 738.75 kr. Paying 930 kr would otherwise book 191.25 kr on 7960 as a kursförlust.
  carried.answers.append({"ok": False, "reason": "ledger_rate_mismatch", "expected_sek": Decimal("923.49"), "ledger_sek": Decimal("738.75")})
  registration = await ledger.registration(923.49)
  await ledger.storno(registration, (Line("6540", debit_amount=Decimal("738.75")), Line("2440", credit_amount=Decimal("738.75"))))
  invoice_id = await ledger.invoice(registration, total=99.58, remaining_amount=99.58)
  invoice = usd_invoice(invoice_id, registration, total=99.58, remaining_amount=99.58, exchange_rate=9.2738)
  result = await resolve_supplier_payment_sek(ledger.session, ledger.s.company_id, invoice, {"amount": 99.58, "amountSek": 930})
  assert result == {
    "ok": False,
    "code": "SI_PAID_SEK_UNRESOLVED",
    "details": {"reason": "ledger_rate_mismatch", "invoice_currency": "USD", "expected_sek": Decimal("923.49"), "ledger_sek": Decimal("738.75")},
  }


async def test_a_ledger_skuld_inside_the_10_percent_band_still_clears_what_the_ledger_says(ledger: Ledger) -> None:
  invoice = await fresh(ledger, 330)
  result = await resolve_supplier_payment_sek(ledger.session, ledger.s.company_id, invoice, {"amount": 37.5})
  assert result["ok"] is True
  assert result["clearingSek"] == 330


async def test_a_foreign_invoice_with_no_registration_uses_its_own_booked_rate() -> None:
  result = await resolve_supplier_payment_sek(None, "company-1", usd_invoice("si-usd", None), {"amount": 37.5})  # type: ignore[arg-type]
  assert result == {"ok": True, "clearingSek": Decimal("361.55"), "exchangeRateDifference": None}


async def test_a_foreign_invoice_with_neither_a_registration_nor_a_rate_is_refused() -> None:
  result = await resolve_supplier_payment_sek(None, "company-1", usd_invoice("si-usd", None, exchange_rate=None), {"amount": 37.5})  # type: ignore[arg-type]
  assert result["ok"] is False
  assert result["code"] == "SI_FX_RATE_MISSING"


async def test_an_unresolvable_ledger_is_refused_with_its_reason(ledger: Ledger, carried: Carried) -> None:
  carried.answers.append({"ok": False, "reason": "registration_voucher_not_live"})
  registration = await ledger.registration(361.55)
  await ledger.storno(registration)  # stornoed with no correction
  invoice = usd_invoice(await ledger.invoice(registration), registration)
  result = await resolve_supplier_payment_sek(ledger.session, ledger.s.company_id, invoice, {"amount": 37.5})
  assert result == {"ok": False, "code": "SI_PAID_SEK_UNRESOLVED", "details": {"reason": "registration_voucher_not_live", "invoice_currency": "USD"}}


# OLD PIN: resolveSupplierPaymentSek over the loader's own reads


async def test_an_earlier_bank_matched_partial_is_subtracted_as_booked(ledger: Ledger) -> None:
  registration = await ledger.registration(361.55)
  invoice_id = await ledger.invoice(registration, paid_amount=12.5, remaining_amount=25)
  await ledger.payment_row(invoice_id, 12.5, await ledger.payment_voucher(125))
  invoice = usd_invoice(invoice_id, registration, paid_amount=12.5, remaining_amount=25, status="partially_paid")
  result = await resolve_supplier_payment_sek(ledger.session, ledger.s.company_id, invoice, {"amount": 25})
  assert result["ok"] is True
  assert result["clearingSek"] == Decimal("236.55")


async def test_a_stornoed_registration_is_followed_to_its_correction(ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
  # The original booked 37.50 kr (no rate); its rättelse books 361.55 kr.
  registration = await ledger.registration(37.5)
  correction = await ledger.storno(registration, (Line("6540", debit_amount=Decimal("361.55")), Line("2440", credit_amount=Decimal("361.55"))))
  invoice = usd_invoice(await ledger.invoice(registration), registration)
  reads = spy_line_reads(monkeypatch)
  result = await resolve_supplier_payment_sek(ledger.session, ledger.s.company_id, invoice, {"amount": 37.5})
  assert result["ok"] is True
  assert result["clearingSek"] == Decimal("361.55")
  # Lines are read for the live correction, not the reversed original.
  assert reads[0] == [str(correction)]


async def test_an_overpayment_of_a_foreign_invoice_is_refused_before_the_ledger_is_read() -> None:
  # A None session: the ledger read would raise.
  result = await resolve_supplier_payment_sek(None, "company-1", usd_invoice(uuid4(), uuid4()), {"amount": 40, "amountSek": 385})  # type: ignore[arg-type]
  assert result["ok"] is False
  assert result["code"] == "VALIDATION_ERROR"
  assert result["details"]["field"] == "amount"


# OLD PIN: loadSupplierInvoiceRemainingSek: contradictions are refused, not guessed


async def test_scopes_every_read_to_the_company(ledger: Ledger, session: AsyncSession) -> None:
  invoice = await fresh(ledger, 361.55)
  assert await load_supplier_invoice_remaining_sek(session, ledger.s.company_id, load_input(invoice)) == {"ok": True, "remainingSek": Decimal("361.55")}
  # Another company never sees this company's vouchers.
  other = await seed_company(session)
  assert await load_supplier_invoice_remaining_sek(session, other.company_id, load_input(invoice)) == {"ok": False, "reason": "registration_voucher_not_live"}


async def test_registration_verifikat_shared_with_another_invoice(ledger: Ledger) -> None:
  registration = await ledger.registration(361.55)
  invoice_id = await ledger.invoice(registration)
  await ledger.invoice(registration)
  invoice = usd_invoice(invoice_id, registration)
  assert await load_supplier_invoice_remaining_sek(ledger.session, ledger.s.company_id, load_input(invoice)) == {
    "ok": False,
    "reason": "registration_voucher_shared",
  }


async def test_payment_rows_that_do_not_add_up_to_paid_amount(ledger: Ledger) -> None:
  registration = await ledger.registration(361.55)
  invoice = usd_invoice(await ledger.invoice(registration), registration, paid_amount=12.5)  # paid 12.50 but no row says so
  assert await load_supplier_invoice_remaining_sek(ledger.session, ledger.s.company_id, load_input(invoice)) == {
    "ok": False,
    "reason": "payment_history_mismatch",
  }


async def test_a_payment_voucher_reversed_with_no_correction(ledger: Ledger) -> None:
  registration = await ledger.registration(361.55)
  invoice_id = await ledger.invoice(registration, paid_amount=12.5, remaining_amount=25)
  voucher = await ledger.payment_voucher(120.52)
  await ledger.payment_row(invoice_id, 12.5, voucher)
  await ledger.storno(voucher)
  invoice = usd_invoice(invoice_id, registration, paid_amount=12.5)
  assert await load_supplier_invoice_remaining_sek(ledger.session, ledger.s.company_id, load_input(invoice)) == {
    "ok": False,
    "reason": "payment_voucher_not_posted",
  }


async def test_a_stornoed_payment_voucher_counts_its_correction(ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
  # correctEntry leaves the payment row on the reversed original.
  registration = await ledger.registration(361.55)
  invoice_id = await ledger.invoice(registration, paid_amount=12.5, remaining_amount=25)
  voucher = await ledger.payment_voucher(100)
  await ledger.payment_row(invoice_id, 12.5, voucher)
  correction = await ledger.storno(voucher, (Line("2440", debit_amount=Decimal("120.52")), Line("1930", credit_amount=Decimal("120.52"))))
  reads = spy_line_reads(monkeypatch)
  invoice = usd_invoice(invoice_id, registration, paid_amount=12.5)
  assert await load_supplier_invoice_remaining_sek(ledger.session, ledger.s.company_id, load_input(invoice)) == {"ok": True, "remainingSek": Decimal("241.03")}
  assert reads[0] == [str(registration), str(correction)]


async def test_a_batch_payment_voucher_that_also_settles_another_invoice(ledger: Ledger) -> None:
  registration = await ledger.registration(361.55)
  invoice_id = await ledger.invoice(registration, paid_amount=12.5, remaining_amount=25)
  other_id = await ledger.invoice(await ledger.registration(100), paid_amount=5, remaining_amount=5, total=10)
  batch = await ledger.payment_voucher(200)
  await ledger.payment_row(invoice_id, 12.5, batch)
  await ledger.payment_row(other_id, 5, batch)
  invoice = usd_invoice(invoice_id, registration, paid_amount=12.5)
  assert await load_supplier_invoice_remaining_sek(ledger.session, ledger.s.company_id, load_input(invoice)) == {
    "ok": False,
    "reason": "payment_voucher_shared",
  }


async def test_nothing_left_on_244x_for_an_invoice_the_reskontra_calls_open(ledger: Ledger) -> None:
  registration = await ledger.registration(361.55)
  invoice_id = await ledger.invoice(registration, paid_amount=12.5, remaining_amount=25)
  await ledger.payment_row(invoice_id, 12.5, await ledger.payment_voucher(361.55))
  invoice = usd_invoice(invoice_id, registration, paid_amount=12.5)
  assert await load_supplier_invoice_remaining_sek(ledger.session, ledger.s.company_id, load_input(invoice)) == {"ok": False, "reason": "no_liability_left"}


# OLD PIN: loadSupplierInvoiceRemainingSek: the work one resolution does is bounded


async def test_reads_up_to_max_payment_rows_payment_rows(ledger: Ledger) -> None:
  # Exactly the cap resolves: rows of one invoice on one voucher count its 244x debit once.
  registration = await ledger.registration(361.55)
  paid = js_math_round(0.01 * MAX_PAYMENT_ROWS * 100) / 100
  invoice_id = await ledger.invoice(registration, paid_amount=paid, remaining_amount=37.5 - paid)
  voucher = await ledger.payment_voucher(4.82)
  for _ in range(MAX_PAYMENT_ROWS):
    await ledger.payment_row(invoice_id, 0.01, voucher)
  invoice = usd_invoice(invoice_id, registration, paid_amount=paid)
  assert await load_supplier_invoice_remaining_sek(ledger.session, ledger.s.company_id, load_input(invoice)) == {"ok": True, "remainingSek": Decimal("356.73")}


async def test_more_payment_rows_than_the_cap_are_refused_before_any_voucher_is_read(ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
  registration = await ledger.registration(361.55)
  rows = MAX_PAYMENT_ROWS + 1
  paid = js_math_round(0.01 * rows * 100) / 100
  invoice_id = await ledger.invoice(registration, paid_amount=paid, remaining_amount=37.5 - paid)
  voucher = await ledger.payment_voucher(4.92)
  for _ in range(rows):
    await ledger.payment_row(invoice_id, 0.01, voucher)
  live_walks: list[str] = []
  real_walk = amounts._live_entry_id

  async def counting_walk(session: AsyncSession, company_id: Any, entry_id: str, budget: dict[str, int]) -> Any:
    live_walks.append(entry_id)
    return await real_walk(session, company_id, entry_id, budget)

  monkeypatch.setattr(amounts, "_live_entry_id", counting_walk)
  reads = spy_line_reads(monkeypatch)
  invoice = usd_invoice(invoice_id, registration, paid_amount=paid)
  assert await load_supplier_invoice_remaining_sek(ledger.session, ledger.s.company_id, load_input(invoice)) == {
    "ok": False,
    "reason": "ledger_history_too_long",
  }
  # Only the registration lookup walked a voucher; no line read.
  assert live_walks == [str(registration)]
  assert reads == []


async def test_storno_walks_share_one_hop_budget(ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
  # A registration corrected MAX_CHAIN_WALK times uses MAX_CHAIN_WALK + 1 hops; a stornoed payment voucher then needs
  # more than the budget left.
  registration = await ledger.registration(361.55)
  current = registration
  for _ in range(MAX_CHAIN_WALK):
    corrected = await ledger.storno(current, (Line("6540", debit_amount=Decimal("361.55")), Line("2440", credit_amount=Decimal("361.55"))))
    assert corrected is not None
    current = corrected
  invoice_id = await ledger.invoice(registration, paid_amount=5, remaining_amount=32.5)
  for _ in range(5):
    voucher = await ledger.payment_voucher(9.64)
    await ledger.payment_row(invoice_id, 1, voucher)
    await ledger.storno(voucher, (Line("2440", debit_amount=Decimal("9.64")), Line("1930", credit_amount=Decimal("9.64"))))
  reads = spy_line_reads(monkeypatch)
  invoice = usd_invoice(invoice_id, registration, paid_amount=5)
  assert await load_supplier_invoice_remaining_sek(ledger.session, ledger.s.company_id, load_input(invoice)) == {
    "ok": False,
    "reason": "ledger_history_too_long",
  }
  assert reads == []
  assert CHAIN_HOP_BUDGET == 2 * MAX_CHAIN_WALK
