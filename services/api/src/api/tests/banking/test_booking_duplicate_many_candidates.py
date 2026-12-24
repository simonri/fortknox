"""Port of src/lib/transactions/__tests__/booking-duplicate-many-candidates.test.ts (7): the booking-time duplicate guard
(api.transactions.booking_duplicate) when the window holds many same-amount rows: a price many customers pay, many Swish
payments of one ticket price.

Accounted read the links in slices of 100 ids because a gateway refuses a long GET URL. The port keeps the slices, so a
slice that fails answers as it did; the TS's "requests the gateway takes" are the id lists the reads were handed. The
TS's page of 1 000 rows does not exist here (one SELECT per slice), so that case pins the outcome.
"""

from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.tests.banking.conftest import replica
from api.tests.banking.test_booking_duplicate_detection import World, capture_warnings
from api.transactions import booking_duplicate
from api.transactions.booking_duplicate import detect_booked_duplicate_transaction, detect_ledger_duplicate_voucher
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def uid(n: int, prefix: str) -> str:
  return f"{prefix}-0000-4000-8000-{n:012d}"


TARGET = uid(1, "ffffffff")
BULK_ENTRY = uid(9999, "eeeeeeee")
INCOMING = {"id": TARGET, "date": "2026-03-20", "amount": 299, "currency": "SEK", "cash_account_id": None, "settlement_account": "1930"}
OUTGOING = {"id": TARGET, "date": "2026-03-20", "amount": -50, "currency": "SEK", "cash_account_id": None}


