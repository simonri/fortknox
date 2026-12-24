"""Port of src/lib/transactions/__tests__/booking-duplicate-covering.test.ts (22): the covering-samlingsverifikat half of
the booking-time guard (api.transactions.booking_duplicate, issue #101, crm#1386): a bank or feed row whose day a
hand-entered (or migrated) samlingsverifikat already holds is a possible double booking.

The TS's in-memory tables, which applied the filters the detector sends, are database rows here; the filters the TS
asserted on (company, posted, source types, window, account, direction) are pinned by rows just outside each of them.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.cash_world import hidden
from api.tests.banking.conftest import insert_cash_account
from api.tests.banking.test_booking_duplicate_detection import World, no_queries
from api.tests.tenancy.conftest import make_company
from api.transactions import booking_duplicate
from api.transactions.booking_duplicate import (
  covering_voucher_source_types,
  covering_voucher_window_end,
  detect_booking_duplicate,
  detect_covering_voucher,
  pick_covering_voucher,
)
from sqlalchemy.ext.asyncio import AsyncSession

SELF = str(uuid4())
DESCRIPTION = "Stripe försäljning 2026-10-01 - 2026-10-17 (samlingsverifikat)"


class TestCoveringVoucherWindowEnd:
  def test_keeps_a_bank_account_to_the_row_day_itself(self) -> None:
    assert covering_voucher_window_end("2026-10-08", "1930") == "2026-10-08"
    assert covering_voucher_window_end("2026-10-08", "1940") == "2026-10-08"

  def test_reaches_the_end_of_the_next_month_on_a_payment_provider_account(self) -> None:
    assert covering_voucher_window_end("2026-08-15", "1686") == "2026-09-30"
    assert covering_voucher_window_end("2026-01-31", "1686") == "2026-02-28"
    assert covering_voucher_window_end("2026-12-10", "1686") == "2027-01-31"

  def test_answers_none_for_a_malformed_date(self) -> None:
    assert covering_voucher_window_end("2026-10", "1686") is None


def test_counts_only_hand_entered_vouchers_on_a_bank_account_and_migrated_summaries_on_1686_too() -> None:
  assert covering_voucher_source_types("1930") == ["manual"]
  assert covering_voucher_source_types("1686") == ["manual", "import"]


def ln(entry_id: str, day: str, debit: float, credit: float = 0) -> dict[str, Any]:
  return {
    "debit_amount": debit,
    "credit_amount": credit,
    "journal_entry": {"id": entry_id, "entry_date": day, "description": None, "voucher_series": "A", "voucher_number": 1},
  }


class TestPickCoveringVoucher:
  def test_picks_a_verifikat_with_room_for_the_row_and_reports_booked_held_and_unlinked(self) -> None:
    pick = pick_covering_voucher(49, [ln("je-1", "2026-10-17", 2785)], {"je-1": 98})
    assert pick is not None
    assert pick.entry["id"] == "je-1"
    assert pick.facts == {"booked": 2785, "held": 98, "unlinked": 2687}

  def test_skips_a_verifikat_whose_part_is_fully_held_by_linked_rows(self) -> None:
    assert pick_covering_voucher(47.39, [ln("je-1", "2026-08-05", 426.76)], {"je-1": 426.76}) is None

  def test_skips_a_verifikat_that_books_nothing_in_the_row_direction(self) -> None:
    fees = [ln("je-fees", "2026-10-17", 0, 256.15)]
    assert pick_covering_voucher(49, fees, {}) is None
    pick = pick_covering_voucher(-2.54, fees, {})
    assert pick is not None
    assert pick.entry["id"] == "je-fees"

  def test_refuses_a_row_larger_than_the_unlinked_part_within_the_one_ore_slack(self) -> None:
    lines = [ln("je-1", "2026-10-17", 120)]
    assert pick_covering_voucher(100, lines, {"je-1": 30}) is None
    assert pick_covering_voucher(90.01, lines, {"je-1": 30}) is not None

  def test_takes_the_earliest_verifikat_then_the_lowest_id(self) -> None:
    pick = pick_covering_voucher(49, [ln("je-b", "2026-10-31", 500), ln("je-c", "2026-10-17", 500), ln("je-a", "2026-10-17", 500)], {})
    assert pick is not None
    assert pick.entry["id"] == "je-a"

  def test_sums_several_lines_of_one_verifikat_on_the_account(self) -> None:
    pick = pick_covering_voucher(150, [ln("je-1", "2026-10-17", 100), ln("je-1", "2026-10-17", 100)], {})
    assert pick is not None
    assert pick.facts["booked"] == 200


class A13:
  """The TS's a13Db: verifikat A13 of 2026-10-17, 2 785 kr in debet on 1686."""

  def __init__(self, w: World, stripe: UUID, bank: UUID) -> None:
    self.w = w
    self.stripe = stripe
    self.bank = bank

  async def voucher(self, *, amount: float = 2785, **over: Any) -> str:
    values: dict[str, Any] = {"entry_date": date(2026, 10, 17), "voucher_number": 13, "description": DESCRIPTION, **over}
    vat = round(amount / 5, 2)
    return await self.w.entry([("1686", amount, 0), ("3001", 0, amount - vat), ("2611", 0, vat)], **values)

  async def held(self, je: str, *, rows: int = 2, amount: float = 49) -> None:
    """Rows already linked by pointer to the verifikat (98 kr of 2 785)."""
    for _ in range(rows):
      await self.w.tx(tx_date=date(2026, 10, 17), amount=amount, cash_account_id=self.stripe, journal_entry_id=UUID(je))

  def row(self, **over: Any) -> dict[str, Any]:
    """A Stripe sale row of 49 kr on 8 October, not yet booked."""
    return {"id": SELF, "date": "2026-10-08", "amount": 49, "currency": "SEK", "cash_account_id": str(self.stripe), **over}

  async def detect(self, opts: dict[str, Any] | None = None, **over: Any) -> Any:
    return await detect_covering_voucher(self.w.session, self.w.company, self.row(**over), opts)


