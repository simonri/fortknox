"""Port of tests/pg/vat-skattekonto-counter-entries.pg.test.ts: the second momsredovisning shape, VAT moved straight
against the skattekonto (issue #2805).

Both VAT functions drop an untagged verifikat that is a PURE movement between 26xx declaration accounts and 1630 (3740
tolerated), with no 2650/1650 line. The existing 2650/1650 shape is untouched. The case behind the issue, anonymised:
Skatteverket's omprövning of an earlier quarter credited the skattekonto and was booked X = 1630 D / 2610 K; the same
day Y = 2610 D / 1650 K reclassified the counter-entry. The ledger nets to 1630 D / 1650 K, which touches no ruta, but
the report dropped Y by shape and counted X, overstating ruta 10 by the full amount.

Cases, one company each so no fixture can mask another:
  (a) X is excluded and listed in settlement_shaped_entries
  (b) Y is still excluded (unchanged behaviour)
  (c) X and Y together leave ruta 10 at the period's real sales VAT
  (d) 1630 D / 3980 K, a bidrag received on the skattekonto, still counts
  (e) 5410 D / 2641 D / 1630 K, a business verifikat, still counts
  (f) a classic settlement and one with a small cost line are still excluded
  (g) get_vat_ruta_source_lines gives the same verdict as the figure, a to f

The account lists are the real ones the app passes (VAT_ACCOUNTS and VAT_SETTLEMENT_NET_ACCOUNTS), not a slice: which
ruta accounts are 26xx, and that 3980 is on the list at all, is exactly what (a) and (d) turn on.

needs_stub: both RPCs are vat's (python_service, wave 4), so the eight ledger cases wait for them with their full
scenario. The last case asserted EXECUTE grants, which have no counterpart (PLAN 4.1 step 4), and one overload of each
function: here, that no SQL function is left beside the Python service (PLAN 4.1 step 5).
"""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.reports.service import VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, scalar, seed_company
from api.vat.service import get_vat_declaration_totals, get_vat_ruta_source_lines
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

needs_vat = pytest.mark.needs_stub("api.vat.service.get_vat_declaration_totals and get_vat_ruta_source_lines")

# Exactly what the declaration passes for a company with no accounts of its own on ruta 05.
ALL_ACCOUNTS = [*VAT_ACCOUNTS, *VAT_SETTLEMENT_NET_ACCOUNTS]
START, END = date(2026, 1, 1), date(2026, 12, 31)

type Row = tuple[str, str | int, str | int]

# The period's real activity: a 25 % sale (ruta 05 / ruta 10) and a purchase with input VAT (ruta 48).
SALE: list[Row] = [("1510", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250)]
PURCHASE: list[Row] = [("5410", 400, 0), ("2641", 100, 0), ("2440", 0, 500)]
X: list[Row] = [("1630", 86217, 0), ("2610", 0, 86217)]
Y: list[Row] = [("2610", 86217, 0), ("1650", 0, 86217)]


class Books:
  """One company's 2026, with the figure and its drill-down."""

  def __init__(self, session: AsyncSession, seeded: Seeded) -> None:
    self.session = session
    self.seeded = seeded
    self.voucher_number = 0

  async def post(self, rows: Sequence[Row], source_type: str = "manual") -> UUID:
    self.voucher_number += 1
    return await insert_posted_journal_entry(
      self.session,
      self.seeded,
      voucher_number=self.voucher_number,
      entry_date=date(2026, 3, 15),
      description="skattekonto shape test",
      source_type=source_type,
      lines=[Line(account, debit, credit) for account, debit, credit in rows],
    )

  async def figure(self) -> dict[str, Any]:
    return await get_vat_declaration_totals(self.session, self.seeded.company_id, START, END, ALL_ACCOUNTS, VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS)

  async def drill_down(self, accounts: list[str]) -> list[dict[str, Any]]:
    return await get_vat_ruta_source_lines(
      self.session, self.seeded.company_id, START, END, accounts, VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS, None, None, None, None, 501
    )

  async def expect_drill_down_agrees(self, excluded: Sequence[UUID]) -> None:
    """(g) for one company: every account the figure can return sums to the same debit and credit through the
    drill-down, and no excluded verifikat shows up as a drill-down line."""
    payload = await self.figure()
    mismatches: list[str] = []
    for account in ALL_ACCOUNTS:
      lines = await self.drill_down([account])
      drilled = (sum((amount(line["debit_amount"]) for line in lines), Decimal(0)), sum((amount(line["credit_amount"]) for line in lines), Decimal(0)))
      if drilled != balance_of(payload, account):
        mismatches.append(f"{account}: drill-down {drilled} vs figure {balance_of(payload, account)}")
    assert mismatches == []

    drilled_entries = {str(line["journal_entry_id"]) for line in await self.drill_down(ALL_ACCOUNTS)}
    assert drilled_entries.isdisjoint(ids(excluded))