class Reads:
  """The id lists the link reads were handed per table, and the read to refuse (`{table: nth}`, 0 for every one)."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch, refuse: dict[str, int] | None = None) -> None:
    self.sizes: dict[str, list[int]] = {}
    real = booking_duplicate._rows_by_ids

    async def read(session: Any, company_id: Any, columns: str, table: str, id_column: str, ids: list[str]) -> Any:
      sizes = self.sizes.setdefault(table, [])
      sizes.append(len(ids))
      if refuse and table in refuse and refuse[table] in (0, len(sizes)):
        return None
      return await real(session, company_id, columns, table, id_column, ids)

    monkeypatch.setattr(booking_duplicate, "_rows_by_ids", read)


@pytest.fixture
def w(session: AsyncSession, company: UUID, user: User) -> World:
  return World(session, company, user)


async def run(w: World, sql: str, **params: Any) -> None:
  async with replica(w.session):
    await w.session.execute(text(sql), {"c": w.company, "u": w.user.id, **params})


async def entries(w: World, first: int, last: int, *, prefix: str = "eeeeeeee", day: str = "2026-03-20", number: int | None = None) -> None:
  """Posted verifikat `first`..`last` on `day`."""
  period = await w.period(2026)
  await run(
    w,
    """
      INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, entry_date, description, source_type, status, voucher_series, voucher_number)
      SELECT CAST(:prefix || '-0000-4000-8000-' || lpad(n::text, 12, '0') AS uuid), :u, :c, :p, CAST(CAST(:day AS text) AS date), 'Inbetalning ' || n,
             'invoice_paid', 'posted', 'A', coalesce(CAST(:number AS int), n)
        FROM generate_series(CAST(:first AS int), CAST(:last AS int)) n
    """,
    p=period,
    prefix=prefix,
    day=day,
    number=number,
    first=first,
    last=last,
  )


async def paid_verifikat(w: World, count: int, orphan: int | None = None) -> None:
  """`count` posted verifikat of 299 kr on 1930 on the target's day, each paid by a customer through a bank row (an
  invoice payment that names it). The `orphan` has no payment and sits five days off."""
  await entries(w, 1, count)
  if orphan:
    await run(w, "UPDATE journal_entries SET entry_date = DATE '2026-03-25' WHERE id = CAST(:id AS uuid)", id=uid(orphan, "eeeeeeee"))
  await run(
    w,
    """
      INSERT INTO journal_entry_lines (id, journal_entry_id, account_number, debit_amount, credit_amount, sort_order)
      SELECT gen_random_uuid(), e.id, l.account, l.debit, l.credit, l.pos
        FROM journal_entries e CROSS JOIN (VALUES ('1930', 299, 0, 0), ('1510', 0, 299, 1)) l(account, debit, credit, pos)
       WHERE e.company_id = :c
    """,
  )
  await run(
    w,
    """
      INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, transaction_id, journal_entry_id)
      SELECT :u, :c, gen_random_uuid(), DATE '2026-03-20', 299, gen_random_uuid(), e.id
        FROM journal_entries e WHERE e.company_id = :c AND e.id IS DISTINCT FROM CAST(:orphan AS uuid)
    """,
    orphan=uid(orphan, "eeeeeeee") if orphan else None,
  )


class TestLedgerManySameAmountVerifikat:
  async def test_reads_the_links_of_250_candidates_in_slices_and_calls_none_of_them_a_duplicate(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await paid_verifikat(w, 250)
    reads = Reads(monkeypatch)
    assert await detect_ledger_duplicate_voucher(w.session, w.company, INCOMING) is None
    assert reads.sizes["invoice_payments"] == [100, 100, 50]
    assert max(max(sizes) for sizes in reads.sizes.values()) == 100

  async def test_finds_the_one_unlinked_verifikat_among_250_though_it_sits_farther_off(self, w: World) -> None:
    await paid_verifikat(w, 250, 250)
    twin = await detect_ledger_duplicate_voucher(w.session, w.company, INCOMING)
    assert twin is not None
    assert (twin["journal_entry_id"], twin["voucher_label"], twin["transaction_id"]) == (uid(250, "eeeeeeee"), "A250", None)

  async def test_fails_open_out_loud_when_a_slice_of_the_links_cannot_be_read(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await paid_verifikat(w, 250, 250)
    Reads(monkeypatch, {"invoice_payments": 2})
    warnings = capture_warnings(monkeypatch)
    assert await detect_ledger_duplicate_voucher(w.session, w.company, INCOMING) is None
    assert warnings == ["ledger duplicate links unreadable: no duplicate warning shown"]


async def swish(w: World, first: int, last: int, day: str) -> None:
  """Bank rows of 50 kr with no verifikat pointer of their own: their anchor is a voucher link."""
  await run(
    w,
    """
      INSERT INTO transactions (id, user_id, company_id, date, amount, currency, description, import_source)
      SELECT CAST('cccccccc-0000-4000-8000-' || lpad(n::text, 12, '0') AS uuid), :u, :c, CAST(CAST(:day AS text) AS date), -50, 'SEK', 'Swish', 'manual'
        FROM generate_series(CAST(:first AS int), CAST(:last AS int)) n
    """,
    first=first,
    last=last,
    day=day,
  )


async def links(w: World, *, first_tx: int, last_tx: int, je: str = BULK_ENTRY, prefix: str = "11111111") -> None:
  await run(
    w,
    """
      INSERT INTO transaction_voucher_links (id, user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
      SELECT CAST(:prefix || '-0000-4000-8000-' || lpad(n::text, 12, '0') AS uuid), :u, :c,
             CAST('cccccccc-0000-4000-8000-' || lpad(n::text, 12, '0') AS uuid), CAST(:je AS uuid), -50, 'bank_line'
        FROM generate_series(CAST(:first AS int), CAST(:last AS int)) n
    """,
    prefix=prefix,
    je=je,
    first=first_tx,
    last=last_tx,
  )


class TestSiblingsManyBulkBooked:
  async def test_reads_the_anchors_of_300_siblings_in_slices_and_flags_the_closest_booked_one(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await entries(w, 9999, 9999, number=7)
    await swish(w, 1, 299, "2026-03-18")
    await swish(w, 300, 300, "2026-03-20")
    await links(w, first_tx=1, last_tx=300)
    reads = Reads(monkeypatch)
    twin = await detect_booked_duplicate_transaction(w.session, w.company, OUTGOING)
    assert twin is not None
    assert (twin["transaction_id"], twin["journal_entry_id"], twin["voucher_label"]) == (uid(300, "cccccccc"), BULK_ENTRY, "A7")
    assert reads.sizes["transaction_voucher_links"] == [100, 100, 100]

  async def test_split_rows_with_over_1000_links_do_not_hide_another_siblings_anchor(self, w: World) -> None:
    # Three split rows, booked across 499, 499 and 3 verifikat; the closest sibling's one anchor sorts after them.
    await entries(w, 9999, 9999)
    await swish(w, 1, 3, "2026-03-17")
    await swish(w, 4, 4, "2026-03-20")
    for k, count in enumerate([499, 499, 3]):
      first = k * 1000 + 1
      await entries(w, first, first + count - 1, prefix="dddddddd")
      await run(
        w,
        """
          INSERT INTO transaction_voucher_links (id, user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
          SELECT CAST('10000000-0000-4000-8000-' || lpad(n::text, 12, '0') AS uuid), :u, :c, CAST(:tx AS uuid),
                 CAST('dddddddd-0000-4000-8000-' || lpad(n::text, 12, '0') AS uuid), -0.1, 'bank_line'
            FROM generate_series(CAST(:first AS int), CAST(:last AS int)) n
        """,
        tx=uid(k + 1, "cccccccc"),
        first=first,
        last=first + count - 1,
      )
    await links(w, first_tx=4, last_tx=4, prefix="f0000000")
    twin = await detect_booked_duplicate_transaction(w.session, w.company, OUTGOING)
    assert twin is not None
    assert (twin["transaction_id"], twin["journal_entry_id"]) == (uid(4, "cccccccc"), BULK_ENTRY)

  async def test_decides_on_the_anchors_it_read_out_loud_when_a_slice_of_them_cannot_be_read(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    # One row is booked through its own pointer; the bulk rows are anchored only in transaction_voucher_links, and their
    # second slice cannot be read. A missing anchor can only hide a sibling, never make one.
    own = uid(1, "22222222")
    await entries(w, 9999, 9999, number=7)
    await entries(w, 1, 1, prefix="22222222", number=8)
    await swish(w, 9000, 9000, "2026-03-20")
    await run(w, "UPDATE transactions SET journal_entry_id = CAST(:je AS uuid) WHERE id = CAST(:id AS uuid)", je=own, id=uid(9000, "cccccccc"))
    await swish(w, 1, 300, "2026-03-18")
    await links(w, first_tx=1, last_tx=300)
    Reads(monkeypatch, {"transaction_voucher_links": 2})
    warnings = capture_warnings(monkeypatch)
    twin = await detect_booked_duplicate_transaction(w.session, w.company, OUTGOING)
    assert twin is not None
    assert (twin["transaction_id"], twin["journal_entry_id"], twin["voucher_label"]) == (uid(9000, "cccccccc"), own, "A8")
    assert warnings == ["sibling anchors partly unreadable: deciding on the anchors read"]

  async def test_keeps_the_anchors_of_the_reads_that_succeed_when_another_read_of_the_same_slice_fails(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await entries(w, 9999, 9999, number=7)
    await swish(w, 1, 149, "2026-03-18")
    await swish(w, 150, 150, "2026-03-20")
    await links(w, first_tx=1, last_tx=150)
    Reads(monkeypatch, {"invoice_payments": 0})
    warnings = capture_warnings(monkeypatch)
    twin = await detect_booked_duplicate_transaction(w.session, w.company, OUTGOING)
    assert twin is not None
    assert (twin["transaction_id"], twin["journal_entry_id"]) == (uid(150, "cccccccc"), BULK_ENTRY)
    assert set(warnings) == {"sibling anchors partly unreadable: deciding on the anchors read"}
