"""Ports of src/lib/invoices/__tests__/invoice-matching-batch.test.ts (3 cases) and invoice-matching-large-pool.test.ts
(6 cases): one load_invoice_match_pool() per batch of bank rows, then the pure match_invoice_candidates() per row.

The TS served its fixtures from an in-memory Supabase; here they are rows of the company and the loader runs its own SQL.
Accounted read invoice_payments in slices of 100 ids, each paged, because the ids travelled in a GET query string; one
SELECT takes them all here, so the slice cases keep their fixtures and answers and the request counts become one read."""

from copy import deepcopy
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices.invoice_matching import InvoiceMatchResult, best_invoice_match, load_invoice_match_pool, match_invoice_candidates
from api.models.user import User
from api.payment_files import service as luhn
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.ingest_world import statements
from api.tests.banking.session_sharing_world import failing_reads
from api.tests.fixtures.pg import insert_company
from api.tests.invoicing.conftest import insert_customer, insert_invoice
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def fixture_id(number: int) -> UUID:
  """inv-NN: the pool is ordered by id, so the ids sort as the TS's names did."""
  return UUID(int=number)


def name_of(invoice_id: Any) -> str:
  return f"inv-{UUID(str(invoice_id)).int:02d}"


async def add_payment(session: AsyncSession, company: UUID, user: User, invoice_id: UUID, entry: UUID | None) -> None:
  await session.execute(
    text(
      "INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, journal_entry_id) VALUES (:u, :c, :i, '2026-05-10', 100, :je)"
    ),
    {"u": user.id, "c": company, "i": invoice_id, "je": entry},
  )


@pytest_asyncio.fixture
async def cash_account(session: AsyncSession, company: UUID) -> str:
  cash_id = uuid4()
  await session.execute(
    text("""INSERT INTO cash_accounts (id, company_id, ledger_account, currency, source, enabled, is_primary)
            VALUES (:id, :c, '1931', 'SEK', 'manual', true, false)"""),
    {"id": cash_id, "c": company},
  )
  return str(cash_id)


@pytest_asyncio.fixture
async def open_invoices(session: AsyncSession, company: UUID, user: User, cash_account: str) -> None:
  nordviken = await insert_customer(session, company, user.id, "Nordviken Bygg AB")
  fjallstugan = await insert_customer(session, company, user.id, "Fjällstugan Konsult AB")
  hamnkrogen = await insert_customer(session, company, user.id, "Hamnkrogen AB")

  async def add(number: int, total: Any, remaining: Any, *, status: str = "sent", customer: UUID | None = None, owner: UUID = company, **columns: Any) -> None:
    columns.setdefault("id", fixture_id(number))
    columns.setdefault("invoice_number", str(1000 + number))
    await insert_invoice(
      session, owner, user.id, status=status, customer_id=customer, total=Decimal(total), remaining_amount=Decimal(remaining), **columns
    )

  # Three open invoices for the same amount: the tie-breaking cases.
  await add(1, 12500, 12500, customer=nordviken)
  await add(2, 12500, 12500, customer=fjallstugan, payment_cash_account_id=cash_account)
  await add(3, 12500, 12500, status="overdue", customer=hamnkrogen)
  # Partially paid: matched on what is left.
  await add(4, 20000, 7500, status="partially_paid", customer=nordviken)
  # Covered by a live credit note, and the credit note itself: never offered.
  await add(5, 8000, 8000, customer=fjallstugan)
  await add(6, -8000, -8000, credited_invoice_id=fixture_id(5), customer=fjallstugan)
  # Credit notes that do not count: cancelled, and one still being created.
  await add(7, 5000, 5000, customer=hamnkrogen)
  await add(71, -5000, -5000, status="cancelled", credited_invoice_id=fixture_id(7), customer=hamnkrogen, creation_complete=True)
  await add(72, -5000, -5000, status="draft", credited_invoice_id=fixture_id(7), customer=hamnkrogen, creation_complete=False)
  # Status leak: still 'sent' but its payment voucher exists.
  await add(8, 3000, 3000, customer=nordviken)
  # EUR with a stored SEK conversion, and EUR without one.
  await add(9, 1000, 1000, currency="EUR", total_sek=Decimal(11500), exchange_rate=Decimal("11.5"), customer=fjallstugan)
  await add(10, 2000, 2000, currency="EUR", total_sek=None, exchange_rate=None, customer=fjallstugan)
  # Legacy NULL currency means SEK.
  await add(11, 4000, 4000, status="overdue", currency=None, total_sek=Decimal(0))
  # Not receivables or not open: never offered.
  await add(12, 12500, 12500, document_type="quote")
  await add(13, 12500, 0, status="paid")
  await add(14, 12500, 12500, status="draft")
  # Fuzzy amount target.
  await add(15, 4950, 4950, customer=hamnkrogen)
  # Partially paid with an earlier payment voucher: still takes payments.
  await add(16, 10000, 2500, status="partially_paid", customer=nordviken)
  # Another company's invoice, and an imported credit note with no link to its original: never offered.
  await add(17, 12500, 12500, owner=await insert_company(session, user.id))
  await add(18, -12500, -12500)

  await add_payment(session, company, user, fixture_id(8), await posted_entry(session, company, user))
  await add_payment(session, company, user, fixture_id(1), None)
  await add_payment(session, company, user, fixture_id(16), await posted_entry(session, company, user))


