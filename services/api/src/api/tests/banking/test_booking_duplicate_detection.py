"""Port of src/lib/transactions/__tests__/booking-duplicate-detection.test.ts (85): the booking-time duplicate guard's
detectors (api.transactions.booking_duplicate), at the f55bc8614 pin.

The TS mock answered every query with its canned rows and ignored the filters. Here the siblings, verifikat, voucher
links and payments are database rows of the company, so every fixture sits where the real WHERE clause finds it: in
the date window, booked through one of the three anchors. A sibling's pointer names a real posted verifikat (A142,
2025-12-19, the TS's canned voucher-label row); the ledger fixture is the TS's `jel()`: verifikat A2 on 2026-03-30
(invoice_paid, "Inbetalning kundfaktura 2026001") with a 98 565 kr 1930 debit. Rows that point at other rows the case
does not build are written with FK enforcement off. Ids are uuids whose order matches the TS's id order.
"""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.conftest import insert_cash_account, insert_transaction, replica
from api.tests.ledger.conftest import insert_entry, insert_period
from api.tests.tenancy.conftest import make_company
from api.transactions import booking_duplicate
from api.transactions.booking_duplicate import detect_booked_duplicate_transaction, detect_booking_duplicate, detect_ledger_duplicate_voucher
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SELF = str(uuid4())


def uid(n: int) -> str:
  """A uuid whose text order is n's order (the TS's 'sib-2' < 'sib-9')."""
  return f"00000000-0000-4000-8000-{n:012d}"


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session = session
    self.company = company
    self.user = user
    self.periods: dict[int, UUID] = {}
    self.voucher = 500

  async def period(self, year: int, company: UUID | None = None) -> UUID:
    company = company or self.company
    if company == self.company and year in self.periods:
      return self.periods[year]
    pid = await insert_period(self.session, company, self.user.id, start=date(year, 1, 1), end=date(year, 12, 31))
    if company == self.company:
      self.periods[year] = pid
    return pid

  async def entry(
    self,
    lines: Sequence[tuple[str, Any, Any]],
    *,
    entry_date: date,
    voucher_number: int | None = None,
    voucher_series: str = "A",
    source_type: str = "manual",
    description: str = "Verifikat",
    company: UUID | None = None,
    source_id: str | None = None,
  ) -> str:
    company = company or self.company
    if voucher_number is None:
      self.voucher += 1
      voucher_number = self.voucher
    period = await self.period(entry_date.year, company)
    async with replica(self.session):
      je, _ = await insert_entry(
        self.session,
        company,
        self.user.id,
        period,
        lines,
        entry_date=entry_date,
        voucher_number=voucher_number,
        voucher_series=voucher_series,
        source_type=source_type,
        description=description,
      )
      if source_id:
        await self.session.execute(text("UPDATE journal_entries SET source_id = :s WHERE id = :id"), {"s": UUID(source_id), "id": je})
    return str(je)

  async def a142(self) -> str:
    """The sibling's verifikat: the TS's canned voucher-label row {A, 142, 2025-12-19}."""
    return await self.entry([("6212", 1616, 0), ("1930", 0, 1616)], entry_date=date(2025, 12, 19), voucher_number=142)

  async def jel(
    self, *, debit: Any = 98565, credit: Any = 0, account: str = "1930", entry_date: date = date(2026, 3, 30), source_type: str = "invoice_paid", **kw: Any
  ) -> str:
    """The TS's jel(): je-2, A2, 2026-03-30, invoice_paid, a 98 565 kr 1930 debit (and its counter line)."""
    lines = [(account, debit, credit), ("1510", credit, debit)]
    return await self.entry(
      lines,
      entry_date=entry_date,
      voucher_number=kw.pop("voucher_number", 2),
      source_type=source_type,
      description=kw.pop("description", "Inbetalning kundfaktura 2026001"),
      **kw,
    )

  async def tx(self, *, id_: str | None = None, tx_date: date = date(2025, 12, 19), amount: Any = -1616, **columns: Any) -> str:
    """A transactions row (the TS's TxRow), FK enforcement off."""
    tx_id = UUID(id_) if id_ else uuid4()
    values = {"description": "TELENOR SVERIGE AB", **columns}
    async with replica(self.session):
      await insert_transaction(self.session, self.company, self.user.id, id=tx_id, tx_date=tx_date, amount=Decimal(str(amount)), **values)
    return str(tx_id)

  async def sibling(self, je: str | None, **columns: Any) -> str:
    """The TS's sibling(): sib-1 on 2025-12-19, -1616, TELENOR SVERIGE AB, booked on `je`."""
    return await self.tx(journal_entry_id=UUID(je) if je else None, **columns)

  async def voucher_link(self, tx_id: str, je: str, *, allocated: Any = -1616) -> None:
    async with replica(self.session):
      await self.session.execute(
        text("""
          INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
          VALUES (:u, :c, :t, :je, :a, 'bank_line')
        """),
        {"u": self.user.id, "c": self.company, "t": UUID(tx_id), "je": UUID(je), "a": Decimal(str(allocated))},
      )

  async def invoice_payment(self, *, transaction_id: str | None, je: str) -> None:
    async with replica(self.session):
      await self.session.execute(
        text("""
          INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, transaction_id, journal_entry_id)
          VALUES (:u, :c, :inv, DATE '2026-03-30', 98565, :t, :je)
        """),
        {"u": self.user.id, "c": self.company, "inv": uuid4(), "t": UUID(transaction_id) if transaction_id else None, "je": UUID(je)},
      )


@pytest_asyncio.fixture
async def w(session: AsyncSession, company: UUID, user: User) -> World:
  return World(session, company, user)


def target(**over: Any) -> dict[str, Any]:
  return {"id": SELF, "date": "2025-12-19", "amount": -1616, "currency": "SEK", "cash_account_id": None, **over}


def ledger_target(**over: Any) -> dict[str, Any]:
  return {"id": SELF, "date": "2026-03-26", "amount": 98565, "currency": "SEK", "cash_account_id": None, **over}


