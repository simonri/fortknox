"""Port of src/lib/collections/__tests__/settlement-reversal.test.ts: a reversed payout voucher hands its payout back."""

import itertools
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices.collections_rows import Row, insert_row, read_row
from api.invoices.collections_settlement_reversal import SETTLEMENT_VOUCHER_REVERSED, release_settlement_after_reversal
from api.models.platform import CollectionSettlement, CollectionSettlementLine
from api.models.user import User
from api.tests.fixtures.pg import Line, insert_posted_journal_entry
from api.tests.invoicing import test_collected_payments as collected_payments
from api.tests.invoicing.test_collected_payments import World, assert_matches
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BOOKED_AT = datetime(2026, 10, 2, 8, tzinfo=UTC)
_numbers = itertools.count(7000)


class Payout:
  """A booked payout: its voucher, its line and the collected payment it settled."""

  def __init__(self, world: World) -> None:
    self.world = world

  async def create(self, ref: str) -> "Payout":
    w = self.world
    lines = [Line("1930", debit_amount=1000), Line("1689", credit_amount=1000)]
    kwargs: dict[str, Any] = {"entry_date": date(2026, 10, 2), "voucher_number": next(_numbers), "source_type": "collection_settlement"}
    self.entry = str(await insert_posted_journal_entry(w.session, w.seeded, lines=lines, **kwargs))
    settlement = {
      "company_id": str(w.company),
      "connection_id": w.connection,
      "provider_settlement_ref": ref,
      "payment_date": "2026-10-02",
      "amount": 1000,
      "currency": "SEK",
      "provider_status_ok": True,
      "status": "booked",
      "journal_entry_id": self.entry,
      "booked_at": BOOKED_AT,
      "booked_by": str(w.user),
      "document_attachment_id": await w.document(f"{ref}.pdf"),
      "provider_acknowledged_at": BOOKED_AT,
    }
    self.settlement = (await insert_row(w.session, CollectionSettlement, settlement))["id"]
    line = {"company_id": str(w.company), "settlement_id": self.settlement, "position": 0, "kind": "principal", "in_payout": True, "recipient": "creditor"}
    self.line = (await insert_row(w.session, CollectionSettlementLine, {**line, "amount": 1000, "provider_type": "p", "booked": True}))["id"]
    voucher = await w.voucher()
    self.collected = await w.collected(
      provider_payment_ref=f"pay-{ref}",
      status="booked",
      booked_at=BOOKED_AT,
      journal_entry_id=voucher,
      invoice_payment_id=await w.payment_row(voucher, f"pay-{ref}"),
      settlement_id=self.settlement,
    )
    return self

  async def rows(self) -> tuple[Row, Row, Row]:
    """The settlement, its line and its collected payment."""
    found = [
      await read_row(self.world.session, f"SELECT * FROM {table} WHERE id = CAST(:i AS uuid)", i=row_id)
      for table, row_id in (
        ("collection_settlements", self.settlement),
        ("collection_settlement_lines", self.line),
        ("collection_collected_payments", self.collected),
      )
    ]
    settlement, line, payment = found
    assert settlement and line and payment
    return settlement, line, payment


@pytest_asyncio.fixture
async def world(session: AsyncSession, user: User) -> World:
  return await collected_payments.world.__wrapped__(session, user)  # type: ignore[attr-defined, no-any-return]


async def test_returns_the_payout_of_a_reversed_voucher_to_a_person_untied_from_its_collected_payments(world: World) -> None:
  payout, other = await Payout(world).create("stl-1"), await Payout(world).create("stl-2")
  before = await other.rows()
  bank_row = await world.session.scalar(
    text("""
      INSERT INTO transactions (user_id, company_id, date, description, amount, currency)
      VALUES (:u, :c, '2026-10-02', 'Utbetalning', 1000, 'SEK') RETURNING id
    """),
    {"u": world.user, "c": world.company},
  )
  await world.set("collection_settlements", payout.settlement, bank_transaction_id=bank_row)
  assert await release_settlement_after_reversal(world.session, world.company, payout.entry) == {"released": True}

  settlement, line, payment = await payout.rows()
  assert_matches(settlement, {"status": "needs_mapping", "needs_mapping_reason": SETTLEMENT_VOUCHER_REVERSED})
  cleared = ("journal_entry_id", "booked_at", "booked_by", "document_attachment_id", "provider_acknowledged_at", "booking_lease_until", "bank_transaction_id")
  assert {key: settlement[key] for key in cleared} == dict.fromkeys(cleared)
  assert line["booked"] is False
  assert (payment["settlement_id"], payment["status"]) == (None, "booked")
  # Another payout is left alone.
  assert await other.rows() == before


async def test_does_nothing_for_a_voucher_that_is_no_payout_or_another_companys(world: World) -> None:
  payout = await Payout(world).create("stl-1")
  before = await payout.rows()
  assert await release_settlement_after_reversal(world.session, world.company, await world.voucher()) == {"released": False}
  assert await release_settlement_after_reversal(world.session, uuid4(), payout.entry) == {"released": False}
  assert await payout.rows() == before


async def test_never_raises_into_the_reversal_that_already_happened(world: World) -> None:
  payout = await Payout(world).create("stl-1")
  before = await payout.rows()
  await world.session.execute(text("ALTER TABLE collection_settlement_lines RENAME COLUMN booked TO booked_gone"))
  assert await release_settlement_after_reversal(world.session, world.company, UUID(payout.entry).hex) == {"released": False}
  await world.session.execute(text("ALTER TABLE collection_settlement_lines RENAME COLUMN booked_gone TO booked"))
  # The session stays usable, and nothing was half done.
  assert await payout.rows() == before
