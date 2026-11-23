"""Ports of src/lib/invoices/__tests__/duplicate-payment-candidates.test.ts (27), duplicate-payment-sweep-params.test.ts
(3) and duplicate-payment-candidates.tool.test.ts (5): the mark-paid duplicate-payment sweeps
(api.invoices.duplicate_payment_candidates, ported early by invoicing.api.01).

The TS recorded the PostgREST builder calls of each `.from()` and served queued pages; the sweep-params file read the
URL postgrest-js put on the wire, and the tool file ran the sweeps against a real PostgREST. Here the bank rows and
open invoices are rows of the company, the sweeps run as the port's SQL, and the call assertions read the statements
the session sent (`Sweeps`): one per `.from()`, with the bound band, window and needle. A PostgREST filter becomes the
SQL predicate the port writes for it: `.or(and(or(currency..),or(name ilike..)))` is one ANDed
`(currency ..) AND (merchant_name ILIKE :needle OR description ILIKE :needle)`.

The TS mock served rows the real WHERE clause would not return (a row dated outside the window, a reference-only row
with no name hit); those rows sit where the sweep finds them: dated inside the window, carrying the name the needle
probes. `lib/logger` warnings are structlog events (capture_logs).
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.invoices.duplicate_payment_candidates import find_duplicate_payment_candidates_for_invoice, find_duplicate_payment_candidates_for_supplier_invoice
from api.models.user import User
from api.tests.banking.conftest import insert_transaction, replica
from api.tests.invoicing.conftest import insert_invoice
from api.tests.ledger.conftest import insert_entry, insert_period
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

SEK_ROWS = "(currency IS NULL OR currency = 'SEK')"
EUR_ROWS = "currency = 'EUR'"
NAME_PROBE = "(merchant_name ILIKE :needle OR description ILIKE :needle)"


class Sweep:
  def __init__(self, table: str, sql: str, params: dict[str, Any]) -> None:
    self.table = table
    self.sql = " ".join(sql.split())
    self.params = params


class Sweeps(list[Sweep]):
  pass


@asynccontextmanager
async def sweeps(session: AsyncSession) -> AsyncIterator[Sweeps]:
  """The TS's recorded `.from()` calls: every SELECT on transactions or invoices the sweep sent."""
  seen = Sweeps()
  engine = session.bind.sync_engine if hasattr(session.bind, "sync_engine") else session.get_bind().sync_engine  # type: ignore[union-attr]

  def record(_conn: Any, clause: Any, multiparams: Any, params: Any, _execution_options: Any) -> None:
    flat = " ".join(str(clause).split())
    bound_params = multiparams[0] if multiparams and isinstance(multiparams[0], dict) else params or {}
    for table in ("transactions", "invoices"):
      if flat.startswith("SELECT") and f"FROM {table} WHERE" in flat:
        seen.append(Sweep(table, flat, dict(bound_params)))

  event.listen(engine, "before_execute", record)
  try:
    yield seen
  finally:
    event.remove(engine, "before_execute", record)


def bound(sweep: Sweep, name: str) -> Any:
  """A bound value as the TS's recorded filter argument: numerics compared as numbers."""
  value = sweep.params[name]
  return Decimal(str(value)) if isinstance(value, int | float | Decimal) else value