async def twin_accounts(w: World, *, ledger: str = "1930") -> tuple[UUID, UUID]:
  """Two cash_accounts rows of one IBAN and currency."""
  iban = "SE4550000000058398257466"
  return (
    await insert_cash_account(w.session, w.company, ledger_account=ledger, iban=iban),
    await insert_cash_account(w.session, w.company, ledger_account="1931", iban=iban),
  )


def capture_warnings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
  """The detection module's warnings, for the tests that say a read failed out loud."""
  events: list[str] = []

  class Log:
    def warning(self, event: str, **_kw: Any) -> None:
      events.append(event)

  monkeypatch.setattr(booking_duplicate, "log", Log())
  return events


def no_queries(monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> None:
  async def execute(*_a: Any, **_k: Any) -> Any:
    raise AssertionError("no query expected")

  monkeypatch.setattr(session, "execute", execute)


# ── detect_booked_duplicate_transaction ──────────────────────────────────────────────────────────────────────────


class TestDetectBookedDuplicateTransaction:
  async def test_returns_null_when_no_same_date_booked_sibling_exists(self, w: World) -> None:
    assert await detect_booked_duplicate_transaction(w.session, w.company, target()) is None

  async def test_flags_a_same_date_amount_account_booked_sibling_with_its_voucher_label(self, w: World) -> None:
    je = await w.a142()
    sib = await w.sibling(je)
    result = await detect_booked_duplicate_transaction(w.session, w.company, target())
    assert result == {
      "transaction_id": sib,
      "currency": None,
      "amount_in_currency": None,
      "journal_entry_id": je,
      "voucher_label": "A142",
      "entry_date": "2025-12-19",
      "description": "TELENOR SVERIGE AB",
      "amount": -1616,
      "account_number": None,
      "amount_verified": True,
      "unverified_reason": None,
    }

  async def test_does_not_flag_a_sibling_on_a_different_known_cash_account(self, w: World) -> None:
    acct_a = await insert_cash_account(w.session, w.company, ledger_account="1930")
    acct_b = await insert_cash_account(w.session, w.company, ledger_account="1940")
    await w.sibling(await w.a142(), cash_account_id=acct_a)
    assert await detect_booked_duplicate_transaction(w.session, w.company, target(cash_account_id=str(acct_b))) is None

  async def test_does_not_read_two_accounts_as_one_without_a_shared_iban(self, w: World) -> None:
    # A row with no IBAN is its own account.
    acct_a = await insert_cash_account(w.session, w.company, ledger_account="1930", iban=None)
    acct_b = await insert_cash_account(w.session, w.company, ledger_account="1940", iban=None)
    await w.sibling(await w.a142(), cash_account_id=acct_a)
    assert await detect_booked_duplicate_transaction(w.session, w.company, target(cash_account_id=str(acct_b))) is None

  async def test_flags_a_sibling_on_a_twin_row_of_the_same_bank_account(self, w: World) -> None:
    # A reconnect left one IBAN on two rows.
    acct_a, acct_b = await twin_accounts(w)
    sib = await w.sibling(await w.a142(), cash_account_id=acct_a)
    result = await detect_booked_duplicate_transaction(w.session, w.company, target(cash_account_id=str(acct_b)))
    assert result is not None
    assert result["transaction_id"] == sib

  async def test_does_not_flag_a_sibling_the_database_answers_as_not_booked(self, w: World) -> None:
    # A stale pointer at a reversed verifikat is open work, no twin.
    je = await w.a142()
    await w.sibling(je)
    async with replica(w.session):
      await w.session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": UUID(je)})
    assert await detect_booked_duplicate_transaction(w.session, w.company, target()) is None

  async def test_flags_when_accounts_are_compatible_via_a_null_on_either_side(self, w: World) -> None:
    acct_a = await insert_cash_account(w.session, w.company, ledger_account="1930")
    sib = await w.sibling(await w.a142(), cash_account_id=acct_a)
    result = await detect_booked_duplicate_transaction(w.session, w.company, target(cash_account_id=None))
    assert result is not None
    assert result["transaction_id"] == sib

  async def test_does_not_flag_a_sibling_with_a_different_amount(self, w: World) -> None:
    await w.sibling(await w.a142(), amount=-1000)
    assert await detect_booked_duplicate_transaction(w.session, w.company, target()) is None

  async def test_matches_a_numeric_string_amount_against_a_number_ore(self, w: World) -> None:
    sib = await w.sibling(await w.a142(), amount="-1616.00")
    result = await detect_booked_duplicate_transaction(w.session, w.company, target())
    assert result is not None
    assert result["transaction_id"] == sib

  async def test_returns_null_for_a_zero_amount_target_without_querying(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await w.sibling(await w.a142(), amount=0)
    no_queries(monkeypatch, w.session)
    assert await detect_booked_duplicate_transaction(w.session, w.company, target(amount=0)) is None

  async def test_picks_the_lowest_id_sibling_deterministically(self, w: World) -> None:
    je = await w.a142()
    await w.sibling(je, id_=uid(9))
    await w.sibling(je, id_=uid(2))
    result = await detect_booked_duplicate_transaction(w.session, w.company, target())
    assert result is not None
    assert result["transaction_id"] == uid(2)

  # Date window (a duplicate import often drifts: bokföringsdag vs valutadag).
  async def test_flags_a_booked_sibling_one_day_earlier(self, w: World) -> None:
    sib = await w.sibling(await w.a142(), tx_date=date(2025, 12, 18))
    result = await detect_booked_duplicate_transaction(w.session, w.company, target())
    assert result is not None
    assert result["transaction_id"] == sib

  async def test_does_not_flag_a_booked_sibling_outside_the_3_day_window(self, w: World) -> None:
    # 5 days out: repeated monthly/weekly charges must not warn.
    await w.sibling(await w.a142(), tx_date=date(2025, 12, 14))
    assert await detect_booked_duplicate_transaction(w.session, w.company, target()) is None

  async def test_prefers_the_exact_date_sibling_over_a_drifted_one_regardless_of_id_order(self, w: World) -> None:
    je = await w.a142()
    await w.sibling(je, id_=uid(0), tx_date=date(2025, 12, 17))
    await w.sibling(je, id_=uid(9), tx_date=date(2025, 12, 19))
    result = await detect_booked_duplicate_transaction(w.session, w.company, target())
    assert result is not None
    assert result["transaction_id"] == uid(9)

  # Booked-ness via is_transaction_booked semantics (gap G2).
  async def test_detects_a_bulk_booked_sibling_anchored_only_via_transaction_voucher_links(self, w: World) -> None:
    bulk = await w.a142()
    sib = await w.sibling(None)
    await w.voucher_link(sib, bulk)
    result = await detect_booked_duplicate_transaction(w.session, w.company, target())
    assert result is not None
    assert (result["transaction_id"], result["journal_entry_id"]) == (sib, bulk)

  async def test_detects_a_multi_allocated_sibling_anchored_only_via_invoice_payments(self, w: World) -> None:
    alloc = await w.a142()
    sib = await w.sibling(None)
    await w.invoice_payment(transaction_id=sib, je=alloc)
    result = await detect_booked_duplicate_transaction(w.session, w.company, target())
    assert result is not None
    assert (result["transaction_id"], result["journal_entry_id"]) == (sib, alloc)

  async def test_does_not_flag_an_unbooked_sibling(self, w: World) -> None:
    await w.sibling(None)
    assert await detect_booked_duplicate_transaction(w.session, w.company, target()) is None

  async def test_excludes_a_voucher_link_anchored_sibling_whose_entry_is_in_exclude_journal_entry_ids(self, w: World) -> None:
    batch = await w.a142()
    sib = await w.sibling(None)
    await w.voucher_link(sib, batch)
    assert await detect_booked_duplicate_transaction(w.session, w.company, target(), {"excludeJournalEntryIds": [batch]}) is None

  # Intra-batch exclusion (bulk-book false-positive fix).
  async def test_excludes_a_same_batch_sibling_whose_id_is_in_exclude_transaction_ids(self, w: World) -> None:
    sib = await w.sibling(await w.a142())
    assert await detect_booked_duplicate_transaction(w.session, w.company, target(), {"excludeTransactionIds": [sib]}) is None

  async def test_still_flags_a_pre_existing_sibling_not_in_exclude_transaction_ids(self, w: World) -> None:
    old = await w.sibling(await w.a142())
    result = await detect_booked_duplicate_transaction(w.session, w.company, target(), {"excludeTransactionIds": [str(uuid4())]})
    assert result is not None
    assert result["transaction_id"] == old

  # Currency (transactions.amount is denominated in transactions.currency).
  async def test_flags_a_foreign_sibling_and_reports_its_own_sek_figure_never_the_raw_eur_number(self, w: World) -> None:
    sib = await w.sibling(await w.a142(), amount=-1000, currency="EUR", amount_sek=Decimal(-11500), exchange_rate=Decimal("11.5"))
    result = await detect_booked_duplicate_transaction(w.session, w.company, target(amount=-1000, currency="EUR", amount_sek=-11450, exchange_rate=11.45))
    assert result is not None
    assert result["transaction_id"] == sib
    # The SIBLING's stored SEK, not the raw -1000 and not the target's -11450.
    assert result["amount"] == -11500
    assert result["amount_verified"] is True
    assert result["unverified_reason"] is None
    assert result["currency"] == "EUR"
    assert result["amount_in_currency"] == -1000

  async def test_converts_via_the_sibling_exchange_rate_when_its_amount_sek_was_never_stored(self, w: World) -> None:
    await w.sibling(await w.a142(), amount=-1000, currency="EUR", amount_sek=None, exchange_rate=Decimal("11.5"))
    result = await detect_booked_duplicate_transaction(w.session, w.company, target(amount=-1000, currency="EUR", amount_sek=-11500, exchange_rate=11.5))
    assert result is not None
    assert result["amount"] == -11500
    assert result["amount_verified"] is True

  async def test_surfaces_a_rateless_foreign_sibling_as_unverified_with_no_kr_figure(self, w: World) -> None:
    # The target's own rate is present and must NOT be borrowed for the sibling.
    sib = await w.sibling(await w.a142(), amount=-1000, currency="EUR")
    result = await detect_booked_duplicate_transaction(w.session, w.company, target(amount=-1000, currency="EUR", amount_sek=-11500, exchange_rate=11.5))
    assert result is not None
    assert result["transaction_id"] == sib
    assert result["amount"] is None
    assert result["amount_verified"] is False
    assert result["unverified_reason"] == "transaction_missing_sek_value"
    assert result["currency"] == "EUR"
    assert result["amount_in_currency"] == -1000

  async def test_does_not_flag_a_eur_line_against_a_same_magnitude_sek_sibling(self, w: World) -> None:
    await w.sibling(await w.a142(), amount=-100, currency="SEK")
    assert await detect_booked_duplicate_transaction(w.session, w.company, target(amount=-100, currency="EUR", amount_sek=-1150, exchange_rate=11.5)) is None

  async def test_does_not_flag_a_sek_line_against_a_same_magnitude_eur_sibling(self, w: World) -> None:
    await w.sibling(await w.a142(), amount=-100, currency="EUR")
    assert await detect_booked_duplicate_transaction(w.session, w.company, target(amount=-100, currency="SEK")) is None

  async def test_treats_a_null_sibling_currency_as_sek(self, w: World) -> None:
    # The column default; a NULL stored currency (the TS's null label) reads as SEK.
    sib = await w.sibling(await w.a142())
    async with replica(w.session):
      await w.session.execute(text("UPDATE transactions SET currency = NULL WHERE id = :id"), {"id": UUID(sib)})
    result = await detect_booked_duplicate_transaction(w.session, w.company, target(currency=None))
    assert result is not None
    assert result["transaction_id"] == sib


# ── detect_ledger_duplicate_voucher ─────────────────────────────────────────────────────────────────────────────


class TestDetectLedgerDuplicateVoucher:
  async def test_drives_the_scan_from_the_companys_own_journal_entries_never_another_tenants_lines(self, w: World, user: User) -> None:
    # The shape guard's point: the scope sits on the company's entries. Another company's identical voucher is never
    # named; the company's own is.
    other = await make_company(w.session, user, name="Annat AB", active=False)
    await w.jel(company=other)
    assert await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target()) is None
    je = await w.jel()
    result = await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target())
    assert result is not None
    assert result["journal_entry_id"] == je

  async def test_flags_an_inbound_receipt_already_booked_as_a_19xx_debit_voucher(self, w: World) -> None:
    je = await w.jel()
    result = await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target())
    assert result == {
      "transaction_id": None,
      "journal_entry_id": je,
      "voucher_label": "A2",
      "entry_date": "2026-03-30",
      "description": "Inbetalning kundfaktura 2026001",
      "amount": 98565,
      # The matched leg's account rides along so the dialog's match action links on the exact 19xx (#919).
      "account_number": "1930",
      "currency": None,
      "amount_in_currency": None,
      "amount_verified": True,
      "unverified_reason": None,
    }

  async def test_flags_an_outbound_payout_already_booked_as_a_19xx_credit_voucher(self, w: World) -> None:
    # The salary case; the TS fixture's source_type 'salary' is spelled salary_payment by the source_type CHECK.
    je = await w.entry(
      [("7210", 16609, 0), ("1930", 0, 16609)], entry_date=date(2026, 5, 4), voucher_number=3, source_type="salary_payment", description="Lön 2026-05: Nettolön"
    )
    result = await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target(date="2026-05-04", amount=-16609))
    assert result is not None
    assert result["journal_entry_id"] == je
    assert result["transaction_id"] is None
    assert result["amount"] == 16609
    assert result["account_number"] == "1930"

  async def test_does_not_flag_an_inbound_receipt_against_a_credit_only_voucher(self, w: World) -> None:
    await w.jel(debit=0, credit=98565)
    assert await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target()) is None

  async def test_does_not_flag_when_the_amount_differs(self, w: World) -> None:
    await w.jel(debit=90000)
    assert await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target()) is None

  async def test_excludes_a_voucher_already_linked_to_a_transaction(self, w: World) -> None:
    # The TS's bare `{ journal_entry_id }` link: a linking transaction that does not match the target.
    je = await w.jel()
    await w.tx(tx_date=date(2026, 3, 30), amount=500, journal_entry_id=UUID(je))
    assert await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target()) is None

  async def test_excludes_a_voucher_already_linked_to_an_invoice_payment(self, w: World) -> None:
    je = await w.jel()
    await w.invoice_payment(transaction_id=str(uuid4()), je=je)
    assert await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target()) is None

  async def test_keeps_a_voucher_whose_payment_row_has_no_bank_transaction_as_a_twin(self, w: World) -> None:
    # #2019: a manual / Stripe settlement writes a payment row with no bank transaction.
    je = await w.jel()
    await w.invoice_payment(transaction_id=None, je=je)
    result = await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target())
    assert result is not None
    assert result["journal_entry_id"] == je
    assert result["transaction_id"] is None

  # De-exclusion (gap G3): the linking transaction is itself the twin.
  async def test_returns_a_voucher_whose_linking_transaction_itself_matches_the_target(self, w: World) -> None:
    je = await w.jel()
    twin = await w.tx(tx_date=date(2026, 3, 30), amount=98565, journal_entry_id=UUID(je))
    async with replica(w.session):
      await w.session.execute(text("UPDATE transactions SET currency = NULL WHERE id = :id"), {"id": UUID(twin)})
    result = await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target())
    assert result is not None
    assert (result["journal_entry_id"], result["transaction_id"], result["account_number"]) == (je, twin, "1930")

  async def test_still_excludes_a_voucher_whose_linking_transaction_differs_in_amount(self, w: World) -> None:
    je = await w.jel()
    await w.tx(tx_date=date(2026, 3, 30), amount=50000, journal_entry_id=UUID(je))
    assert await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target()) is None

  async def test_still_excludes_a_voucher_whose_matching_amount_linking_transaction_is_far_outside_the_window(self, w: World) -> None:
    # Same öre but weeks away: a recurring same-amount fee, not this movement.
    je = await w.jel()
    await w.tx(tx_date=date(2026, 4, 20), amount=98565, journal_entry_id=UUID(je))
    assert await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target()) is None

  async def test_names_a_transfer_on_the_second_legs_row(self, w: World) -> None:
    # 5 000 moved from 1930 to the 1940 savings account, booked from the 1930 row (pointer). The 1940 row is still open,
    # and booking it as a transfer too would move the money twice.
    ca_1930 = await insert_cash_account(w.session, w.company, ledger_account="1930")
    ca_1940 = await insert_cash_account(w.session, w.company, ledger_account="1940")
    row_1930 = str(uuid4())
    je = await w.entry(
      [("1940", 5000, 0), ("1930", 0, 5000)],
      entry_date=date(2026, 3, 26),
      source_type="bank_transaction",
      source_id=row_1930,
      description="Överföring till sparkonto",
    )
    await w.tx(id_=row_1930, tx_date=date(2026, 3, 26), amount=-5000, cash_account_id=ca_1930, journal_entry_id=UUID(je))
    result = await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target(amount=5000, cash_account_id=str(ca_1940)))
    assert result is not None
    assert (result["journal_entry_id"], result["transaction_id"], result["account_number"], result["amount"]) == (je, None, "1940", 5000)

  async def test_still_excludes_a_voucher_linked_on_another_known_cash_account_when_it_is_no_second_leg(self, w: World) -> None:
    # The holder sits on an account the verifikat has no line on, so the matcher's read does not list it: reconciled.
    ca_self = await insert_cash_account(w.session, w.company, ledger_account="1930", iban="SE1111")
    ca_other = await insert_cash_account(w.session, w.company, ledger_account="1940", iban="SE2222")
    je = await w.jel()
    await w.tx(tx_date=date(2026, 3, 30), amount=98565, cash_account_id=ca_other, journal_entry_id=UUID(je))
    assert await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target(cash_account_id=str(ca_self))) is None

  async def test_asks_nothing_when_the_leg_is_not_read_on_the_rows_own_account(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    # No settlement account for the row (its cash account is gone): the legs span the bank range, and every link counts.
    async def refuse(*_a: Any, **_k: Any) -> Any:
      raise AssertionError("no second-leg read expected")

    monkeypatch.setattr(booking_duplicate, "read_second_legs", refuse)
    warnings = capture_warnings(monkeypatch)
    ca_other = await insert_cash_account(w.session, w.company, ledger_account="1940")
    je = await w.jel()
    await w.tx(tx_date=date(2026, 3, 30), amount=-98565, cash_account_id=ca_other, journal_entry_id=UUID(je))
    assert await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target(cash_account_id=str(uuid4()))) is None
    assert warnings == []

  async def test_counts_every_link_as_before_when_the_read_fails(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*_a: Any, **_k: Any) -> Any:
      raise RuntimeError("statement timeout")

    ca_1930 = await insert_cash_account(w.session, w.company, ledger_account="1930")
    ca_1940 = await insert_cash_account(w.session, w.company, ledger_account="1940")
    je = await w.entry([("1940", 98565, 0), ("1930", 0, 98565)], entry_date=date(2026, 3, 30))
    await w.tx(tx_date=date(2026, 3, 30), amount=-98565, cash_account_id=ca_1930, journal_entry_id=UUID(je))
    on_1940 = ledger_target(cash_account_id=str(ca_1940))
    # A second leg while the read answers.
    assert await detect_ledger_duplicate_voucher(w.session, w.company, on_1940) is not None
    monkeypatch.setattr(booking_duplicate, "read_second_legs", fail)
    warnings = capture_warnings(monkeypatch)
    assert await detect_ledger_duplicate_voucher(w.session, w.company, on_1940) is None
    assert warnings == ["second legs unreadable: links on other accounts count as this one"]

  async def test_reports_a_voucher_whose_linking_transaction_sits_on_a_twin_row_of_the_same_bank_account(self, w: World) -> None:
    ca_self, ca_twin = await twin_accounts(w)
    je = await w.jel()
    twin = await w.tx(tx_date=date(2026, 3, 30), amount=98565, cash_account_id=ca_twin, journal_entry_id=UUID(je))
    result = await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target(cash_account_id=str(ca_self)))
    assert result is not None
    assert (result["journal_entry_id"], result["transaction_id"]) == (je, twin)

  async def test_ignores_storno_correction_vouchers(self, w: World) -> None:
    await w.jel(source_type="storno")
    assert await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target()) is None

  async def test_matches_a_numeric_string_leg_amount_ore(self, w: World) -> None:
    je = await w.jel(debit="98565.00")
    result = await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target())
    assert result is not None
    assert result["journal_entry_id"] == je

  async def test_returns_null_for_a_zero_amount_target_without_querying(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await w.jel()
    no_queries(monkeypatch, w.session)
    assert await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target(amount=0)) is None

  # Intra-batch exclusion (bulk-book false-positive fix).
  async def test_excludes_a_same_batch_voucher_whose_journal_entry_id_is_in_exclude_journal_entry_ids(self, w: World) -> None:
    je = await w.jel()
    assert await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target(), {"excludeJournalEntryIds": [je]}) is None

  async def test_still_flags_a_pre_existing_voucher_not_in_exclude_journal_entry_ids(self, w: World) -> None:
    je = await w.jel()
    result = await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target(), {"excludeJournalEntryIds": [str(uuid4())]})
    assert result is not None
    assert result["journal_entry_id"] == je

  # FX: the bank line is foreign, the 19xx leg is always SEK (a 8570.87 EUR receipt booked at 11.5 is 98 565 kr).
  async def test_flags_a_foreign_receipt_against_the_sek_leg_its_own_booking_produced(self, w: World) -> None:
    je = await w.jel()
    result = await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target(amount=8570.87, currency="EUR", amount_sek=98565))
    assert result is not None
    assert result["journal_entry_id"] == je
    assert result["amount"] == 98565
    assert result["amount_verified"] is True
    assert result["unverified_reason"] is None

  async def test_converts_via_exchange_rate_when_amount_sek_was_never_stored(self, w: World) -> None:
    je = await w.jel()
    result = await detect_ledger_duplicate_voucher(
      w.session, w.company, ledger_target(amount=8570.8695652, currency="EUR", amount_sek=None, exchange_rate=11.5)
    )
    assert result is not None
    assert result["journal_entry_id"] == je
    assert result["amount_verified"] is True

  async def test_does_not_flag_a_foreign_line_against_an_unrelated_same_magnitude_sek_voucher(self, w: World) -> None:
    await w.jel()
    result = await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target(amount=98565, currency="EUR", amount_sek=1133497.5, exchange_rate=11.5))
    assert result is None

  async def test_warns_rather_than_passing_when_a_foreign_line_has_no_rate_at_all(self, w: World) -> None:
    # The bank line sits ONE day from the voucher: without an amount comparison only date-adjacent vouchers are named.
    je = await w.jel()
    result = await detect_ledger_duplicate_voucher(
      w.session, w.company, ledger_target(date="2026-03-29", amount=8570.87, currency="EUR", amount_sek=None, exchange_rate=None)
    )
    assert result is not None
    assert result["journal_entry_id"] == je
    assert result["amount_verified"] is False
    assert result["unverified_reason"] == "transaction_missing_sek_value"
    # Still the leg's SEK figure, so no caller can print a foreign number as kr.
    assert result["amount"] == 98565

  async def test_does_not_name_a_voucher_days_away_when_the_amounts_cannot_be_compared(self, w: World) -> None:
    await w.jel()
    result = await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target(amount=8570.87, currency="EUR", amount_sek=None, exchange_rate=None))
    assert result is None

  async def test_still_verifies_a_sek_amount_match_across_the_full_7_day_window(self, w: World) -> None:
    je = await w.jel()
    result = await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target())
    assert result is not None
    assert result["journal_entry_id"] == je
    assert result["amount_verified"] is True

  async def test_returns_null_for_a_rateless_foreign_line_with_no_19xx_leg_in_the_window(self, w: World) -> None:
    result = await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target(amount=8570.87, currency="EUR", amount_sek=None, exchange_rate=None))
    assert result is None

  async def test_still_respects_direction_and_storno_filters_when_the_amount_cannot_be_verified(self, w: World) -> None:
    await w.jel(source_type="storno")
    result = await detect_ledger_duplicate_voucher(
      w.session, w.company, ledger_target(date="2026-03-30", amount=8570.87, currency="EUR", amount_sek=None, exchange_rate=None)
    )
    assert result is None

  async def test_leaves_a_sek_company_on_exactly_the_old_path(self, w: World) -> None:
    await w.jel(debit=90000)
    assert await detect_ledger_duplicate_voucher(w.session, w.company, ledger_target(currency=None)) is None