@pytest_asyncio.fixture
async def a13(session: AsyncSession, company: UUID, user: User) -> A13:
  stripe = await insert_cash_account(session, company, ledger_account="1686")
  return A13(World(session, company, user), stripe, await insert_cash_account(session, company, ledger_account="1930"))


@pytest.mark.asyncio
class TestDetectCoveringVoucher:
  async def test_names_the_samlingsverifikat_that_holds_a_stripe_row_day_and_still_has_room(self, a13: A13, user: User) -> None:
    # Just outside each filter: another company, a draft, the credit direction, the day after the window.
    other = await make_company(a13.w.session, user, name="Annat AB", active=False)
    await a13.voucher(company=other, entry_date=date(2026, 10, 9))
    await a13.w.entry([("3001", 500, 0), ("1686", 0, 500)], entry_date=date(2026, 10, 9))
    await a13.voucher(entry_date=date(2026, 12, 1), voucher_number=14)
    assert await a13.detect() is None

    je = await a13.voucher()
    await a13.held(je)
    result = await a13.detect()
    assert result == {
      "transaction_id": None,
      "journal_entry_id": je,
      "voucher_label": "A13",
      "entry_date": "2026-10-17",
      "description": DESCRIPTION,
      "amount": 2785,
      "account_number": "1686",
      "currency": None,
      "amount_in_currency": None,
      "amount_verified": True,
      "unverified_reason": None,
      "covering": {"booked": 2785, "held": 98, "unlinked": 2687},
    }

  async def test_reaches_the_last_day_of_the_next_month_and_a_migrated_summary(self, a13: A13) -> None:
    # The TS asserted the lte bound 2026-11-30 and the source types ['manual', 'import'] on the query.
    je = await a13.voucher(entry_date=date(2026, 11, 30), source_type="import")
    result = await a13.detect()
    assert result is not None
    assert result["journal_entry_id"] == je

  async def test_counts_a_bank_line_slice_as_held_like_a_pointer(self, a13: A13) -> None:
    je = await a13.voucher()
    bulk = await a13.w.tx(tx_date=date(2026, 10, 17), amount=2700, cash_account_id=a13.stripe)
    await a13.w.voucher_link(bulk, je, allocated=2700)
    # 2 785 - 2 700 = 85 left: a 49 kr row fits, a 90 kr row does not.
    result = await a13.detect()
    assert result is not None
    assert result["covering"]["unlinked"] == 85
    assert await a13.detect(amount=90) is None

  async def test_stays_silent_when_every_krona_of_the_samlingsverifikat_is_held_by_linked_rows(self, a13: A13) -> None:
    await a13.held(await a13.voucher(), rows=5, amount=557)
    assert await a13.detect() is None

  async def test_ignores_a_voucher_dated_before_the_row_day(self, a13: A13) -> None:
    await a13.voucher()
    assert await a13.detect(date="2026-10-18") is None

  async def test_ignores_a_bank_transaction_verifikat(self, a13: A13) -> None:
    await a13.voucher(source_type="bank_transaction")
    assert await a13.detect() is None

  async def test_on_a_bank_account_looks_at_the_row_day_only_and_at_hand_entered_vouchers_only(self, a13: A13) -> None:
    await a13.w.entry([("1930", 700, 0), ("3001", 0, 700)], entry_date=date(2026, 9, 20), source_type="import")
    swish = {"amount": 50, "cash_account_id": str(a13.bank)}
    assert await a13.detect(date="2026-09-20", **swish) is None
    day = await a13.w.entry([("1930", 600, 0), ("3001", 0, 600)], entry_date=date(2026, 9, 20), description="Samlingsverifikation 2026-09-20 Swish")
    await a13.w.entry([("1930", 5000, 0), ("3001", 0, 5000)], entry_date=date(2026, 9, 21), description="Leverantörsbetalning")
    result = await a13.detect(date="2026-09-20", **swish)
    assert result is not None
    assert result["journal_entry_id"] == day
    # The day before holds nothing: the later hand voucher is another payment.
    assert await a13.detect(date="2026-09-19", **swish) is None

  async def test_leaves_out_the_vouchers_of_the_same_bulk_run(self, a13: A13) -> None:
    je = await a13.voucher()
    assert await a13.detect() is not None
    assert await a13.detect({"excludeJournalEntryIds": [je]}) is None

  async def test_stays_silent_without_a_settlement_account_for_a_foreign_row_and_for_a_zero_row(self, a13: A13, monkeypatch: pytest.MonkeyPatch) -> None:
    await a13.voucher()
    no_queries(monkeypatch, a13.w.session)
    # A query would be swallowed by the fail-open catch, which warns.
    monkeypatch.setattr(booking_duplicate.log, "warning", lambda *_a, **_k: pytest.fail("a query was sent"))
    assert await a13.detect(cash_account_id=None) is None
    assert await a13.detect(currency="EUR") is None
    assert await a13.detect(amount=0) is None

  async def test_fails_open_when_the_linked_rows_cannot_be_read(self, a13: A13) -> None:
    await a13.voucher()
    async with hidden(a13.w.session, "transaction_voucher_links"):
      assert await a13.detect() is None
    assert await a13.detect() is not None

  async def test_uses_a_settlement_account_the_caller_already_resolved(self, a13: A13) -> None:
    je = await a13.voucher()
    async with hidden(a13.w.session, "cash_accounts"):
      result = await a13.detect(settlement_account="1686")
    assert result is not None
    assert result["journal_entry_id"] == je


@pytest.mark.asyncio
class TestDetectBookingDuplicateFallsThroughToTheCoveringSamlingsverifikat:
  async def test_names_it_when_no_sibling_row_and_no_same_amount_voucher_exist(self, a13: A13) -> None:
    je = await a13.voucher()
    await a13.held(je)
    # The held rows are siblings of 49 kr nine days off: outside the sibling window.
    result = await detect_booking_duplicate(a13.w.session, a13.w.company, a13.row())
    assert result is not None
    assert result["journal_entry_id"] == je
    assert result["covering"]["unlinked"] == 2687

  async def test_still_prefers_a_same_amount_ledger_twin(self, a13: A13) -> None:
    await a13.voucher()
    twin = await a13.w.entry([("1686", 49, 0), ("3001", 0, 49)], entry_date=date(2026, 10, 8), description="Stripe 49", voucher_number=9)
    result = await detect_booking_duplicate(a13.w.session, a13.w.company, a13.row())
    assert result is not None
    assert result["journal_entry_id"] == twin
    assert "covering" not in result
