"""lib/bookkeeping/__tests__/supplier-payment-amounts.test.ts (#2955): a manual payment of a foreign-currency supplier
invoice clears the SEK its linked vouchers carry on 244x, never the invoice-currency figure.

The door asks public.document_carried_sek (api.documents.carried_sek, module documents) what the ledger carries. The TS
mocks that RPC's answer; here every case builds the ledger that makes the answer true, as real rows, and the real function
reads it: the registration and payment vouchers posted with the accounting guards on, a storno as correctEntry leaves it
(original reversed by a storno, its correction linked by correction_of_id), the supplier invoice and its payment rows.
"""

from datetime import date
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.supplier_invoice_entries import build_supplier_invoice_payment_lines
from api.bookkeeping.supplier_payment_amounts import resolve_supplier_payment_sek, supplier_payment_sek_input_issue
from api.documents import carried_sek
from api.money import to_double
from api.tests.bookkeeping.supplier_fakes import fake_supplier_owner_stubs
from api.tests.fixtures.accounted_rows import make_supplier_invoice
from api.tests.fixtures.pg import Line, Seeded, insert_lines, insert_posted_journal_entry, post, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_supplier_owner_stubs(monkeypatch)


@pytest.fixture
def carried_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
  """The arguments document_carried_sek is asked with; the real function answers."""
  calls: list[tuple[str, str, str]] = []
  real = carried_sek.document_carried_sek

  async def spy(session: Any, company_id: Any, side: str, document_id: Any) -> dict[str, Any]:
    calls.append((str(company_id), side, str(document_id)))
    return await real(session, company_id, side, document_id)

  monkeypatch.setattr(carried_sek, "document_carried_sek", spy)
  return calls


class Ledger:
  """One company's supplier ledger, as real rows."""

  def __init__(self, session: AsyncSession, s: Seeded) -> None:
    self.session = session
    self.s = s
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

  async def invoice(self, registration: UUID | None, *, paid_amount: Any = 0, remaining_amount: Any = 37.5, total: Any = 37.5, rate: Any = 9.6414) -> UUID:
    supplier = await scalar(
      self.session, "INSERT INTO suppliers (user_id, company_id, name) VALUES (:u, :c, 'Lev Inc') RETURNING id", u=self.s.user_id, c=self.s.company_id
    )
    arrival = await scalar(self.session, "SELECT count(*) + 1 FROM supplier_invoices WHERE company_id = :c", c=self.s.company_id)
    return await scalar(
      self.session,
      """
        INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, status,
                                       total, vat_amount, currency, exchange_rate, paid_amount, remaining_amount, registration_journal_entry_id)
        VALUES (:u, :c, :sup, :a, :n, DATE '2026-06-01', DATE '2099-12-31', :status, :total, 0, 'USD', :rate, :paid, :remaining, :reg)
        RETURNING id
      """,
      u=self.s.user_id,
      c=self.s.company_id,
      sup=supplier,
      a=arrival,
      n=f"L-{arrival}",
      status="partially_paid" if paid_amount else "registered",
      total=Decimal(str(total)),
      rate=Decimal(str(rate)),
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
async def ledger(session: AsyncSession) -> Ledger:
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
  return Ledger(session, s)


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
  registration = await ledger.registration(credit_sek)
  invoice_id = await ledger.invoice(
    registration, total=overrides.get("total", 37.5), remaining_amount=overrides.get("remaining_amount", 37.5), rate=overrides.get("exchange_rate", 9.6414)
  )
  return usd_invoice(invoice_id, registration, **overrides)


def shape(lines: list[dict[str, Any]]) -> list[list[Any]]:
  return [[line["account_number"], to_double(line["debit_amount"]), to_double(line["credit_amount"])] for line in lines]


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


async def test_a_sek_invoice_passes_its_amount_through_without_reading_the_ledger(carried_calls: list[tuple[str, str, str]]) -> None:
  # A None session: any read would raise.
  result = await resolve_supplier_payment_sek(None, "company-1", make_supplier_invoice(), {"amount": 10000})  # type: ignore[arg-type]
  assert result == {"ok": True, "clearingSek": 10000, "exchangeRateDifference": None}
  assert carried_calls == []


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


async def test_asks_the_ledger_for_this_invoice_on_this_company(ledger: Ledger, carried_calls: list[tuple[str, str, str]]) -> None:
  invoice = await fresh(ledger, 361.55)
  await resolve_supplier_payment_sek(ledger.session, ledger.s.company_id, invoice, {"amount": 37.5})
  assert carried_calls == [(str(ledger.s.company_id), "supplier", invoice["id"])]


async def test_a_part_payment_clears_its_share_and_the_rest_what_is_left(ledger: Ledger) -> None:
  invoice = await fresh(ledger, 361.55)
  part = await resolve_supplier_payment_sek(ledger.session, ledger.s.company_id, invoice, {"amount": 12.5})
  assert part["ok"] is True
  assert part["clearingSek"] == Decimal("120.52")
  await ledger.payment_row(UUID(invoice["id"]), 12.5, await ledger.payment_voucher(120.52))
  await ledger.session.execute(
    text("UPDATE supplier_invoices SET paid_amount = 12.5, remaining_amount = 25, status = 'partially_paid' WHERE id = :i"), {"i": invoice["id"]}
  )
  rest = await resolve_supplier_payment_sek(
    ledger.session, ledger.s.company_id, {**invoice, "paid_amount": 12.5, "remaining_amount": 25, "status": "partially_paid"}, {"amount": 25}
  )
  assert rest["ok"] is True
  assert rest["clearingSek"] == Decimal("241.03")


async def test_a_ledger_skuld_far_from_the_invoice_rate_is_refused(ledger: Ledger) -> None:
  # 99.58 USD at 9.2738 owes 923.49 kr, but the registration was corrected to omvänd skattskyldighet and its rättelse
  # credits 2440 only 738.75 kr. Paying 930 kr would otherwise book 191.25 kr on 7960 as a kursförlust.
  registration = await ledger.registration(923.49)
  await ledger.storno(registration, (Line("6540", debit_amount=Decimal("738.75")), Line("2440", credit_amount=Decimal("738.75"))))
  invoice_id = await ledger.invoice(registration, total=99.58, remaining_amount=99.58, rate=9.2738)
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


async def test_an_unresolvable_ledger_is_refused_with_its_reason(ledger: Ledger) -> None:
  registration = await ledger.registration(361.55)
  await ledger.storno(registration)  # stornoed with no correction
  invoice = usd_invoice(await ledger.invoice(registration), registration)
  result = await resolve_supplier_payment_sek(ledger.session, ledger.s.company_id, invoice, {"amount": 37.5})
  assert result == {"ok": False, "code": "SI_PAID_SEK_UNRESOLVED", "details": {"reason": "registration_voucher_not_live", "invoice_currency": "USD"}}


@pytest.mark.parametrize(("amount", "clearing"), [(37.5, "361.56"), (12.5, "120.52")])
async def test_a_registration_the_settlement_books_first_clears_what_it_will_credit(amount: float, clearing: str) -> None:
  # The Bokför dry run credits 361.56 kr per line while 37.50 x 9.6414 is 361.55.
  result = await resolve_supplier_payment_sek(
    None,  # type: ignore[arg-type]
    "company-1",
    usd_invoice("si-usd", None),
    {"amount": amount, "pendingRegistrationPayableSek": Decimal("361.56")},
  )
  assert result == {"ok": True, "clearingSek": Decimal(clearing), "exchangeRateDifference": None}