# ── detect_booking_duplicate (orchestrator) ─────────────────────────────────────────────────────────────────────


class TestDetectBookingDuplicate:
  async def test_returns_the_sibling_transaction_when_one_exists(self, w: World) -> None:
    sib = await w.sibling(await w.a142())
    result = await detect_booking_duplicate(w.session, w.company, target())
    assert result is not None
    assert result["transaction_id"] == sib

  async def test_falls_through_to_the_ledger_voucher_when_there_is_no_sibling_transaction(self, w: World) -> None:
    je = await w.jel()
    result = await detect_booking_duplicate(w.session, w.company, ledger_target())
    assert result is not None
    assert result["transaction_id"] is None
    assert result["journal_entry_id"] == je

  async def test_returns_null_when_neither_a_sibling_nor_a_voucher_matches(self, w: World) -> None:
    assert await detect_booking_duplicate(w.session, w.company, ledger_target()) is None

  async def test_propagates_exclusions_to_both_the_sibling_scan_and_the_ledger_scan(self, w: World) -> None:
    # A matching sibling AND a matching ledger voucher exist, both of this same batch (excluded).
    # The sibling's verifikat carries no 19xx leg (the TS's je-sib had no ledger lines in the scan).
    je_sib = await w.entry([("1510", 98565, 0), ("3001", 0, 98565)], entry_date=date(2026, 3, 26))
    sib = await w.sibling(je_sib, tx_date=date(2026, 3, 26), amount=98565)
    je = await w.jel()
    result = await detect_booking_duplicate(w.session, w.company, ledger_target(), {"excludeTransactionIds": [sib], "excludeJournalEntryIds": [je]})
    assert result is None


