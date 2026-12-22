"""The customer-invoice verifikat of api.bookkeeping.invoice_entries committed through the real engine (bookkeeping.api.06):
the registration (with a ROT split), the credit note and the kontantmetoden payment with öresavrundning post, number
and balance under the database's triggers, as the mocked TS cases in test_invoice_entries.py cannot show.
"""

from typing import Any
from uuid import uuid4

import pytest
from api.bookkeeping import invoice_entries
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.bookkeeping.invoice_fakes import fake_invoice_owner_stubs, make_item
from api.tests.fixtures.pg import Seeded, scalar, seed_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_invoice_owner_stubs(monkeypatch)


async def seeded(session: AsyncSession) -> Seeded:
  s = await seed_company(session)
  await insert_accounts(session, s.company_id, s.user_id, "1510", "1513", "1930", "2611", "2621", "3001", "3002", "3740")
  return s


def invoice(**overrides: Any) -> dict[str, Any]:
  return {
    "id": str(uuid4()),
    "invoice_number": "1001",
    "invoice_date": "2026-03-01",
    "currency": "SEK",
    "exchange_rate": None,
    "subtotal": 10000,
    "vat_amount": 2500,
    "total": 12500,
    "vat_treatment": "standard_25",
    "items": [make_item(quantity=1, unit_price=10000, line_total=10000, vat_rate=25, vat_amount=2500)],
    **overrides,
  }


def lines_of(entry: dict[str, Any]) -> list[tuple[str, float, float]]:
  return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in entry["lines"]]


async def test_a_rot_registration_posts_balanced_with_a_voucher_number(session: AsyncSession) -> None:
  s = await seeded(session)
  inv = invoice(items=[make_item(quantity=1, unit_price=10000, line_total=10000, vat_rate=25, vat_amount=2500, deduction_type="rot")])
  entry = await invoice_entries.create_invoice_journal_entry(session, s.company_id, s.user_id, inv, "aktiebolag", "Kund AB")
  assert entry is not None
  assert entry["status"] == "posted" and entry["voucher_number"] > 0
  assert (entry["source_type"], entry["description"]) == ("invoice_created", "Kundfaktura 1001, Kund AB")
  assert sorted(lines_of(entry)) == [("1510", 8750, 0), ("1513", 3750, 0), ("2611", 0, 2500), ("3001", 0, 10000)]


async def test_a_mixed_rate_credit_note_posts_reversed_and_names_the_original(session: AsyncSession) -> None:
  s = await seeded(session)
  credit_note = invoice(
    invoice_number="KR-1",
    subtotal=-1000,
    vat_amount=-198,
    total=-1198,
    items=[
      make_item(quantity=-1, unit_price=600, line_total=-600, vat_rate=25, vat_amount=-150),
      make_item(id="item-2", quantity=-1, unit_price=400, line_total=-400, vat_rate=12, vat_amount=-48),
    ],
  )
  entry = await invoice_entries.create_credit_note_journal_entry(session, s.company_id, s.user_id, credit_note, "aktiebolag", None, "A-42")
  assert entry is not None and entry["status"] == "posted"
  assert entry["source_type"] == "credit_note"
  assert entry["description"] == "Kreditfaktura KR-1 (avser verifikation A-42)"
  assert sorted(lines_of(entry)) == [("1510", 0, 1198), ("2611", 150, 0), ("2621", 48, 0), ("3001", 600, 0), ("3002", 400, 0)]
  assert {line["line_description"] for line in entry["lines"] if line["account_number"] in ("3001", "2611")} == {"Kreditfaktura KR-1 (avser A-42)"}


async def test_a_cash_payment_matched_to_a_whole_krona_bank_row_books_the_ore_on_3740(session: AsyncSession) -> None:
  s = await seeded(session)
  inv = invoice(subtotal=987.65, vat_amount=246.91, total=1234.56, items=[make_item(unit_price=987.65, line_total=987.65, vat_rate=25, vat_amount=246.91)])
  tx_id = await scalar(
    session,
    """INSERT INTO transactions (company_id, user_id, currency, amount, date, description, is_ignored, category)
       VALUES (:c, :u, 'SEK', 1235, '2026-03-20', 'Inbetalning', false, 'uncategorized') RETURNING id""",
    c=s.company_id,
    u=s.user_id,
  )
  tx = {"id": str(tx_id), "cash_account_id": None, "date": "2026-03-20", "amount": 1235, "currency": "SEK"}
  entry = await invoice_entries.create_invoice_cash_entry(session, s.company_id, s.user_id, inv, "2026-03-20", "aktiebolag", None, "1930", tx)
  assert entry is not None and entry["status"] == "posted"
  assert entry["source_type"] == "invoice_cash_payment"
  assert sorted(lines_of(entry)) == [("1930", 1235, 0), ("2611", 0, 246.91), ("3001", 0, 987.65), ("3740", 0, 0.44)]


async def test_no_open_period_answers_none(session: AsyncSession) -> None:
  s = await seeded(session)
  assert await invoice_entries.create_invoice_journal_entry(session, s.company_id, s.user_id, invoice(invoice_date="2031-01-01")) is None
  assert await invoice_entries.create_invoice_cash_entry(session, s.company_id, s.user_id, invoice(), "2031-01-01", "enskild_firma", None, "1930") is None
  assert await invoice_entries.create_credit_note_journal_entry(session, s.company_id, s.user_id, invoice(invoice_date="2031-01-01")) is None