def bank_row(row_id: str, **overrides: Any) -> dict[str, Any]:
  return {
    "id": row_id,
    "description": "Insättning",
    "merchant_name": None,
    "reference": None,
    "currency": "SEK",
    "cash_account_id": None,
    **overrides,
  }


def batch(cash_account: str) -> list[dict[str, Any]]:
  return [
    bank_row("t-01", amount=12500, reference="1001"),
    bank_row("t-02", amount=12500, reference=luhn.generate_ocr_reference("1002")),
    bank_row("t-03", amount=12500, cash_account_id=cash_account),
    bank_row("t-04", amount=12500, description="Betalning Hamnkrogen"),
    bank_row("t-05", amount=7500, description="Nordviken delbetalning"),
    bank_row("t-06", amount=6000, description=f"Faktura {luhn.generate_ocr_reference('1007')}"),
    bank_row("t-07", amount=8000, description="Fjällstugan", reference="1005"),
    bank_row("t-08", amount=3000, description="Nordviken"),
    bank_row("t-09", amount=11500),
    bank_row("t-10", amount=1000, currency="EUR"),
    bank_row("t-11", amount=4000),
    bank_row("t-12", amount=4960, description="Hamnkrogen AB"),
    bank_row("t-13", amount=-12500, reference="1001"),
    bank_row("t-14", amount=2500),
    bank_row("t-15", amount=5000, description="Faktura 1007 Hamnkrogen"),
    bank_row("t-16", amount=777),
  ]


EXACT_12500 = "Exakt belopp (12500 SEK)"
UNCONVERTED = ["inv-10"]