# ── Provider identity (crm#1271, crm#1277) ──────────────────────────────────────────────────────────────────────
# A Stripe payout carries several fee rows of the same öre, and two customers can pay the same price on the same day.
# Each row's external_id embeds Stripe's balance-transaction id, so two different ids are two movements.


class Stripe:
  def __init__(self, w: World, cash: UUID) -> None:
    self.w = w
    self.cash = cash

  def target(self, **over: Any) -> dict[str, Any]:
    return {
      "id": SELF,
      "date": "2026-10-12",
      "amount": -4.43,
      "currency": "SEK",
      "cash_account_id": str(self.cash),
      "external_id": "stripe_acct_A_txn_111_fee",
      "import_source": "stripe",
      "bank_connection_id": None,
      **over,
    }

  async def sibling(self, je: str | None = None, **over: Any) -> str:
    """A booked Stripe fee row; its default verifikat carries no 19xx or 1686 leg."""
    je = je or await self.w.entry([("6570", 4.43, 0), ("2890", 0, 4.43)], entry_date=date(2026, 10, 12))
    values = {
      "tx_date": date(2026, 10, 12),
      "amount": -4.43,
      "description": "Stripe-avgift",
      "cash_account_id": self.cash,
      "external_id": "stripe_acct_A_txn_222_fee",
      "import_source": "stripe",
      **over,
    }
    return await self.w.tx(journal_entry_id=UUID(je), **values)

  async def fee_leg(self, *, entry_date: date = date(2026, 10, 11), source_type: str = "manual") -> str:
    return await self.w.entry([("6570", 4.43, 0), ("1686", 0, 4.43)], entry_date=entry_date, source_type=source_type, description="Stripe-avgifter")


