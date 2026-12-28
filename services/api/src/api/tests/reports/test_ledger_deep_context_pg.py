"""Port of tests/pg/ledger-deep-context-rpc.pg.test.ts: get_ledger_deep_context, the full-history analysis behind "Vad din agent vet".

Name variants merge into one counterparty with its spend, cadence and dominant account; a supplier's dominant account counts the
kontering only. A foreign row counts at its SEK value (stored, or by the row's rate), and one without any is left out of the total and
counted in unconverted_fx_count.
"""

from datetime import date
from typing import Any

import pytest
import pytest_asyncio
from api.agent.ledger_context import get_ledger_deep_context
from api.tests.fixtures.pg import Seeded, as_user, seed_company
from api.tests.reports.stored_vouchers import Amount, book_bank_row, credit, debit, insert_bank_row, insert_supplier, insert_supplier_invoice
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

EMPTY: dict[str, Any] = {"counterparty_entities": [], "supplier_entities": []}


async def book_merchant(session: AsyncSession, s: Seeded, voucher_number: int, merchant: str, day: date, account: str, amount: Amount, **columns: Any) -> None:
  row = await insert_bank_row(session, s, day, merchant_name=merchant, amount=-int(amount), category="expense_software", **columns)
  await book_bank_row(session, s, row, voucher_number, [debit(account, amount), credit("1930", amount)], entry_date=day)


@pytest_asyncio.fixture
async def ledger(session: AsyncSession) -> Seeded:
  s = await seed_company(session)
  await book_merchant(session, s, 1, "KLARNA AB", date(2026, 4, 1), "5420", 100)
  await book_merchant(session, s, 2, "SWISH KLARNA AB", date(2026, 5, 1), "5420", 100)
  await book_merchant(session, s, 3, "KORTKÖP KLARNA AB 2026-06-01", date(2026, 6, 1), "5420", 100)
  await book_merchant(session, s, 4, "SL", date(2026, 5, 10), "5810", 50)

  invoiced = {"subtotal": 400, "vat_amount": 100, "total": 500, "total_sek": 500}
  telia = await insert_supplier(session, s, "Telia Sverige AB")
  await insert_supplier_invoice(session, s, telia, 1, date(2026, 4, 15), [("6212", 400)], **invoiced)
  await insert_supplier_invoice(session, s, telia, 2, date(2026, 5, 15), [("6212", 400)], **invoiced)
  # The moms, and once an öresavrundning, as rows of their own.
  programvara = await insert_supplier(session, s, "Programvara AB")
  await insert_supplier_invoice(session, s, programvara, 3, date(2026, 4, 20), [("5420", 400), ("2641", 100)], **invoiced)
  await insert_supplier_invoice(session, s, programvara, 4, date(2026, 5, 20), [("5420", 400), ("2641", 100), ("3740", "0.4")], **invoiced)

  # Four single bookings whose order by SEK value differs from their order by raw amount.
  await book_merchant(session, s, 5, "EUROSTORE", date(2026, 6, 10), "5410", 100, currency="EUR", amount_sek=-1250)
  await book_merchant(session, s, 6, "DOLLARDEPOT", date(2026, 6, 11), "5411", 100, currency="USD", exchange_rate=11.5)
  await book_merchant(session, s, 7, "KRONKIOSK", date(2026, 6, 12), "5412", 800)
  await book_merchant(session, s, 8, "YENYARD", date(2026, 6, 13), "5413", 500, currency="EUR")

  rated = await insert_supplier(session, s, "Rated Foreign AB")
  foreign = {"currency": "EUR", "vat_amount": 0}
  await insert_supplier_invoice(session, s, rated, 10, date(2026, 6, 10), [("6230", 100)], subtotal=100, total=100, exchange_rate=11.5, **foreign)
  unrated = await insert_supplier(session, s, "Unrated Foreign AB")
  await insert_supplier_invoice(session, s, unrated, 11, date(2026, 6, 11), [("6231", 500)], subtotal=500, total=500, **foreign)
  return s


async def entity(session: AsyncSession, s: Seeded, section: str, name: str) -> dict[str, Any]:
  deep = await get_ledger_deep_context(session, s.company_id)
  [found] = [e for e in deep[section] if name in (e["name"], e["key"])]
  return found