# What a caller acts on: invoice, score, reason, in order, plus the FX exclusions.
EXPECTED: dict[str, tuple[list[tuple[str, float, str]], list[str]]] = {
  "t-01": ([("inv-01", 0.99, "OCR-referens matchar fakturanummer 1001")], []),
  "t-02": ([("inv-02", 0.99, "OCR-referens matchar fakturanummer 1002")], []),
  "t-03": ([("inv-02", 0.8, EXACT_12500), ("inv-01", 0.8, EXACT_12500), ("inv-03", 0.8, EXACT_12500)], UNCONVERTED),
  "t-04": ([("inv-03", 0.95, f"{EXACT_12500} och kundnamn matchar"), ("inv-01", 0.8, EXACT_12500), ("inv-02", 0.8, EXACT_12500)], UNCONVERTED),
  "t-05": ([("inv-04", 0.95, "Exakt belopp (7500 SEK) och kundnamn matchar")], UNCONVERTED),
  "t-06": ([("inv-07", 0.85, "OCR-referens för faktura 1007 förekommer i banktexten")], UNCONVERTED),
  "t-07": ([], UNCONVERTED),
  "t-08": ([], UNCONVERTED),
  "t-09": ([("inv-09", 0.8, "Exakt belopp (11500 EUR)")], UNCONVERTED),
  "t-10": ([("inv-09", 0.8, "Exakt belopp (1000 EUR)")], []),
  "t-11": ([("inv-11", 0.8, "Exakt belopp (4000 null)")], UNCONVERTED),
  # Two fuzzy candidates of the same customer at the same score: id order.
  "t-12": (
    [("inv-07", 0.7, "Belopp nära (±1%) och kundnamn matchar"), ("inv-15", 0.7, "Belopp nära (±1%) och kundnamn matchar")],
    UNCONVERTED,
  ),
  "t-13": ([], []),
  "t-14": ([("inv-16", 0.8, "Exakt belopp (2500 SEK)")], UNCONVERTED),
  "t-15": ([("inv-07", 0.95, "Exakt belopp (5000 SEK) och kundnamn matchar")], UNCONVERTED),
  "t-16": ([], UNCONVERTED),
}


def summarize(result: InvoiceMatchResult) -> tuple[list[tuple[str, float, str]], list[str]]:
  return (
    [(name_of(m["invoice"]["id"]), m["confidence"], m["matchReason"]) for m in result["matches"]],
    [name_of(e["invoiceId"]) for e in result["unconvertedFxInvoices"]],
  )


def pool_reads(seen: list[str], table: str) -> int:
  return sum(f"FROM {table}" in statement for statement in seen)


@pytest.mark.usefixtures("open_invoices")
class TestBatchInvoiceMatching:
  async def test_gives_every_row_of_the_batch_its_answer(self, session: AsyncSession, company: UUID, cash_account: str) -> None:
    pool = await load_invoice_match_pool(session, company)
    before = deepcopy(pool)

    for tx in batch(cash_account):
      matches, unconverted = EXPECTED[tx["id"]]
      result = match_invoice_candidates(tx, pool)
      assert summarize(result) == (matches, unconverted), tx["id"]
      assert result["unconvertedFxCount"] == len(unconverted), tx["id"]

      for threshold in (0.8, 0.5, 0.9):
        best = best_invoice_match(tx, pool, threshold)
        wanted = matches[0][0] if matches and matches[0][1] >= threshold else None
        assert (name_of(best["invoice"]["id"]) if best else None) == wanted, f"{tx['id']} @ {threshold}"
      assert best_invoice_match(tx, pool) == best_invoice_match(tx, pool, 0.8)

    # Scoring is pure: the pool every row shares comes out as it went in.
    assert pool == before

  async def test_reads_invoices_and_payment_vouchers_once_per_batch(self, session: AsyncSession, company: UUID, cash_account: str) -> None:
    async with statements(session) as seen:
      pool = await load_invoice_match_pool(session, company)
      for tx in batch(cash_account):
        match_invoice_candidates(tx, pool)
    assert pool_reads(seen, "invoices i") == 1
    assert pool_reads(seen, "invoice_payments") == 1

  async def test_answers_the_pool_in_a_stable_id_order(self, session: AsyncSession, company: UUID) -> None:
    pool = await load_invoice_match_pool(session, company)
    assert [name_of(inv["id"]) for inv in pool["invoices"]] == [
      "inv-01",
      "inv-02",
      "inv-03",
      "inv-04",
      "inv-07",
      "inv-09",
      "inv-10",
      "inv-11",
      "inv-15",
      "inv-16",
    ]