@pytest_asyncio.fixture
async def stripe(w: World) -> Stripe:
  return Stripe(w, await insert_cash_account(w.session, w.company, ledger_account="1686"))


class TestProviderIdentitySibling:
  async def test_does_not_flag_a_same_amount_stripe_sibling_under_a_different_balance_transaction_id(self, w: World, stripe: Stripe) -> None:
    await stripe.sibling()
    assert await detect_booked_duplicate_transaction(w.session, w.company, stripe.target()) is None

  async def test_does_not_flag_a_customer_payment_that_shares_its_amount_with_another_customers(self, w: World, stripe: Stripe) -> None:
    await stripe.sibling(amount=50.1, external_id="stripe_acct_A_txn_payB", description="Stripe-betalning B")
    result = await detect_booked_duplicate_transaction(w.session, w.company, stripe.target(amount=50.1, external_id="stripe_acct_A_txn_payA"))
    assert result is None

  async def test_still_flags_a_sibling_carrying_the_same_provider_id(self, w: World, stripe: Stripe) -> None:
    sib = await stripe.sibling(external_id="stripe_acct_A_txn_111_fee")
    result = await detect_booked_duplicate_transaction(w.session, w.company, stripe.target())
    assert result is not None
    assert result["transaction_id"] == sib

  async def test_skips_only_the_proven_distinct_sibling_and_still_flags_a_content_twin_from_another_channel(self, w: World, stripe: Stripe) -> None:
    await stripe.sibling(id_=uid(1))
    manual = await stripe.sibling(id_=uid(2), external_id=None, import_source="mcp")
    result = await detect_booked_duplicate_transaction(w.session, w.company, stripe.target())
    assert result is not None
    assert result["transaction_id"] == manual

  async def test_still_flags_a_re_imported_bank_file_duplicate_whose_synthetic_id_differs(self, w: World) -> None:
    sib = await w.sibling(await w.a142(), import_source="csv_generic_csv", external_id="generic_csv_aaaa")
    result = await detect_booked_duplicate_transaction(w.session, w.company, target(import_source="csv_generic_csv", external_id="generic_csv_bbbb"))
    assert result is not None
    assert result["transaction_id"] == sib

  async def test_still_flags_a_bank_feed_sibling_whose_content_derived_id_differs(self, w: World) -> None:
    connection = uuid4()
    sib = await w.sibling(await w.a142(), import_source="enable_banking", bank_connection_id=connection, external_id="eb_SE00_2025-12-19_-161600_1")
    result = await detect_booked_duplicate_transaction(
      w.session, w.company, target(import_source="enable_banking", bank_connection_id=str(connection), external_id="eb_SE00_2025-12-19_-161600_0")
    )
    assert result is not None
    assert result["transaction_id"] == sib

  async def test_still_flags_a_stripe_sibling_when_the_target_carries_no_identity(self, w: World, stripe: Stripe) -> None:
    sib = await stripe.sibling()
    bare = {"id": SELF, "date": "2026-10-12", "amount": -4.43, "currency": "SEK", "cash_account_id": str(stripe.cash)}
    result = await detect_booked_duplicate_transaction(w.session, w.company, bare)
    assert result is not None
    assert result["transaction_id"] == sib