class TestLedgerDeepContext:
  async def test_merges_name_variants_into_one_entity_with_spend_and_cadence(self, session: AsyncSession, ledger: Seeded) -> None:
    klarna = await entity(session, ledger, "counterparty_entities", "klarna")
    assert klarna.pop("name") in klarna["variants"]
    assert sorted(klarna.pop("variants")) == ["KLARNA AB", "KORTKÖP KLARNA AB 2026-06-01", "SWISH KLARNA AB"]
    # Gaps of 30 and 31 days: a median of 30.5, rounded to even.
    assert 30 <= klarna.pop("cadence_days") <= 31
    assert klarna == {
      "key": "klarna",
      "variant_count": 3,
      "occurrences": 3,
      "total_amount": 300,
      "unconverted_fx_count": 0,
      "first_seen": "2026-04-01",
      "last_seen": "2026-06-01",
      "dominant_account_number": "5420",
      # Laplace-smoothed, (3+1)/(3+2): three bookings are no certainty.
      "dominant_account_share": 0.8,
      "dominant_account_count": 3,
      "dominant_account_total": 3,
    }

  async def test_keeps_a_one_off_merchant_as_a_single_occurrence(self, session: AsyncSession, ledger: Seeded) -> None:
    sl = await entity(session, ledger, "counterparty_entities", "sl")
    assert (sl["occurrences"], sl["variant_count"], sl["cadence_days"]) == (1, 1, None)
    # A single booking reads (1+1)/(1+2), never 100 %.
    assert (sl["dominant_account_number"], sl["dominant_account_share"]) == ("5810", 0.67)
    assert (sl["dominant_account_count"], sl["dominant_account_total"]) == (1, 1)

  async def test_adds_up_supplier_entities_with_spend_and_dominant_account(self, session: AsyncSession, ledger: Seeded) -> None:
    telia = await entity(session, ledger, "supplier_entities", "Telia Sverige AB")
    assert (telia["occurrences"], telia["total_amount"], telia["unconverted_fx_count"]) == (2, 1000, 0)
    assert (telia["dominant_account_number"], telia["dominant_account_share"]) == ("6212", 0.75)
    assert (telia["dominant_account_count"], telia["dominant_account_total"]) == (2, 2)
    assert telia["dominant_vat"] == "standard_25"
    assert telia["cadence_days"] == 30

  async def test_names_the_cost_account_not_the_moms_row_every_invoice_carries(self, session: AsyncSession, ledger: Seeded) -> None:
    programvara = await entity(session, ledger, "supplier_entities", "Programvara AB")
    assert programvara["occurrences"] == 2
    assert (programvara["dominant_account_number"], programvara["dominant_account_share"]) == ("5420", 0.75)
    # The moms and öresavrundning rows count toward neither.
    assert (programvara["dominant_account_count"], programvara["dominant_account_total"]) == (2, 2)

  async def test_converts_a_foreign_booking_at_the_sek_value_on_the_row(self, session: AsyncSession, ledger: Seeded) -> None:
    store = await entity(session, ledger, "counterparty_entities", "EUROSTORE")
    assert (store["total_amount"], store["unconverted_fx_count"], store["occurrences"]) == (1250, 0, 1)

  async def test_converts_a_foreign_booking_by_the_rate_on_the_row(self, session: AsyncSession, ledger: Seeded) -> None:
    depot = await entity(session, ledger, "counterparty_entities", "DOLLARDEPOT")
    assert (depot["total_amount"], depot["unconverted_fx_count"]) == (1150, 0)

  async def test_leaves_out_and_counts_a_foreign_booking_without_a_sek_value(self, session: AsyncSession, ledger: Seeded) -> None:
    yard = await entity(session, ledger, "counterparty_entities", "YENYARD")
    assert (yard["total_amount"], yard["unconverted_fx_count"]) == (0, 1)
    # The booking and its account do not depend on the currency.
    assert (yard["occurrences"], yard["dominant_account_number"]) == (1, "5413")

  async def test_ranks_single_bookings_by_sek_value_not_raw_amount(self, session: AsyncSession, ledger: Seeded) -> None:
    deep = await get_ledger_deep_context(session, ledger.company_id)
    singles = [e["name"] for e in deep["counterparty_entities"] if e["occurrences"] == 1]
    assert singles == ["EUROSTORE", "DOLLARDEPOT", "KRONKIOSK", "SL", "YENYARD"]

  async def test_reads_supplier_invoices_by_the_same_rule(self, session: AsyncSession, ledger: Seeded) -> None:
    rated = await entity(session, ledger, "supplier_entities", "Rated Foreign AB")
    assert (rated["total_amount"], rated["unconverted_fx_count"]) == (1150, 0)
    unrated = await entity(session, ledger, "supplier_entities", "Unrated Foreign AB")
    assert (unrated["total_amount"], unrated["unconverted_fx_count"]) == (0, 1)
    assert (unrated["occurrences"], unrated["dominant_account_number"]) == (1, "6231")
    deep = await get_ledger_deep_context(session, ledger.company_id)
    assert [e["name"] for e in deep["supplier_entities"] if e["occurrences"] == 1] == ["Rated Foreign AB", "Unrated Foreign AB"]

  async def test_reads_from_the_date_given(self, session: AsyncSession, ledger: Seeded) -> None:
    deep = await get_ledger_deep_context(session, ledger.company_id, date(2026, 5, 15))
    # Klarna's June booking only.
    assert [e["occurrences"] for e in deep["counterparty_entities"] if e["key"] == "klarna"] == [1]

  async def test_reads_the_asked_company_only(self, session: AsyncSession, ledger: Seeded) -> None:
    other = await seed_company(session)
    assert await get_ledger_deep_context(session, other.company_id) == EMPTY

  async def test_an_outsider_reads_nothing(self, session: AsyncSession, ledger: Seeded) -> None:
    """Not in the TS suite: RLS hid the rows from a caller outside the company."""
    outsider = await seed_company(session)
    async with as_user(session, outsider.user_id):
      assert await get_ledger_deep_context(session, ledger.company_id) == EMPTY
    async with as_user(session, ledger.user_id):
      assert (await get_ledger_deep_context(session, ledger.company_id))["supplier_entities"]