async def many_open_invoices(session: AsyncSession, company: UUID, user: User, count: int, status: str = "sent") -> None:
  """`count` open invoices inv-01.. of one customer."""
  customer = await insert_customer(session, company, user.id, "Nordviken Bygg AB")
  await session.execute(
    text("""
      INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, currency,
                            subtotal, vat_amount, total, remaining_amount, vat_rate, vat_treatment)
      SELECT lpad(to_hex(n), 32, '0')::uuid, :u, :c, :cu, (10000 + n)::text, '2026-05-01', '2026-05-31', :s, 'SEK',
             1000, 250, 1250, 1250, 25, 'standard_25'
        FROM generate_series(1, CAST(:n AS integer)) AS n
    """),
    {"u": user.id, "c": company, "cu": customer, "s": status, "n": count},
  )


class TestACompanyWithManyOpenInvoices:
  async def test_sees_the_payment_voucher_of_one_of_900_open_invoices(self, session: AsyncSession, company: UUID, user: User) -> None:
    await many_open_invoices(session, company, user, 900)
    await add_payment(session, company, user, fixture_id(850), await posted_entry(session, company, user))
    async with statements(session) as seen:
      pool = await load_invoice_match_pool(session, company)
    ids = {UUID(str(inv["id"])) for inv in pool["invoices"]}
    assert len(ids) == 899
    assert fixture_id(850) not in ids
    assert pool_reads(seen, "invoice_payments") == 1

  async def test_reads_no_payment_vouchers_when_no_invoice_is_sent_or_overdue(self, session: AsyncSession, company: UUID, user: User) -> None:
    await many_open_invoices(session, company, user, 3, "partially_paid")
    async with statements(session) as seen:
      pool = await load_invoice_match_pool(session, company)
    assert len(pool["invoices"]) == 3
    assert pool_reads(seen, "invoice_payments") == 0

  async def test_reads_a_hundred_invoices_vouchers_in_one_read(self, session: AsyncSession, company: UUID, user: User) -> None:
    await many_open_invoices(session, company, user, 100)
    async with statements(session) as seen:
      pool = await load_invoice_match_pool(session, company)
    assert len(pool["invoices"]) == 100
    assert pool_reads(seen, "invoice_payments") == 1

  async def test_sees_the_voucher_of_the_hundred_and_first_invoice(self, session: AsyncSession, company: UUID, user: User) -> None:
    await many_open_invoices(session, company, user, 101)
    await add_payment(session, company, user, fixture_id(101), await posted_entry(session, company, user))
    pool = await load_invoice_match_pool(session, company)
    assert len(pool["invoices"]) == 100
    assert fixture_id(101) not in {UUID(str(inv["id"])) for inv in pool["invoices"]}

  async def test_a_voucher_behind_a_thousand_others_still_counts(self, session: AsyncSession, company: UUID, user: User) -> None:
    await many_open_invoices(session, company, user, 100)
    entry = await posted_entry(session, company, user)
    # One verifikat pays an invoice once (idx_invoice_payments_je_inv_unique), so each payment has its own draft.
    await session.execute(
      text("""
        WITH drafts AS (
          INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status)
          SELECT lpad(to_hex(n), 32, '0')::uuid, user_id, company_id, fiscal_period_id, 0, voucher_series, entry_date, description, source_type, 'draft'
            FROM journal_entries, generate_series(1, 1000) AS n WHERE id = :je
          RETURNING id
        )
        INSERT INTO invoice_payments (id, user_id, company_id, invoice_id, payment_date, amount, journal_entry_id)
        SELECT id, :u, :c, :i, '2026-05-10', 1, id FROM drafts
      """),
      {"u": user.id, "c": company, "i": fixture_id(1), "je": entry},
    )
    await add_payment(session, company, user, fixture_id(100), entry)
    ids = {UUID(str(inv["id"])) for inv in (await load_invoice_match_pool(session, company))["invoices"]}
    assert len(ids) == 98
    assert not ids & {fixture_id(1), fixture_id(100)}

  async def test_raises_when_the_vouchers_cannot_be_read(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await many_open_invoices(session, company, user, 250)
    with failing_reads(session, monkeypatch, "invoice_payments") as refused, pytest.raises(DBAPIError):
      await load_invoice_match_pool(session, company)
    assert refused