class TestProviderIdentityLedger:
  async def test_still_flags_a_voucher_with_no_linked_transaction(self, w: World, stripe: Stripe) -> None:
    je = await stripe.fee_leg()
    result = await detect_ledger_duplicate_voucher(w.session, w.company, stripe.target())
    assert result is not None
    assert (result["journal_entry_id"], result["transaction_id"]) == (je, None)

  async def test_excludes_a_voucher_linked_to_another_stripe_booking_of_the_same_amount(self, w: World, stripe: Stripe) -> None:
    await stripe.sibling(await stripe.fee_leg(), tx_date=date(2026, 10, 11))
    assert await detect_ledger_duplicate_voucher(w.session, w.company, stripe.target()) is None

  async def test_still_returns_the_linked_twin_when_the_linking_row_comes_from_another_channel(self, w: World, stripe: Stripe) -> None:
    je = await stripe.fee_leg()
    manual = await stripe.sibling(je, tx_date=date(2026, 10, 11), external_id=None, import_source="mcp")
    result = await detect_ledger_duplicate_voucher(w.session, w.company, stripe.target())
    assert result is not None
    assert (result["journal_entry_id"], result["transaction_id"]) == (je, manual)


class TestProviderIdentityOrchestrator:
  async def test_clears_the_crm_1271_shape_end_to_end(self, w: World, stripe: Stripe) -> None:
    # Both halves see the other fee: the sibling scan as a booked sibling, the ledger scan as the voucher it is linked to.
    await stripe.sibling(await stripe.fee_leg(entry_date=date(2026, 10, 12), source_type="bank_transaction"))
    assert await detect_booking_duplicate(w.session, w.company, stripe.target()) is None