def amount(value: Any) -> Decimal:
  return Decimal(str(value or 0))


def balance_of(payload: dict[str, Any], account: str) -> tuple[Decimal, Decimal]:
  row = next((t for t in payload["totals"] if t["account_number"] == account), {})
  return amount(row.get("debit")), amount(row.get("credit"))


def ids(entry_ids: Sequence[UUID]) -> list[str]:
  return sorted(str(entry_id) for entry_id in entry_ids)


def shaped_ids(payload: dict[str, Any]) -> list[str]:
  return sorted(str(entry["id"]) for entry in payload["settlement_shaped_entries"])


@pytest_asyncio.fixture
async def books(session: AsyncSession) -> Books:
  return Books(session, await seed_company(session))


class TestVerifikatBookedStraightAgainstTheSkattekonto:
  @needs_vat
  async def test_a_excludes_1630_d_2610_k_and_lists_it_as_settlement_shaped(self, books: Books) -> None:
    await books.post(SALE, "invoice_created")
    x_id = await books.post(X)

    payload = await books.figure()
    # Only the sale is left on ruta 10's accounts.
    assert balance_of(payload, "2610") == (0, 0)
    assert balance_of(payload, "2611") == (0, 250)
    assert shaped_ids(payload) == ids([x_id])
    shaped = payload["settlement_shaped_entries"][0]
    assert (shaped["status"], shaped["source_type"], shaped["voucher_series"], shaped["voucher_number"]) == ("posted", "manual", "A", 2)
    # source_type_counts still counts every posted entry in the period.
    assert payload["source_type_counts"] == {"invoice_created": 1, "manual": 1}

    await books.expect_drill_down_agrees([x_id])

  @needs_vat
  async def test_a_also_covers_vat_settled_or_refunded_without_2650_and_oresutjamning(self, books: Books) -> None:
    await books.post(SALE, "invoice_created")
    await books.post(PURCHASE, "supplier_invoice_registered")
    settled_id = await books.post([("2611", 250, 0), ("1630", 0, 250)], "import")
    refunded_id = await books.post([("1630", 100, 0), ("2641", 0, 100)], "import")
    rounded_id = await books.post([("2611", "249.6", 0), ("2641", 0, "99.2"), ("3740", 0, "0.4"), ("1630", 0, 150)])

    payload = await books.figure()
    assert balance_of(payload, "2611") == (0, 250)
    assert balance_of(payload, "2641") == (100, 0)
    assert shaped_ids(payload) == ids([settled_id, refunded_id, rounded_id])

    await books.expect_drill_down_agrees([settled_id, refunded_id, rounded_id])

  @needs_vat
  async def test_b_still_excludes_2610_d_1650_k_exactly_as_before(self, books: Books) -> None:
    await books.post(SALE, "invoice_created")
    y_id = await books.post(Y)

    payload = await books.figure()
    assert balance_of(payload, "2610") == (0, 0)
    assert balance_of(payload, "1650") == (0, 0)
    assert shaped_ids(payload) == ids([y_id])

    await books.expect_drill_down_agrees([y_id])

  @needs_vat
  async def test_c_x_and_y_together_leave_ruta_10_at_the_real_sales_vat(self, books: Books) -> None:
    await books.post(SALE, "invoice_created")
    await books.post(PURCHASE, "supplier_invoice_registered")
    x_id = await books.post(X)
    y_id = await books.post(Y)

    payload = await books.figure()
    # Ruta 10 reads 2610-2618 on the credit side. Counting X and dropping Y would leave 86 217 on 2610: 86 467 against
    # a real 250.
    assert balance_of(payload, "2610") == (0, 0)
    assert balance_of(payload, "2611") == (0, 250)
    assert balance_of(payload, "2641") == (100, 0)
    assert balance_of(payload, "3001") == (0, 1000)
    # Disjoint shapes: neither verifikat is listed twice.
    assert shaped_ids(payload) == ids([x_id, y_id])

    await books.expect_drill_down_agrees([x_id, y_id])

  @needs_vat
  async def test_d_still_counts_a_bidrag_received_on_the_skattekonto_1630_d_3980_k(self, books: Books) -> None:
    bidrag_id = await books.post([("1630", 25136, 0), ("3980", 0, 25136)])

    payload = await books.figure()
    # 3980 is a declaration account (ruta 42) but not a 26xx account.
    assert balance_of(payload, "3980") == (0, 25136)
    assert payload["settlement_shaped_entries"] == []

    assert [str(line["journal_entry_id"]) for line in await books.drill_down(["3980"])] == [str(bidrag_id)]
    await books.expect_drill_down_agrees([])

  @needs_vat
  async def test_e_still_counts_a_business_verifikat_paid_from_the_skattekonto_5410_d_2641_d_1630_k(self, books: Books) -> None:
    business_id = await books.post([("5410", 400, 0), ("2641", 100, 0), ("1630", 0, 500)])

    payload = await books.figure()
    assert balance_of(payload, "2641") == (100, 0)
    assert payload["settlement_shaped_entries"] == []

    assert [str(line["journal_entry_id"]) for line in await books.drill_down(["2641"])] == [str(business_id)]
    await books.expect_drill_down_agrees([])

  @needs_vat
  async def test_f_still_excludes_a_classic_settlement_and_one_carrying_a_small_cost_line(self, books: Books) -> None:
    await books.post(SALE, "invoice_created")
    await books.post(PURCHASE, "supplier_invoice_registered")
    classic_id = await books.post([("2611", 250, 0), ("2641", 0, 100), ("2650", 0, 150)], "import")
    # An imported monthly settlement that also books a small cost: NOT pure, and it must stay excluded. This is the
    # shape that made every arithmetic narrowing of the 2650/1650 rule unsafe.
    with_cost_id = await books.post([("2611", 250, 0), ("2641", 0, 100), ("6050", 40, 0), ("2650", 0, 190)], "import")

    payload = await books.figure()
    assert balance_of(payload, "2611") == (0, 250)
    assert balance_of(payload, "2641") == (100, 0)
    assert balance_of(payload, "2650") == (0, 0)
    assert shaped_ids(payload) == ids([classic_id, with_cost_id])

    await books.expect_drill_down_agrees([classic_id, with_cost_id])

  @needs_vat
  async def test_keeps_the_exemptions_an_opening_balance_inside_the_period_counts_and_2650_paid_from_1630_is_not_shaped(self, books: Books) -> None:
    # An opening balance dated inside the period (a mid-year migration) carries the period's own days before it, so it
    # counts and is no momsredovisning, even parked against the skattekonto (crm#1333).
    opening_id = await books.post([("1630", 300, 0), ("2611", 0, 300)], "opening_balance")
    # Paying the declared VAT from the skattekonto touches no declaration account.
    await books.post([("2650", 150, 0), ("1630", 0, 150)])

    payload = await books.figure()
    assert balance_of(payload, "2611") == (0, 300)
    assert balance_of(payload, "2650") == (150, 0)
    assert payload["settlement_shaped_entries"] == []

    assert [str(line["journal_entry_id"]) for line in await books.drill_down(["2611"])] == [str(opening_id)]
    await books.expect_drill_down_agrees([])

  async def test_leaves_one_door_no_sql_function_beside_the_service(self, session: AsyncSession) -> None:
    left = await scalar(
      session,
      "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace"
      + " WHERE n.nspname = 'public' AND p.proname IN ('get_vat_declaration_totals', 'get_vat_ruta_source_lines')",
    )
    assert left == 0
