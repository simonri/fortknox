"""src/lib/invoices/__tests__/voucher-matching-fx.test.ts (invoicing.api.14, at the pin b0b481b9d): foreign-currency
voucher matching on both sides of the sub-ledger.

`journal_entry_lines.currency` labels the DOCUMENT, not the amount: debit/credit hold SEK, and `amount_in_currency`
is the only figure in the invoice's currency. The TS ran the matchers against a mock that executed the PostgREST
filters, because a queued mock cannot tell a correct pre-filter from a broken one; here the filters run in Postgres
over inserted vouchers, which is the thing that mock imitated. Its assertions on the recorded filter list become
assertions on the statements and parameters the matcher sent. The TS fixtures' unbalanced vouchers (a lone 1510
credit) get a balancing line outside the matched range, since posting refuses an unbalanced verifikat.

The supplier side resolves its settlement side through purchasing's supplier_invoice_settlement_side, answered with
AP_DEBIT_SIDE as the TS mocked resolveSupplierSettlementSide (`side`).
"""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import ledger_line_amount
from api.invoices.supplier_voucher_matching import find_matching_vouchers_for_supplier_invoice, validate_voucher_for_supplier_invoice_link
from api.invoices.voucher_matching import find_matching_vouchers_for_invoice, validate_voucher_for_invoice_link
from api.models.user import User
from api.reconciliation import bank_reconciliation
from api.supplier_invoices import service as supplier_invoices_service
from api.tests.invoicing.conftest import insert_invoice, invoice_row, upsert_settings
from api.tests.invoicing.test_supplier_voucher_matching import AP_DEBIT, Side, supplier_invoice
from api.tests.ledger.conftest import insert_period
from api.tests.ledger.owner_fakes import fake_if_stubbed
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_VOUCHER = count(11)

type FxLine = tuple[str, float, float, str | None, float | None]


@pytest.fixture
def side(monkeypatch: pytest.MonkeyPatch) -> Side:
  fake = Side(AP_DEBIT)
  fake_if_stubbed(monkeypatch, supplier_invoices_service, "supplier_invoice_settlement_side", fake)
  return fake