# ── Bank-feed and bank-file identity (crm#1312) ─────────────────────────────────────────────────────────────────
# Hundreds of Swish payments of one ticket price arrive through one bank feed. Two rows of one feed booked on different
# days, or carrying two bank ids, are two payments; copies the ids cannot separate and other channels still flag.

CSV_FILE: dict[str, Any] = {"import_source": "csv_nordea_business", "bank_connection_id": None, "provider_transaction_id": None}
OTHER_CHANNEL: dict[str, Any] = {**CSV_FILE, "external_id": "nordea_x"}


class Swish:
  def __init__(self, w: World, cash: UUID) -> None:
    self.w = w
    self.cash = cash
    self.connection = uuid4()

  def target(self, **over: Any) -> dict[str, Any]:
    return {
      "id": SELF,
      "date": "2026-10-15",
      "amount": 395,
      "currency": "SEK",
      "cash_account_id": str(self.cash),
      "external_id": "eb_SE00_2026-10-15_39500_3",
      "provider_transaction_id": "ref-new",
      "import_source": "enable_banking",
      "bank_connection_id": str(self.connection),
      **over,
    }

  async def leg(self) -> str:
    """A43: a samlingsverifikat with a 395 kr bank leg on 14 October."""
    return await self.w.entry([("1930", 395, 0), ("3001", 0, 395)], entry_date=date(2026, 10, 14), voucher_number=43, description="Swish-försäljning")

  async def booked(self, **over: Any) -> tuple[str, str]:
    """A bulk-booked row (anchored in transaction_voucher_links, not on the row) and its verifikat."""
    je = await self.leg()
    values = {
      "tx_date": date(2026, 10, 14),
      "amount": 395,
      "description": "Swish",
      "cash_account_id": self.cash,
      "external_id": "eb_SE00_2026-10-14_39500_3",
      "provider_transaction_id": "ref-old",
      "import_source": "enable_banking",
      "bank_connection_id": self.connection,
      **over,
    }
    tx = await self.w.tx(**values)
    await self.w.voucher_link(tx, je, allocated=395)
    return tx, je


@pytest_asyncio.fixture
async def swish(w: World) -> Swish:
  return Swish(w, await insert_cash_account(w.session, w.company, ledger_account="1930"))