class Bank:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session = session
    self.company = company
    self.user = user
    self.ids: dict[str, str] = {}
    self.names: dict[str, str] = {}
    self.period: UUID | None = None
    self.voucher = 600

  def name(self, row_id: str) -> str:
    return self.names[row_id]

  async def entry(self, name: str) -> UUID:
    """A posted verifikat the bank row is already booked on."""
    if self.period is None:
      self.period = await insert_period(self.session, self.company, self.user.id)
    self.voucher += 1
    async with replica(self.session):
      entry_id, _ = await insert_entry(self.session, self.company, self.user.id, self.period, [("1930", 100, 0), ("3001", 0, 100)], voucher_number=self.voucher)
    self.ids[name] = str(entry_id)
    return entry_id

  async def row(
    self,
    name: str,
    *,
    date_: str = "2026-05-10",
    amount: Any = 12500,
    description: str = "Inbetalning Acme AB",
    merchant_name: str | None = "Acme AB",
    reference: str | None = None,
    journal_entry: str | None = None,
    currency: str = "SEK",
    amount_sek: Any = None,
    exchange_rate: Any = None,
  ) -> str:
    """The TS's bankRow(): an unlinked business bank row."""
    je = await self.entry(journal_entry) if journal_entry else None
    async with replica(self.session):
      row_id = await insert_transaction(
        self.session,
        self.company,
        self.user.id,
        amount=Decimal(str(amount)),
        tx_date=date.fromisoformat(date_),
        description=description,
        currency=currency,
        merchant_name=merchant_name,
        reference=reference,
        journal_entry_id=je,
        amount_sek=None if amount_sek is None else Decimal(str(amount_sek)),
        exchange_rate=None if exchange_rate is None else Decimal(str(exchange_rate)),
        is_business=True,
      )
    self.ids[name] = str(row_id)
    self.names[str(row_id)] = name
    return str(row_id)

  async def open_invoice(self, number: str, *, remaining: Any, due: str) -> None:
    await insert_invoice(
      self.session,
      self.company,
      self.user.id,
      status="sent",
      invoice_number=number,
      customer_id=None,
      total=Decimal(str(remaining)),
      remaining_amount=Decimal(str(remaining)),
      due_date=date.fromisoformat(due),
      invoice_date=date(2026, 7, 1),
    )


@pytest_asyncio.fixture
async def bank(session: AsyncSession, company: UUID, user: User) -> Bank:
  return Bank(session, company, user)


SEK_INVOICE: dict[str, Any] = {
  "invoice_number": "2026-0042",
  "customer_name": "Acme AB",
  "currency": "SEK",
  "total": 12500,
  "total_sek": 12500,
  "exchange_rate": None,
}
EUR_INVOICE_WITH_RATE: dict[str, Any] = {
  "invoice_number": "2026-0043",
  "customer_name": "Acme AB",
  "currency": "EUR",
  "total": 1000,
  "total_sek": 11500,
  "exchange_rate": 11.5,
}
EUR_INVOICE_NO_RATE: dict[str, Any] = {**EUR_INVOICE_WITH_RATE, "total_sek": None, "exchange_rate": None}


async def customer(session: AsyncSession, bank: Bank, invoice: dict[str, Any], amount: Any, payment_date: str) -> list[Any]:
  return list(
    await find_duplicate_payment_candidates_for_invoice(session, company_id=bank.company, invoice=invoice, payment_amount=amount, payment_date=payment_date)
  )