class Statements:
  """Every statement the matcher sent, with its parameters (the TS's recorded queries)."""

  def __init__(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    self.sent: list[tuple[str, dict[str, Any]]] = []
    real = session.execute

    async def execute(statement: Any, params: Any = None, *args: Any, **kwargs: Any) -> Any:
      self.sent.append((str(statement), dict(params or {})))
      return await real(statement, params, *args, **kwargs)

    monkeypatch.setattr(session, "execute", execute)

  def candidate_query(self) -> tuple[str, dict[str, Any]]:
    return next((s, p) for s, p in self.sent if "FROM journal_entries je" in s)

  def line_queries(self) -> list[tuple[str, dict[str, Any]]]:
    """The line reads (not the candidate query, whose EXISTS also reads journal_entry_lines)."""
    return [(s, p) for s, p in self.sent if "FROM journal_entry_lines" in s and "FROM journal_entries je" not in s]


async def fx_entry(
  session: AsyncSession, company: UUID, user: User, lines: Sequence[FxLine], *, description: str = "Inbetalning", entry_date: date = date(2026, 6, 28)
) -> UUID:
  """A posted voucher: (account, debit SEK, credit SEK, currency, amount_in_currency) per line."""
  period = await session.scalar(text("SELECT id FROM fiscal_periods WHERE company_id = :c LIMIT 1"), {"c": company})
  if period is None:
    period = await insert_period(session, company, user.id)
  entry_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status)
      VALUES (:id, :u, :c, :p, :n, 'A', :d, :desc, 'manual', 'draft')
    """),
    {"id": entry_id, "u": user.id, "c": company, "p": period, "n": next(_VOUCHER), "d": entry_date, "desc": description},
  )
  for i, (account, debit, credit, currency, amount_in_currency) in enumerate(lines):
    await session.execute(
      text("""
        INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, currency, amount_in_currency, sort_order)
        VALUES (:e, :a, :d, :cr, :cur, :aic, :s)
      """),
      {
        "e": entry_id,
        "a": account,
        "d": Decimal(str(debit)),
        "cr": Decimal(str(credit)),
        "cur": currency,
        "aic": None if amount_in_currency is None else Decimal(str(amount_in_currency)),
        "s": i,
      },
    )
  await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": entry_id})
  return entry_id


# The three vouchers competing for the EUR invoice. The RIGHT one: credit_amount is the SEK figure (11 500 kr),
# amount_in_currency the 1000 EUR the invoice is quoted in.
CORRECT_EUR: list[FxLine] = [("1510", 0, 11500, "EUR", 1000), ("1930", 11500, 0, "EUR", 1000)]
# The DECOY: an unrelated 87 EUR payment, which happens to be ~1000 kr (balanced on 1930, outside the 151x range).
DECOY: list[FxLine] = [("1510", 0, 1000.5, "EUR", 87), ("1930", 1000.5, 0, "SEK", None)]
# A plain 1000 kr domestic payment: same magnitude, wrong unit, no rate.
DOMESTIC_SEK: list[FxLine] = [("1510", 0, 1000, "SEK", None), ("1930", 1000, 0, "SEK", None)]


async def eur_invoice(session: AsyncSession, company: UUID, user: User, **columns: Any) -> dict[str, Any]:
  """1000 EUR outstanding, booked at 11.50 SEK/EUR = 11 500 kr."""
  values = {
    "invoice_number": "F-9001",
    "currency": "EUR",
    "subtotal": 1000,
    "vat_amount": 0,
    "total": 1000,
    "total_sek": 11500,
    "exchange_rate": Decimal("11.5"),
    "remaining_amount": 1000,
    "paid_amount": 0,
    "status": "sent",
    "invoice_date": date(2026, 6, 1),
    "due_date": date(2026, 6, 30),
    **columns,
  }
  return await invoice_row(session, await insert_invoice(session, company, user.id, **values))


async def sek_invoice(session: AsyncSession, company: UUID, user: User, **columns: Any) -> dict[str, Any]:
  values = {
    "invoice_number": "F-9002",
    "currency": "SEK",
    "subtotal": 1000,
    "vat_amount": 0,
    "total": 1000,
    "remaining_amount": 1000,
    "paid_amount": 0,
    "status": "sent",
    "invoice_date": date(2026, 6, 1),
    "due_date": date(2026, 6, 30),
    **columns,
  }
  return await invoice_row(session, await insert_invoice(session, company, user.id, **values))


# ── findMatchingVouchersForInvoice: the SQL pre-filter ───────────────────────────────────────────────────────────


class TestFindForeignCurrencyInvoice:
  async def test_does_not_exclude_the_correct_eur_voucher_in_the_sql_pre_filter(self, session: AsyncSession, company: UUID, user: User) -> None:
    correct = await fx_entry(session, company, user, CORRECT_EUR, description="Inbetalning utländsk kund")
    await fx_entry(session, company, user, DECOY, description="Inbetalning smabelopp")
    await fx_entry(session, company, user, DOMESTIC_SEK, description="Inbetalning inrikes")
    result = await find_matching_vouchers_for_invoice(session, company, await eur_invoice(session, company, user))
    assert str(correct) in [c["journal_entry_id"] for c in result]

  async def test_quotes_the_matched_amount_in_the_invoice_currency_not_the_sek_column(self, session: AsyncSession, company: UUID, user: User) -> None:
    await fx_entry(session, company, user, CORRECT_EUR)
    [candidate] = await find_matching_vouchers_for_invoice(session, company, await eur_invoice(session, company, user))
    # 1000 EUR; 11 500 here would be the SEK column leaking through.
    assert (candidate["ar_credit_amount"], candidate["currency"]) == (1000, "EUR")

  async def test_prefers_the_correct_voucher_over_a_same_magnitude_decoy(self, session: AsyncSession, company: UUID, user: User) -> None:
    decoy = await fx_entry(session, company, user, DECOY)
    correct = await fx_entry(session, company, user, CORRECT_EUR)
    result = await find_matching_vouchers_for_invoice(session, company, await eur_invoice(session, company, user))
    assert result[0]["journal_entry_id"] == str(correct)
    # 87 EUR is not a plausible settlement of a 1000 EUR invoice at all: it must not be offered.
    assert str(decoy) not in [c["journal_entry_id"] for c in result]

  async def test_never_offers_a_rate_less_domestic_voucher_for_a_eur_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    await fx_entry(session, company, user, DOMESTIC_SEK)
    assert await find_matching_vouchers_for_invoice(session, company, await eur_invoice(session, company, user)) == []

  async def test_bounds_amount_in_currency_and_matches_the_currency_label_not_the_sek_column(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await fx_entry(session, company, user, CORRECT_EUR)
    inv = await eur_invoice(session, company, user)
    statements = Statements(session, monkeypatch)
    await find_matching_vouchers_for_invoice(session, company, inv)
    sql, params = statements.candidate_query()
    assert "l.amount_in_currency >= :neg_ceil AND l.amount_in_currency <= :ceil" in sql
    assert "l.credit_amount >= :floor" not in sql
    assert "l.currency = :cur" in sql and params["cur"] == "EUR"
    # Both FX columns must be projected or every line is unconvertible.
    [(line_sql, _)] = statements.line_queries()
    assert "l.currency" in line_sql and "l.amount_in_currency" in line_sql

  async def test_applies_the_fuzzy_floor_to_the_fx_band_on_both_signs(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await fx_entry(session, company, user, CORRECT_EUR)
    inv = await eur_invoice(session, company, user)
    statements = Statements(session, monkeypatch)
    await find_matching_vouchers_for_invoice(session, company, inv)
    sql, params = statements.candidate_query()
    assert sql.count("(l.amount_in_currency >= :floor OR l.amount_in_currency <= :neg_floor)") == 1
    # hi = lo = 1000 EUR, pad = min(1000 * 0.01, 500) + 0.02: floor 989.98.
    assert (params["floor"], params["neg_floor"]) == (Decimal("989.98"), Decimal("-989.98"))

  async def test_keeps_a_negatively_stored_foreign_figure_inside_the_floored_band(self, session: AsyncSession, company: UUID, user: User) -> None:
    # A few production rows store amount_in_currency negative; the direction comes off the debit/credit side.
    negative = await fx_entry(session, company, user, [("1510", 0, 11500, "EUR", -1000), ("1930", 11500, 0, "SEK", None)])
    result = await find_matching_vouchers_for_invoice(session, company, await eur_invoice(session, company, user))
    assert str(negative) in [c["journal_entry_id"] for c in result]

  async def test_the_floor_keeps_a_small_sibling_line_from_polluting_the_matched_sum(self, session: AsyncSession, company: UUID, user: User) -> None:
    sibling = await fx_entry(session, company, user, [("1510", 0, 11500, "EUR", 1000), ("1510", 0, 1000.5, "EUR", 87), ("1930", 12500.5, 0, "SEK", None)])
    result = await find_matching_vouchers_for_invoice(session, company, await eur_invoice(session, company, user))
    assert str(sibling) in [c["journal_entry_id"] for c in result]
    assert result[0]["ar_credit_amount"] == 1000


# ── SEK-only companies: the 95% path must not move at all ────────────────────────────────────────────────────────


class TestFindSekUntouched:
  async def test_still_matches_a_plain_sek_voucher_on_the_raw_ledger_column(self, session: AsyncSession, company: UUID, user: User) -> None:
    domestic = await fx_entry(session, company, user, DOMESTIC_SEK)
    [candidate] = await find_matching_vouchers_for_invoice(session, company, await sek_invoice(session, company, user))
    assert (candidate["journal_entry_id"], candidate["ar_credit_amount"]) == (str(domestic), 1000)

  async def test_keeps_the_amount_band_on_the_sek_column_and_adds_no_currency_filter(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await fx_entry(session, company, user, DOMESTIC_SEK)
    inv = await sek_invoice(session, company, user)
    statements = Statements(session, monkeypatch)
    await find_matching_vouchers_for_invoice(session, company, inv)
    sql, _params = statements.candidate_query()
    assert "l.credit_amount >= :floor AND l.credit_amount <= :ceil" in sql
    assert "amount_in_currency >=" not in sql and "amount_in_currency <=" not in sql
    assert "l.currency = :cur" not in sql
    # The SEK band is plain >= / <= on the ledger column: no or-group.
    assert " OR " not in sql

  async def test_reads_the_sek_column_even_when_the_line_is_labelled_with_a_foreign_document(self, session: AsyncSession, company: UUID, user: User) -> None:
    await fx_entry(session, company, user, [("1510", 0, 1000, "SEK", None), ("1930", 1000, 0, "EUR", 87)])
    [candidate] = await find_matching_vouchers_for_invoice(session, company, await sek_invoice(session, company, user))
    assert candidate["ar_credit_amount"] == 1000

  async def test_treats_a_legacy_null_invoice_currency_as_sek_not_as_foreign(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # invoices.currency is `text default 'SEK'` and therefore nullable: a NULL must not take the amount_in_currency path.
    await fx_entry(session, company, user, DOMESTIC_SEK)
    inv = await sek_invoice(session, company, user, currency=None, invoice_number="F-9003")
    assert inv["currency"] is None
    statements = Statements(session, monkeypatch)
    await find_matching_vouchers_for_invoice(session, company, inv)
    sql, _params = statements.candidate_query()
    assert "l.currency = :cur" not in sql
    assert "amount_in_currency" not in sql


# ── validateVoucherForInvoiceLink: EXCEEDS_REMAINING + payment amount ─────────────────────────────────────────────


class TestValidateForeignCurrencyInvoice:
  async def validate(self, session: AsyncSession, company: UUID, inv: dict[str, Any], entry: UUID) -> Any:
    return await validate_voucher_for_invoice_link(session, company, inv, str(entry))

  async def test_accepts_the_correct_eur_voucher_instead_of_exceeds_remaining(self, session: AsyncSession, company: UUID, user: User) -> None:
    entry = await fx_entry(session, company, user, CORRECT_EUR)
    # Comparing the 11 500 kr credit against the 1000 EUR remainder rejected the one voucher that was actually right.
    assert (await self.validate(session, company, await eur_invoice(session, company, user), entry)).ok

  async def test_writes_the_payment_amount_in_the_invoice_currency(self, session: AsyncSession, company: UUID, user: User) -> None:
    entry = await fx_entry(session, company, user, CORRECT_EUR)
    result = await self.validate(session, company, await eur_invoice(session, company, user), entry)
    assert result.ok
    # min(11500, 1000) = 1000 by accident; min(1000, 1000) = 1000 on purpose. The distinguishing figure is ar_credit.
    assert (result.ar_credit_amount, result.payment_amount, result.remaining_after, result.is_fully_paid) == (1000, 1000, 0, True)

  async def test_reports_a_partial_settlement_in_the_invoice_currency(self, session: AsyncSession, company: UUID, user: User) -> None:
    # 400 EUR of a 1000 EUR invoice, booked at 11.50 = 4600 kr.
    entry = await fx_entry(session, company, user, [("1510", 0, 4600, "EUR", 400), ("1930", 4600, 0, "SEK", None)])
    result = await self.validate(session, company, await eur_invoice(session, company, user), entry)
    assert result.ok
    assert (result.payment_amount, result.remaining_after, result.is_fully_paid) == (400, 600, False)

  async def test_still_rejects_a_voucher_that_genuinely_exceeds_the_remainder(self, session: AsyncSession, company: UUID, user: User) -> None:
    entry = await fx_entry(session, company, user, [("1510", 0, 17250, "EUR", 1500), ("1930", 17250, 0, "SEK", None)])
    result = await self.validate(session, company, await eur_invoice(session, company, user), entry)
    assert (result.ok, result.code) == (False, "LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING")
    assert result.details is not None and (result.details["ar_credit"], result.details["remaining"]) == (1500, 1000)

  async def test_refuses_a_rate_less_ar_credit_rather_than_reading_it_as_eur(self, session: AsyncSession, company: UUID, user: User) -> None:
    # A 151x credit with no amount_in_currency carries no figure in EUR: summing only readable lines would understate it.
    entry = await fx_entry(session, company, user, [("1510", 0, 11500, "EUR", None), ("1930", 11500, 0, "SEK", None)])
    result = await self.validate(session, company, await eur_invoice(session, company, user), entry)
    assert (result.ok, result.code) == (False, "LINK_VOUCHER_CURRENCY_MISMATCH")

  async def test_settles_a_plain_sek_booked_voucher_via_the_fx_fallback(self, session: AsyncSession, company: UUID, user: User) -> None:
    # The receivable was booked in kronor (SIE import / manual voucher): the RPC settles it and books the residual.
    entry = await fx_entry(session, company, user, [("1510", 0, 11200, "SEK", None), ("1930", 11200, 0, "SEK", None)])
    result = await self.validate(session, company, await eur_invoice(session, company, user), entry)
    assert result.ok
    # Full-remaining settlement in the invoice currency, like the RPC.
    assert (result.ar_credit_amount, result.payment_amount, result.remaining_after, result.is_fully_paid) == (1000, 1000, 0, True)
    assert result.ar_line_currency is None

  async def test_keeps_the_refusal_when_the_sek_total_deviates_more_than_10_percent_from_booked(self, session: AsyncSession, company: UUID, user: User) -> None:
    # 1000 kr against an 11 500 kr booked receivable: wrong voucher, not FX.
    entry = await fx_entry(session, company, user, DOMESTIC_SEK)
    result = await self.validate(session, company, await eur_invoice(session, company, user), entry)
    assert (result.ok, result.code) == (False, "LINK_VOUCHER_CURRENCY_MISMATCH")
    assert result.details is not None and result.details["reason"] == "fx_deviation_too_large"

  async def test_keeps_the_refusal_when_a_readable_line_carries_amount_in_currency_0(self, session: AsyncSession, company: UUID, user: User) -> None:
    # The EUR-labelled zero line is a readable LINE whose 50 kr credit is excluded from the SEK sum: the gate counts lines.
    entry = await fx_entry(session, company, user, [("1510", 0, 950, "SEK", None), ("1510", 0, 50, "EUR", 0), ("1930", 1000, 0, "SEK", None)])
    inv = await eur_invoice(
      session, company, user, invoice_number="F-9010", subtotal=100, total=100, total_sek=1000, exchange_rate=Decimal(10), remaining_amount=100
    )
    result = await self.validate(session, company, inv, entry)
    assert (result.ok, result.code) == (False, "LINK_VOUCHER_CURRENCY_MISMATCH")

  async def test_accepts_a_sek_booked_voucher_on_kontantmetoden(self, session: AsyncSession, company: UUID, user: User) -> None:
    # The bank row carries slightly less than the booked SEK value (the bank's rate against Riksbankens): on
    # kontantmetoden there is no receivable to true up, so the link settles the full remaining.
    await upsert_settings(session, company, user.id, accounting_method="cash")
    entry = await fx_entry(session, company, user, [("1930", 11450, 0, "SEK", None), ("3001", 0, 11450, "SEK", None)])
    assert (await self.validate(session, company, await eur_invoice(session, company, user), entry)).ok

  async def test_refuses_on_kontantmetoden_when_the_invoice_was_booked_at_issue(self, session: AsyncSession, company: UUID, user: User) -> None:
    # journal_entry_id means a 1510 balance at the invoice rate: a kronor settlement leaves a kursdifferens the cash
    # path never books, so the validator refuses exactly where the RPC does.
    await upsert_settings(session, company, user.id, accounting_method="cash")
    registration = await fx_entry(session, company, user, [("1510", 11500, 0, "SEK", None), ("3001", 0, 11500, "SEK", None)])
    entry = await fx_entry(session, company, user, [("1930", 11450, 0, "SEK", None), ("1510", 0, 11450, "SEK", None)])
    inv = await eur_invoice(session, company, user, journal_entry_id=registration)
    result = await self.validate(session, company, inv, entry)
    assert (result.ok, result.code) == (False, "LINK_VOUCHER_CURRENCY_MISMATCH")

  async def test_still_refuses_the_wrong_voucher_on_kontantmetoden(self, session: AsyncSession, company: UUID, user: User) -> None:
    await upsert_settings(session, company, user.id, accounting_method="cash")
    entry = await fx_entry(session, company, user, [("1930", 1000, 0, "SEK", None), ("3001", 0, 1000, "SEK", None)])
    result = await self.validate(session, company, await eur_invoice(session, company, user), entry)
    assert (result.ok, result.code) == (False, "LINK_VOUCHER_CURRENCY_MISMATCH")

  async def test_keeps_the_refusal_when_the_invoice_has_no_exchange_rate(self, session: AsyncSession, company: UUID, user: User) -> None:
    entry = await fx_entry(session, company, user, [("1510", 0, 11500, "SEK", None), ("1930", 11500, 0, "SEK", None)])
    inv = await eur_invoice(session, company, user, invoice_number="F-9011", total_sek=None, exchange_rate=None)
    result = await self.validate(session, company, inv, entry)
    assert (result.ok, result.code) == (False, "LINK_VOUCHER_CURRENCY_MISMATCH")

  async def test_selects_currency_and_amount_in_currency_off_the_lines(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    entry = await fx_entry(session, company, user, CORRECT_EUR)
    inv = await eur_invoice(session, company, user)
    statements = Statements(session, monkeypatch)
    await self.validate(session, company, inv, entry)
    [(line_sql, _)] = statements.line_queries()
    assert "currency" in line_sql.split("FROM")[0] and "amount_in_currency" in line_sql.split("FROM")[0]

  async def test_sek_the_happy_path_is_unchanged(self, session: AsyncSession, company: UUID, user: User) -> None:
    entry = await fx_entry(session, company, user, DOMESTIC_SEK)
    result = await self.validate(session, company, await sek_invoice(session, company, user, invoice_number="F-9004"), entry)
    assert result.ok
    assert (result.ar_credit_amount, result.payment_amount) == (1000, 1000)


# ── Supplier side: 244x debits ───────────────────────────────────────────────────────────────────────────────────

# A number that appears in none of the voucher descriptions: the OCR pass matches on arrival_number and would
# short-circuit the amount logic these tests are about.
SENTINEL_ARRIVAL = 999999
CORRECT_EUR_AP: list[FxLine] = [("2440", 11500, 0, "EUR", 1000), ("1930", 0, 11500, "SEK", None)]
DOMESTIC_AP: list[FxLine] = [("2440", 1000, 0, "SEK", None), ("1930", 0, 1000, "SEK", None)]


async def eur_supplier_invoice(session: AsyncSession, company: UUID, user: User, **columns: Any) -> dict[str, Any]:
  """1000 EUR supplier invoice, booked at 11.50 = 11 500 kr."""
  values = {
    "supplier_invoice_number": "L-9001",
    "currency": "EUR",
    "total": 1000,
    "total_sek": 11500,
    "exchange_rate": Decimal("11.5"),
    "remaining_amount": 1000,
    "paid_amount": 0,
    "status": "registered",
    "invoice_date": date(2026, 6, 1),
    "due_date": date(2026, 6, 30),
    "arrival_number": SENTINEL_ARRIVAL,
    **columns,
  }
  return await supplier_invoice(session, company, user, **values)


async def sek_supplier_invoice(session: AsyncSession, company: UUID, user: User, number: str) -> dict[str, Any]:
  return await supplier_invoice(
    session,
    company,
    user,
    currency="SEK",
    total=1000,
    remaining_amount=1000,
    paid_amount=0,
    status="registered",
    due_date=date(2026, 6, 30),
    supplier_invoice_number=number,
    arrival_number=SENTINEL_ARRIVAL,
  )


@pytest.mark.usefixtures("side")
class TestFindForeignCurrencySupplierInvoice:
  async def test_quotes_the_ap_debit_in_the_invoice_currency(self, session: AsyncSession, company: UUID, user: User) -> None:
    entry = await fx_entry(session, company, user, CORRECT_EUR_AP, description="Betalning utlandsleverantor")
    [candidate] = await find_matching_vouchers_for_supplier_invoice(session, company, await eur_supplier_invoice(session, company, user))
    assert (candidate["journal_entry_id"], candidate["ap_debit_amount"], candidate["currency"]) == (str(entry), 1000, "EUR")

  async def test_never_offers_a_rate_less_domestic_ap_debit_for_a_eur_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    await fx_entry(session, company, user, DOMESTIC_AP, description="Betalning leverantor")
    assert await find_matching_vouchers_for_supplier_invoice(session, company, await eur_supplier_invoice(session, company, user)) == []

  async def test_reads_every_244x_debit_whatever_its_label_and_projects_both_fx_columns(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Feedback seq 930807: a SEK-booked payment voucher can settle a foreign invoice, so the 244x side is not narrowed to
    # lines labelled with the invoice's currency.
    await fx_entry(session, company, user, CORRECT_EUR_AP)
    inv = await eur_supplier_invoice(session, company, user)
    statements = Statements(session, monkeypatch)
    await find_matching_vouchers_for_supplier_invoice(session, company, inv)
    line_queries = statements.line_queries()
    assert line_queries
    assert all("amount_in_currency" in sql for sql, _ in line_queries)
    assert not any("currency =" in sql for sql, _ in line_queries)

  # Feedback seq 930807: a USD invoice paid by an SIE-imported voucher whose 2440 debit carries SEK only.
  USD = {
    "supplier_invoice_number": "US-501",
    "currency": "USD",
    "total": 4.8,
    "total_sek": 45,
    "exchange_rate": Decimal("9.375"),
    "remaining_amount": 4.8,
  }

  async def test_proposes_a_sek_booked_2440_debit_converted_at_the_invoice_rate_as_the_validator_accepts_it(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    entry = await fx_entry(session, company, user, [("2440", 45, 0, None, None), ("1930", 0, 45, None, None)], description="Betalning molntjanst")
    inv = await eur_supplier_invoice(session, company, user, **self.USD)
    [candidate] = await find_matching_vouchers_for_supplier_invoice(session, company, inv)
    assert (candidate["journal_entry_id"], candidate["ap_debit_amount"], candidate["currency"]) == (str(entry), 4.8, "USD")
    assert (candidate["ap_line_currency"], candidate["settlement_side"], candidate["whole_remainder"]) == (None, "ap_debit", True)
    assert "bokförd i SEK" in candidate["match_reason"]

    validation = await validate_voucher_for_supplier_invoice_link(session, company, inv, str(entry))
    assert (validation.ok, validation.payment_amount, validation.is_fully_paid) == (True, 4.8, True)

  async def test_proposes_nothing_the_validator_would_refuse_a_sek_booked_debit_far_from_the_invoice_rate(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    entry = await fx_entry(session, company, user, [("2440", 60, 0, "SEK", None), ("1930", 0, 60, "SEK", None)], description="Betalning")
    inv = await eur_supplier_invoice(session, company, user, **self.USD)
    assert await find_matching_vouchers_for_supplier_invoice(session, company, inv) == []
    validation = await validate_voucher_for_supplier_invoice_link(session, company, inv, str(entry))
    assert not validation.ok
    assert validation.details is not None and validation.details["reason"] == "fx_deviation_too_large"

  async def test_proposes_nothing_the_validator_would_refuse_a_readable_line_next_to_a_sek_booked_one(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    lines: list[FxLine] = [("2440", 5750, 0, "EUR", 500), ("2440", 5750, 0, "SEK", None), ("1930", 0, 11500, "SEK", None)]
    entry = await fx_entry(session, company, user, lines, description="Betalning")
    inv = await eur_supplier_invoice(session, company, user)
    assert await find_matching_vouchers_for_supplier_invoice(session, company, inv) == []
    validation = await validate_voucher_for_supplier_invoice_link(session, company, inv, str(entry))
    assert (validation.ok, validation.code) == (False, "LINK_SI_VOUCHER_CURRENCY_MISMATCH")

  async def test_sek_matches_on_the_raw_column_and_adds_no_currency_filter(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await fx_entry(session, company, user, DOMESTIC_AP, description="Betalning leverantor")
    inv = await sek_supplier_invoice(session, company, user, "L-9002")
    statements = Statements(session, monkeypatch)
    [candidate] = await find_matching_vouchers_for_supplier_invoice(session, company, inv)
    assert candidate["ap_debit_amount"] == 1000
    assert not any("currency =" in sql for sql, _ in statements.line_queries())


@pytest.mark.usefixtures("side")
class TestValidateForeignCurrencySupplierInvoice:
  async def validate(self, session: AsyncSession, company: UUID, inv: dict[str, Any], entry: UUID) -> Any:
    return await validate_voucher_for_supplier_invoice_link(session, company, inv, str(entry))

  async def test_accepts_the_correct_eur_voucher_instead_of_exceeds_remaining(self, session: AsyncSession, company: UUID, user: User) -> None:
    entry = await fx_entry(session, company, user, CORRECT_EUR_AP)
    result = await self.validate(session, company, await eur_supplier_invoice(session, company, user), entry)
    assert result.ok
    assert (result.ap_debit_amount, result.payment_amount) == (1000, 1000)

  async def test_still_rejects_an_ap_debit_that_genuinely_exceeds_the_remainder(self, session: AsyncSession, company: UUID, user: User) -> None:
    entry = await fx_entry(session, company, user, [("2440", 17250, 0, "EUR", 1500), ("1930", 0, 17250, "SEK", None)])
    result = await self.validate(session, company, await eur_supplier_invoice(session, company, user), entry)
    assert (result.ok, result.code) == (False, "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING")
    assert result.details is not None and (result.details["ap_debit"], result.details["remaining"]) == (1500, 1000)

  async def test_refuses_a_rate_less_ap_debit_rather_than_reading_it_as_eur(self, session: AsyncSession, company: UUID, user: User) -> None:
    entry = await fx_entry(session, company, user, [("2440", 11500, 0, "EUR", None), ("1930", 0, 11500, "SEK", None)])
    result = await self.validate(session, company, await eur_supplier_invoice(session, company, user), entry)
    assert (result.ok, result.code) == (False, "LINK_SI_VOUCHER_CURRENCY_MISMATCH")

  async def test_settles_a_plain_sek_booked_244x_voucher_via_the_fx_fallback(self, session: AsyncSession, company: UUID, user: User) -> None:
    entry = await fx_entry(session, company, user, [("2440", 11200, 0, "SEK", None), ("1930", 0, 11200, "SEK", None)])
    result = await self.validate(session, company, await eur_supplier_invoice(session, company, user), entry)
    assert result.ok
    assert (result.ap_debit_amount, result.payment_amount, result.remaining_after, result.is_fully_paid) == (1000, 1000, 0, True)
    assert result.ap_line_currency is None

  async def test_keeps_the_refusal_when_a_readable_244x_line_carries_amount_in_currency_0(self, session: AsyncSession, company: UUID, user: User) -> None:
    entry = await fx_entry(session, company, user, [("2440", 950, 0, "SEK", None), ("2440", 50, 0, "EUR", 0), ("1930", 0, 1000, "SEK", None)])
    inv = await eur_supplier_invoice(
      session, company, user, supplier_invoice_number="L-9010", total=100, total_sek=1000, exchange_rate=Decimal(10), remaining_amount=100
    )
    result = await self.validate(session, company, inv, entry)
    assert (result.ok, result.code) == (False, "LINK_SI_VOUCHER_CURRENCY_MISMATCH")

  async def test_keeps_the_refusal_when_the_sek_total_deviates_more_than_10_percent_from_booked(self, session: AsyncSession, company: UUID, user: User) -> None:
    entry = await fx_entry(session, company, user, DOMESTIC_AP)
    result = await self.validate(session, company, await eur_supplier_invoice(session, company, user), entry)
    assert (result.ok, result.code) == (False, "LINK_SI_VOUCHER_CURRENCY_MISMATCH")
    assert result.details is not None and result.details["reason"] == "fx_deviation_too_large"

  async def test_sek_the_happy_path_is_unchanged(self, session: AsyncSession, company: UUID, user: User) -> None:
    entry = await fx_entry(session, company, user, DOMESTIC_AP)
    result = await self.validate(session, company, await sek_supplier_invoice(session, company, user, "L-9003"), entry)
    assert result.ok
    assert result.ap_debit_amount == 1000


# ── The shared rule itself ───────────────────────────────────────────────────────────────────────────────────────


class TestLedgerLineSideAmountInContract:
  async def test_is_the_same_helper_bank_reconciliation_uses(self) -> None:
    # A second implementation of this rule is how the two sides drift apart again.
    assert bank_reconciliation.ledger_line_amount_in is ledger_line_amount.ledger_line_amount_in