class TestBankFeedIdentitySibling:
  async def test_does_not_flag_a_same_price_row_of_the_next_day_against_the_bulk_booked_batch(self, w: World, swish: Swish) -> None:
    await swish.booked()
    assert await detect_booked_duplicate_transaction(w.session, w.company, swish.target()) is None

  async def test_does_not_flag_a_same_day_row_of_the_second_batch_when_both_rows_carry_different_bank_ids(self, w: World, swish: Swish) -> None:
    await swish.booked(external_id="eb_SE00_2026-10-14_39500_2")
    same_day = swish.target(date="2026-10-14", external_id="eb_SE00_2026-10-14_39500_200")
    assert await detect_booked_duplicate_transaction(w.session, w.company, same_day) is None

  async def test_still_flags_a_stored_copy_of_a_repeated_bank_page(self, w: World, swish: Swish) -> None:
    # crm#1295: same day, same bank id.
    sib, je = await swish.booked(external_id="eb_SE00_2026-10-14_39500_2", provider_transaction_id="ref-a")
    copy = swish.target(date="2026-10-14", external_id="eb_SE00_2026-10-14_39500_9", provider_transaction_id="ref-a")
    result = await detect_booked_duplicate_transaction(w.session, w.company, copy)
    assert result is not None
    assert (result["transaction_id"], result["journal_entry_id"]) == (sib, je)

  async def test_still_flags_an_entry_the_bank_re_dated_under_one_bank_id(self, w: World, swish: Swish) -> None:
    # crm#2024: external-id.test.ts's case (banking.delta.12), through the guard: two dates, one bank id, one entry.
    sib, _ = await swish.booked(provider_transaction_id="ref-a")
    result = await detect_booked_duplicate_transaction(w.session, w.company, swish.target(provider_transaction_id="ref-a"))
    assert result is not None
    assert result["transaction_id"] == sib

  async def test_still_flags_the_same_movement_from_another_channel(self, w: World, swish: Swish) -> None:
    sib, _ = await swish.booked(**OTHER_CHANNEL)
    result = await detect_booked_duplicate_transaction(w.session, w.company, swish.target())
    assert result is not None
    assert result["transaction_id"] == sib

  async def test_still_flags_a_row_of_a_reconnected_bank_a_day_apart(self, w: World, swish: Swish) -> None:
    sib, _ = await swish.booked(bank_connection_id=uuid4())
    result = await detect_booked_duplicate_transaction(w.session, w.company, swish.target())
    assert result is not None
    assert result["transaction_id"] == sib

  async def test_does_not_flag_another_row_of_the_same_uploaded_file_and_still_flags_a_second_upload(self, w: World, swish: Swish) -> None:
    upload, earlier = uuid4(), uuid4()
    row = swish.target(**CSV_FILE, external_id="nordea_bbbb", bank_file_import_id=str(upload))
    sib, _ = await swish.booked(**CSV_FILE, external_id="nordea_aaaa", bank_file_import_id=upload)
    assert await detect_booked_duplicate_transaction(w.session, w.company, row) is None
    async with replica(w.session):
      await w.session.execute(text("UPDATE transactions SET bank_file_import_id = :f WHERE id = :id"), {"f": earlier, "id": UUID(sib)})
    result = await detect_booked_duplicate_transaction(w.session, w.company, row)
    assert result is not None
    assert result["transaction_id"] == sib


class TestBulkLinksLedger:
  async def test_excludes_a_voucher_whose_bank_leg_is_bulk_linked_to_another_payment(self, w: World, swish: Swish) -> None:
    await swish.booked()
    assert await detect_ledger_duplicate_voucher(w.session, w.company, swish.target()) is None

  async def test_returns_the_bulk_linked_twin_when_the_linked_row_is_the_same_movement_from_another_channel(self, w: World, swish: Swish) -> None:
    sib, je = await swish.booked(**OTHER_CHANNEL)
    result = await detect_ledger_duplicate_voucher(w.session, w.company, swish.target())
    assert result is not None
    assert (result["journal_entry_id"], result["transaction_id"]) == (je, sib)

  async def test_still_flags_the_same_voucher_when_nothing_is_linked_to_it(self, w: World, swish: Swish) -> None:
    je = await swish.leg()
    result = await detect_ledger_duplicate_voucher(w.session, w.company, swish.target())
    assert result is not None
    assert (result["journal_entry_id"], result["transaction_id"]) == (je, None)


class TestBankFeedIdentityOrchestrator:
  async def test_clears_the_crm_1312_shape_end_to_end(self, w: World, swish: Swish) -> None:
    # The bulk link holds the voucher's whole 395 kr, so the covering check finds no unlinked part either.
    await swish.booked()
    assert await detect_booking_duplicate(w.session, w.company, swish.target()) is None


class TestABankRowVerifikatWhoseLinkHasNotLanded:
  """2026-10-29: one Stripe-fee verifikat booked from its own bank row, but not (yet) linked from it, read as a
  ledger-only orphan, and every other fee of the same öre within the week was refused as its duplicate."""

  @staticmethod
  async def voucher(w: World, source_id: str) -> str:
    return await w.entry(
      [("6570", 2.79, 0), ("1930", 0, 2.79)],
      entry_date=date(2026, 8, 9),
      voucher_number=349,
      source_type="bank_transaction",
      source_id=source_id,
      description="Stripe-avgift",
    )

  @staticmethod
  def fee(cash: UUID) -> dict[str, Any]:
    return {
      "id": SELF,
      "date": "2026-08-09",
      "amount": -2.79,
      "currency": "SEK",
      "cash_account_id": str(cash),
      "external_id": "stripe_acct_1_txn_B",
      "import_source": "stripe",
    }

  @staticmethod
  async def source_row(w: World, cash: UUID, **over: Any) -> str:
    values = {"external_id": "stripe_acct_1_txn_A", "import_source": "stripe", **over}
    return await w.tx(tx_date=date(2026, 8, 9), amount=-2.79, cash_account_id=cash, **values)

  async def test_does_not_call_it_a_duplicate_of_another_bank_row_its_ids_prove_distinct(self, w: World, swish: Swish) -> None:
    await self.voucher(w, await self.source_row(w, swish.cash))
    assert await detect_ledger_duplicate_voucher(w.session, w.company, self.fee(swish.cash)) is None

  async def test_returns_it_as_the_twin_when_its_bank_row_is_the_same_movement_from_another_channel(self, w: World, swish: Swish) -> None:
    source = await self.source_row(w, swish.cash, import_source="csv_generic_csv", external_id="csv_1")
    je = await self.voucher(w, source)
    result = await detect_ledger_duplicate_voucher(w.session, w.company, self.fee(swish.cash))
    assert result is not None
    assert (result["journal_entry_id"], result["transaction_id"]) == (je, source)

  async def test_still_flags_a_verifikat_booked_from_this_very_row(self, w: World, swish: Swish) -> None:
    je = await self.voucher(w, SELF)
    result = await detect_ledger_duplicate_voucher(w.session, w.company, self.fee(swish.cash))
    assert result is not None
    assert (result["journal_entry_id"], result["transaction_id"]) == (je, None)

  async def test_judges_it_as_before_when_its_bank_row_cannot_be_read(self, w: World, swish: Swish) -> None:
    je = await self.voucher(w, str(uuid4()))
    result = await detect_ledger_duplicate_voucher(w.session, w.company, self.fee(swish.cash))
    assert result is not None
    assert result["journal_entry_id"] == je