def warnings(logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [entry for entry in logs if entry.get("log_level") in ("warning", "warn")]


def name_sweep(sweep: Sweep, currency_rows: str, needle: str) -> None:
  """The ONE logic expression a currency sweep sends: currency AND name probe, with the alnum needle."""
  assert f"AND {currency_rows} AND {NAME_PROBE}" in sweep.sql
  assert sweep.params["needle"] == f"%{needle}%"


class TestFindDuplicatePaymentCandidatesForInvoice:
  async def test_sek_invoice_one_kronor_banded_query_probing_merchant_name_or_description_on_the_first_token(self, session: AsyncSession, bank: Bank) -> None:
    await bank.row("tx-1")
    async with sweeps(session) as seen:
      candidates = await customer(session, bank, SEK_INVOICE, 12500, "2026-05-10")

    # One query, one alnum needle, both columns.
    assert len(seen) == 1
    assert bound(seen[0], "lo") == 12250
    assert bound(seen[0], "hi") == 12750
    assert "amount > 0" in seen[0].sql
    # The band is kronor, so the rows it is applied to are kronor, in the same expression as the name probe.
    name_sweep(seen[0], SEK_ROWS, "acme")
    for column in ("currency", "amount_sek", "exchange_rate", "journal_entry_id"):
      assert column in seen[0].sql.split(" FROM ", 1)[0]

    assert len(candidates) == 1
    assert bank.name(candidates[0]["id"]) == "tx-1"
    assert candidates[0]["match_reason"] == "name_amount_fuzzy"
    assert candidates[0]["journal_entry_id"] is None

  async def test_abbreviated_bank_text_hi3g_in_the_description_merchant_name_empty_is_a_candidate_issue_2299(self, session: AsyncSession, bank: Bank) -> None:
    await bank.row("tx-hi3g", description="HI3G", merchant_name=None)
    async with sweeps(session) as seen:
      candidates = await customer(session, bank, {**SEK_INVOICE, "customer_name": "Hi3G Access AB"}, 12500, "2026-05-10")
    name_sweep(seen[0], SEK_ROWS, "hi3g")
    assert [(bank.name(c["id"]), c["match_reason"]) for c in candidates] == [("tx-hi3g", "name_amount_fuzzy")]

  async def test_a_row_that_is_already_a_verifikat_comes_back_as_already_booked_ranked_first_with_its_journal_entry_id(
    self, session: AsyncSession, bank: Bank
  ) -> None:
    await bank.row("tx-unlinked", date_="2026-05-11")
    await bank.row("tx-booked", date_="2026-05-10", journal_entry="je-61")
    candidates = await customer(session, bank, SEK_INVOICE, 12500, "2026-05-10")
    assert [(bank.name(c["id"]), c["match_reason"], c["journal_entry_id"]) for c in candidates] == [
      ("tx-booked", "already_booked", bank.ids["je-61"]),
      ("tx-unlinked", "name_amount_fuzzy", None),
    ]

  async def test_eur_invoice_with_a_rate_bands_eur_rows_in_eur_and_kronor_rows_in_kronor(self, session: AsyncSession, bank: Bank) -> None:
    async with sweeps(session) as seen:
      await customer(session, bank, EUR_INVOICE_WITH_RATE, 1000, "2026-05-10")
    # One query per currency sweep (EUR, SEK).
    assert len(seen) == 2
    name_sweep(seen[0], EUR_ROWS, "acme")
    assert (bound(seen[0], "lo"), bound(seen[0], "hi")) == (980, 1020)
    name_sweep(seen[1], SEK_ROWS, "acme")
    assert (bound(seen[1], "lo"), bound(seen[1], "hi")) == (11270, 11730)

  async def test_eur_invoice_a_1_000_sek_bank_row_is_not_offered_as_the_payment_for_1_000_eur(self, session: AsyncSession, bank: Bank) -> None:
    await bank.row("tx-sek-1000", amount=1000, currency="SEK")
    assert await customer(session, bank, EUR_INVOICE_WITH_RATE, 1000, "2026-05-10") == []

  async def test_eur_invoice_with_a_rate_the_11_500_sek_bank_row_that_actually_paid_it_is_offered(self, session: AsyncSession, bank: Bank) -> None:
    await bank.row("tx-sek-11500", amount=11500, currency="SEK")
    candidates = await customer(session, bank, EUR_INVOICE_WITH_RATE, 1000, "2026-05-10")
    assert [bank.name(c["id"]) for c in candidates] == ["tx-sek-11500"]

  async def test_eur_invoice_with_a_rate_a_1_000_eur_bank_row_still_matches_in_its_own_currency(self, session: AsyncSession, bank: Bank) -> None:
    await bank.row("tx-eur-1000", amount=1000, currency="EUR", amount_sek=11500)
    candidates = await customer(session, bank, EUR_INVOICE_WITH_RATE, 1000, "2026-05-10")
    assert [bank.name(c["id"]) for c in candidates] == ["tx-eur-1000"]

  async def test_eur_invoice_with_no_stored_rate_kronor_rows_are_excluded_not_compared_raw(self, session: AsyncSession, bank: Bank) -> None:
    await bank.row("tx-sek-1000", amount=1000, currency="SEK")
    # An unevaluated candidate set is not a clean "no duplicate": the blind spot must be visible.
    with capture_logs() as logs:
      async with sweeps(session) as seen:
        candidates = await customer(session, bank, EUR_INVOICE_NO_RATE, 1000, "2026-05-10")
    # No SEK sweep can be planned without a rate: only the EUR sweep runs.
    assert len(seen) == 1
    name_sweep(seen[0], EUR_ROWS, "acme")
    assert candidates == []
    assert warnings(logs)
    assert "invoice_missing_sek_value" in repr(warnings(logs))

  async def test_sek_invoice_no_cross_currency_warning_is_logged(self, session: AsyncSession, bank: Bank) -> None:
    with capture_logs() as logs:
      await customer(session, bank, SEK_INVOICE, 12500, "2026-05-10")
    assert warnings(logs) == []

  async def test_runs_the_aggregate_sweep_for_a_nameless_sek_invoice_a_bankgirot_row_names_nobody_anyway(self, session: AsyncSession, bank: Bank) -> None:
    await bank.row("tx-bg", date_="2026-07-31", amount=88250, description="BGGIRERING 03447786", merchant_name=None)
    await bank.open_invoice("064", remaining=25750, due="2026-07-31")
    async with sweeps(session) as seen:
      candidates = await customer(
        session, bank, {**SEK_INVOICE, "invoice_number": "063", "customer_name": None, "total": 62500, "total_sek": 62500}, 62500, "2026-07-31"
      )
    # No name sweep at all: straight to the two aggregate queries.
    assert [s.table for s in seen] == ["transactions", "invoices"]
    assert bound(seen[0], "payment") == 62500
    assert [c["match_reason"] for c in candidates] == ["aggregate_exact"]

  async def test_skips_the_name_sweep_when_the_invoice_has_no_customer_name_only_the_aggregate_row_sweep_runs(self, session: AsyncSession, bank: Bank) -> None:
    async with sweeps(session) as seen:
      candidates = await customer(session, bank, {**SEK_INVOICE, "customer_name": None}, 12500, "2026-05-10")
    assert candidates == []
    # No name probe without a name; the aggregate row sweep found nothing and stopped.
    assert len(seen) == 1
    assert "ILIKE" not in seen[0].sql

  async def test_treats_a_name_with_no_usable_token_ab_like_no_name_aggregate_sweep_only(self, session: AsyncSession, bank: Bank) -> None:
    async with sweeps(session) as seen:
      await customer(session, bank, {**SEK_INVOICE, "customer_name": "AB"}, 12500, "2026-05-10")
    assert len(seen) == 1
    assert "ILIKE" not in seen[0].sql


INVOICE_063: dict[str, Any] = {**SEK_INVOICE, "invoice_number": "063", "customer_name": "Twelve Football AB", "total": 62500, "total_sek": 62500}


class TestBankgirotAggregateRows:
  async def aggregate_row(self, bank: Bank, **over: Any) -> str:
    return await bank.row("tx-bg", **{"date_": "2026-07-31", "amount": 88250, "description": "BGGIRERING 03447786", "merchant_name": None, **over})

  async def test_offers_the_aggregate_row_whose_excess_is_exactly_another_open_invoice(self, session: AsyncSession, bank: Bank) -> None:
    # The name sweep finds nothing ("BGGIRERING" carries no payer), then the aggregate sweep: 88 250 - 62 500 = 25 750
    # = invoice 064's remaining.
    await self.aggregate_row(bank)
    await bank.open_invoice("063", remaining=62500, due="2026-07-31")
    await bank.open_invoice("064", remaining=25750, due="2026-07-31")
    await bank.open_invoice("065", remaining=25750, due="2026-09-30")
    await bank.open_invoice("070", remaining=999, due="2026-08-15")

    async with sweeps(session) as seen:
      candidates = await customer(session, bank, INVOICE_063, 62500, "2026-07-31")

    assert [s.table for s in seen] == ["transactions", "transactions", "invoices"]
    # Rows larger than the payment, unbooked, kronor, on the payment day ± 7.
    rows = seen[1]
    assert bound(rows, "payment") == 62500
    assert "journal_entry_id IS NULL" in rows.sql
    assert SEK_ROWS in rows.sql and "ILIKE" not in rows.sql
    assert (rows.params["dlo"], rows.params["dhi"]) == ("2026-07-24", "2026-08-07")
    # Other open invoices only: this one is excluded by number.
    others = seen[2]
    assert others.params["n"] == "063" and "invoice_number <> :n" in others.sql
    assert "status IN ('sent', 'overdue', 'partially_paid')" in others.sql

    assert len(candidates) == 1
    assert {k: candidates[0][k] for k in ("amount", "match_reason", "match_confidence", "journal_entry_id")} == {
      "amount": 88250,
      "match_reason": "aggregate_exact",
      "match_confidence": 0.9,
      "journal_entry_id": None,
    }
    assert bank.name(candidates[0]["id"]) == "tx-bg"
    # The invoice due on the row's date wins over the identical one due later.
    assert candidates[0].get("aggregate_invoice_numbers") == ["064"]

  async def test_does_not_run_the_aggregate_sweep_when_a_1_1_candidate_already_exists(self, session: AsyncSession, bank: Bank) -> None:
    await bank.row("tx-1")
    async with sweeps(session) as seen:
      candidates = await customer(session, bank, SEK_INVOICE, 12500, "2026-05-10")
    assert len(seen) == 1
    assert candidates[0]["match_reason"] != "aggregate_exact"

  async def test_stays_silent_when_the_excess_is_not_an_exact_sum_of_other_open_invoices(self, session: AsyncSession, bank: Bank) -> None:
    await self.aggregate_row(bank)
    await bank.open_invoice("099", remaining=25000, due="2026-07-31")
    assert await customer(session, bank, INVOICE_063, 62500, "2026-07-31") == []

  async def test_stops_after_the_row_sweep_when_no_larger_unbooked_row_exists(self, session: AsyncSession, bank: Bank) -> None:
    async with sweeps(session) as seen:
      candidates = await customer(session, bank, INVOICE_063, 62500, "2026-07-31")
    assert len(seen) == 2
    assert candidates == []

  async def test_never_runs_for_a_foreign_currency_invoice(self, session: AsyncSession, bank: Bank) -> None:
    async with sweeps(session) as seen:
      candidates = await customer(session, bank, EUR_INVOICE_WITH_RATE, 1000, "2026-05-10")
    # The two name sweeps (one per currency) and nothing more.
    assert len(seen) == 2
    assert candidates == []


HI3G_INVOICE: dict[str, Any] = {
  "supplier_invoice_number": "4471023987",
  "payment_reference": None,
  "supplier_name": "Hi3G Access AB",
  "currency": "SEK",
  "total": 12500,
  "total_sek": 12500,
  "exchange_rate": None,
}


async def supplier(session: AsyncSession, bank: Bank, invoice: dict[str, Any] = HI3G_INVOICE, amount: Any = 12500) -> list[Any]:
  return list(
    await find_duplicate_payment_candidates_for_supplier_invoice(
      session, company_id=bank.company, invoice=invoice, payment_amount=amount, payment_date="2026-09-01"
    )
  )


class TestFindDuplicatePaymentCandidatesForSupplierInvoice:
  async def outbound_row(self, bank: Bank, name: str = "tx-out", **over: Any) -> str:
    """The TS's outboundRow(), dated inside the sweep's window around 2026-09-01."""
    return await bank.row(name, **{"amount": -12500, "description": "HI3G", "merchant_name": None, "date_": "2026-09-01", **over})

  async def test_the_2026_09_04_case_hi3g_in_the_description_merchant_name_empty_is_flagged(self, session: AsyncSession, bank: Bank) -> None:
    await self.outbound_row(bank)
    async with sweeps(session) as seen:
      candidates = await supplier(session, bank)

    # Outbound, unlinked business rows, kronor-banded around -12 500 ± 2 %, probed on the first distinctive token.
    assert len(seen) == 1
    q = seen[0]
    assert "amount < 0 AND amount >= -CAST(:hi AS numeric) AND amount <= -CAST(:lo AS numeric)" in q.sql
    assert (-bound(q, "hi"), -bound(q, "lo")) == (-12750, -12250)
    assert (q.params["dlo"], q.params["dhi"]) == ("2026-07-03", "2026-10-31")
    assert "supplier_invoice_id IS NULL" in q.sql
    assert "invoice_id IS NULL" in q.sql
    assert "is_business = true" in q.sql
    name_sweep(q, SEK_ROWS, "hi3g")

    assert len(candidates) == 1
    assert bank.name(candidates[0]["id"]) == "tx-out"
    assert candidates[0]["amount"] == -12500
    assert candidates[0]["match_reason"] == "name_amount_fuzzy"
    assert candidates[0]["journal_entry_id"] is None

  async def test_a_merchant_name_hit_scores_the_same_as_a_description_hit(self, session: AsyncSession, bank: Bank) -> None:
    await self.outbound_row(bank, description="Kortköp", merchant_name="HI3G ACCESS")
    assert [c["match_reason"] for c in await supplier(session, bank)] == ["name_amount_fuzzy"]

  async def test_no_hit_an_empty_sweep_yields_no_candidates_and_no_second_query_no_aggregate_sweep_on_the_supplier_side(
    self, session: AsyncSession, bank: Bank
  ) -> None:
    async with sweeps(session) as seen:
      assert await supplier(session, bank) == []
    assert len(seen) == 1

  async def test_amount_mismatch_a_row_outside_the_band_is_dropped(self, session: AsyncSession, bank: Bank) -> None:
    await self.outbound_row(bank, amount=-9000)
    assert await supplier(session, bank) == []

  async def test_a_row_booked_straight_as_an_expense_from_the_bank_side_is_already_booked_with_its_verifikat_ranked_first(
    self, session: AsyncSession, bank: Bank
  ) -> None:
    # A61 in the case: the July bill booked from the bank row (Dr 6212 / Cr 1930), then the invoice registered AND
    # marked paid on top of it.
    await self.outbound_row(bank, "tx-unlinked", date_="2026-09-02")
    await self.outbound_row(bank, "tx-a61", date_="2026-08-28", journal_entry="je-a61")
    candidates = await supplier(session, bank)
    assert [(bank.name(c["id"]), c["match_reason"], c["journal_entry_id"]) for c in candidates] == [
      ("tx-a61", "already_booked", bank.ids["je-a61"]),
      ("tx-unlinked", "name_amount_fuzzy", None),
    ]
    assert candidates[0]["match_confidence"] == 0.85

  async def test_the_payment_reference_typed_into_the_bank_transfer_is_an_exact_ocr_match(self, session: AsyncSession, bank: Bank) -> None:
    # The TS stub served the row whatever its text; the real sweep needs the name hit, carried by merchant_name.
    await self.outbound_row(bank, description="Betalning", merchant_name="HI3G", reference="1234 5678 90")
    candidates = await supplier(session, bank, {**HI3G_INVOICE, "payment_reference": "1234567890"})
    assert [c["match_reason"] for c in candidates] == ["ocr_exact"]

  async def test_a_short_supplier_invoice_number_is_not_an_ocr_7_does_not_turn_every_reference_with_a_7_into_an_exact_match(
    self, session: AsyncSession, bank: Bank
  ) -> None:
    await self.outbound_row(bank, description="HI3G", reference="7")
    candidates = await supplier(session, bank, {**HI3G_INVOICE, "supplier_invoice_number": "7"})
    assert [c["match_reason"] for c in candidates] == ["name_amount_fuzzy"]

  async def test_missing_supplier_name_no_query_empty_result_and_the_skipped_guard_is_logged(self, session: AsyncSession, bank: Bank) -> None:
    with capture_logs() as logs:
      async with sweeps(session) as seen:
        assert await supplier(session, bank, {**HI3G_INVOICE, "supplier_name": None}) == []
    assert len(seen) == 0
    assert "missing_supplier_name" in repr(warnings(logs))

  async def test_a_name_with_no_usable_token_ab_skips_the_sweep_the_same_way(self, session: AsyncSession, bank: Bank) -> None:
    with capture_logs() as logs:
      async with sweeps(session) as seen:
        assert await supplier(session, bank, {**HI3G_INVOICE, "supplier_name": "AB"}) == []
    assert len(seen) == 0
    assert "unusable_supplier_name" in repr(warnings(logs))

  async def test_eur_invoice_with_a_rate_eur_rows_banded_in_eur_kronor_rows_in_kronor_both_outbound(self, session: AsyncSession, bank: Bank) -> None:
    await self.outbound_row(bank, amount=-11500)
    async with sweeps(session) as seen:
      candidates = await supplier(session, bank, {**HI3G_INVOICE, "currency": "EUR", "total": 1000, "total_sek": 11500, "exchange_rate": 11.5}, 1000)
    assert len(seen) == 2
    name_sweep(seen[0], EUR_ROWS, "hi3g")
    assert (-bound(seen[0], "hi"), -bound(seen[0], "lo")) == (-1020, -980)
    name_sweep(seen[1], SEK_ROWS, "hi3g")
    assert (-bound(seen[1], "hi"), -bound(seen[1], "lo")) == (-11730, -11270)
    assert [bank.name(c["id"]) for c in candidates] == ["tx-out"]


# ── duplicate-payment-sweep-params.test.ts: the query on the wire ──

COMPANY_WIRE = "11111111-1111-4111-8111-111111111111"


class TestSweepQueryOnTheWire:
  async def test_supplier_side_sek_invoice_one_request_exactly_one_predicate_carrying_currency_and_name_probe(self, session: AsyncSession) -> None:
    async with sweeps(session) as seen:
      await find_duplicate_payment_candidates_for_supplier_invoice(
        session,
        company_id=COMPANY_WIRE,
        invoice={**HI3G_INVOICE, "payment_reference": None},
        payment_amount=12500,
        payment_date="2026-09-01",
      )
    assert len(seen) == 1
    q = seen[0]
    assert q.table == "transactions"
    # ONE currency-and-name expression.
    assert q.sql.count("ILIKE :needle") == 2 and q.sql.count(SEK_ROWS) == 1
    name_sweep(q, SEK_ROWS, "hi3g")
    # The band and the direction are ordinary ANDed filters on the same statement.
    assert "amount < 0 AND amount >= -CAST(:hi AS numeric) AND amount <= -CAST(:lo AS numeric)" in q.sql
    assert (-bound(q, "hi"), -bound(q, "lo")) == (-12750, -12250)
    assert "is_business = true" in q.sql
    assert "supplier_invoice_id IS NULL" in q.sql and "invoice_id IS NULL" in q.sql
    assert q.params["c"] == COMPANY_WIRE

  async def test_customer_side_eur_invoice_with_a_rate_two_requests_eur_sek_each_with_exactly_one_predicate(self, session: AsyncSession) -> None:
    async with sweeps(session) as seen:
      await find_duplicate_payment_candidates_for_invoice(
        session,
        company_id=COMPANY_WIRE,
        invoice={**EUR_INVOICE_WITH_RATE, "invoice_number": "2026-0042", "customer_name": "Hi3G Access AB"},
        payment_amount=1000,
        payment_date="2026-09-01",
      )
    # No aggregate sweep for a foreign-currency invoice: the two currency sweeps are the whole conversation.
    assert len(seen) == 2
    name_sweep(seen[0], EUR_ROWS, "hi3g")
    assert "amount > 0 AND amount >= :lo AND amount <= :hi" in seen[0].sql
    assert (bound(seen[0], "lo"), bound(seen[0], "hi")) == (980, 1020)
    name_sweep(seen[1], SEK_ROWS, "hi3g")
    assert (bound(seen[1], "lo"), bound(seen[1], "hi")) == (11270, 11730)

  async def test_never_sends_the_needle_with_like_or_dsl_metacharacters_whatever_the_counterparty_is_called(self, session: AsyncSession) -> None:
    async with sweeps(session) as seen:
      await find_duplicate_payment_candidates_for_supplier_invoice(
        session,
        company_id=COMPANY_WIRE,
        invoice={
          "supplier_invoice_number": None,
          "supplier_name": "Acme,fake.eq.true 50%_Off (AB)",
          "currency": "SEK",
          "total": 100,
          "total_sek": 100,
          "exchange_rate": None,
        },
        payment_amount=100,
        payment_date="2026-09-01",
      )
    assert len(seen) == 1
    name_sweep(seen[0], SEK_ROWS, "acmefakeeqtrue")


# ── duplicate-payment-candidates.tool.test.ts: the sweeps against the real database ──


class TestSweepAgainstTheDatabase:
  """Three outbound and three inbound rows of the same shape per currency: right currency + name hit (the only row a
  sweep may return), wrong currency + name hit (its amount_sek equals the payment, so only the SQL currency clause
  keeps it out), right currency + no name hit. The rows the statement returned are the candidates' ids: the per-row
  re-check would let the wrong-currency row through."""

  @pytest_asyncio.fixture
  async def seeded(self, bank: Bank) -> Bank:
    async def row(name: str, amount: int, currency: str, amount_sek: int | None, description: str, merchant_name: str | None) -> None:
      await bank.row(name, date_="2026-09-01", amount=amount, currency=currency, amount_sek=amount_sek, description=description, merchant_name=merchant_name)

    await row("outSekHit", -12500, "SEK", None, "HI3G", None)
    await row("outEurHitWrongCurrency", -12500, "EUR", -12500, "HI3G", None)
    await row("outSekMiss", -12500, "SEK", None, "Telia", "TELIA")
    await row("outEurHit", -1000, "EUR", -11500, "HI3G", None)
    await row("outSekHitWrongCurrencyForEur", -1000, "SEK", None, "HI3G", None)
    await row("outEurMiss", -1000, "EUR", -11500, "Telia", None)
    await row("inSekHit", 12500, "SEK", None, "HI3G", None)
    await row("inEurHitWrongCurrency", 12500, "EUR", 12500, "HI3G", None)
    await row("inSekMiss", 12500, "SEK", None, "Telia", "TELIA")
    await row("inEurHit", 1000, "EUR", 11500, "HI3G", None)
    await row("inSekHitWrongCurrencyForEur", 1000, "SEK", None, "HI3G", None)
    await row("inEurMiss", 1000, "EUR", 11500, "Telia", None)
    return bank

  async def test_supplier_side_sek_invoice_only_the_kronor_row_with_the_name_hit(self, session: AsyncSession, seeded: Bank) -> None:
    async with sweeps(session) as seen:
      candidates = await supplier(session, seeded)
    assert [seeded.name(c["id"]) for c in candidates] == ["outSekHit"]
    assert candidates[0]["match_reason"] == "name_amount_fuzzy"
    assert len(seen) == 1

  async def test_supplier_side_eur_invoice_with_a_rate_the_eur_sweep_returns_only_the_eur_name_hit(self, session: AsyncSession, seeded: Bank) -> None:
    async with sweeps(session) as seen:
      candidates = await supplier(session, seeded, {**HI3G_INVOICE, "currency": "EUR", "total": 1000, "total_sek": 11500, "exchange_rate": 11.5}, 1000)
    assert [seeded.name(c["id"]) for c in candidates] == ["outEurHit"]
    assert len(seen) == 2
    assert EUR_ROWS in seen[0].sql and SEK_ROWS in seen[1].sql

  async def test_customer_side_sek_invoice_only_the_kronor_row_with_the_name_hit(self, session: AsyncSession, seeded: Bank) -> None:
    async with sweeps(session) as seen:
      candidates = await customer(session, seeded, {**SEK_INVOICE, "customer_name": "Hi3G Access AB"}, 12500, "2026-09-01")
    assert [seeded.name(c["id"]) for c in candidates] == ["inSekHit"]
    # One name sweep; a hit means the aggregate sweep never runs.
    assert len(seen) == 1

  async def test_customer_side_eur_invoice_with_a_rate_the_eur_sweep_returns_only_the_eur_name_hit(self, session: AsyncSession, seeded: Bank) -> None:
    async with sweeps(session) as seen:
      candidates = await customer(session, seeded, {**EUR_INVOICE_WITH_RATE, "customer_name": "Hi3G Access AB"}, 1000, "2026-09-01")
    assert [seeded.name(c["id"]) for c in candidates] == ["inEurHit"]
    assert len(seen) == 2
