"""Port of src/lib/invoices/__tests__/customer-invoice-ingest-matcher.test.ts (6): a row whose reference names its invoice exactly is
booked when the company's auto_book_customer_payments is on, and gets today's hint when it is off or the booking is refused."""

from typing import Any, cast

import pytest
from api.invoices import customer_invoice_ingest_matcher as matcher_module
from api.invoices.customer_invoice_ingest_matcher import CUSTOMER_INVOICE_INGEST_MATCHER as MATCHER
from api.tests.banking.ingest_world import IngestLog
from api.tests.fixtures.bankgiro_parts import customer_invoice
from api.transactions.ingest_matcher import IngestBatch, IngestClaims, IngestPools, IngestRow

pytestmark = pytest.mark.asyncio

INVOICE = customer_invoice("inv-a", "202600425", 1000)


class World:
  def __init__(self) -> None:
    self.switch: Any = True
    self.booking: dict[str, Any] = {"ok": True, "journalEntryId": "je-1", "invoiceStatus": "paid"}
    self.booked: list[Any] = []
    self.reads = 0
    self.updates: list[Any] = []
    self.logged: list[Any] = []

  def batch(self) -> IngestBatch:
    async def pool() -> dict[str, Any]:
      return {"invoices": [INVOICE]}

    async def update(_id: str, values: Any) -> None:
      self.updates.append(dict(values))

    async def log_match(*args: Any) -> None:
      self.logged.append(args)

    return IngestBatch(
      session=cast(Any, None),
      company_id="company-1",
      user_id="user-1",
      options={},
      log=IngestLog([]),
      result=cast(Any, {"auto_matched_invoices": 0}),
      claims=IngestClaims(),
      pools=IngestPools(customer_invoices=pool, supplier_invoices=[]),
      update_transaction=update,
      log_match=log_match,
    )

  async def prepare(self, batch: IngestBatch) -> Any:
    assert MATCHER.prepare is not None
    return await MATCHER.prepare(batch)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
  w = World()

  async def read(_session: Any, _company_id: Any) -> bool:
    w.reads += 1
    if isinstance(w.switch, Exception):
      raise w.switch
    return w.switch

  async def book(_session: Any, company_id: Any, user_id: Any, _log: Any, tx: Any, invoice: Any) -> dict[str, Any]:
    w.booked.append((company_id, user_id, tx["id"], invoice["id"]))
    return w.booking

  monkeypatch.setattr(matcher_module, "read_customer_payment_auto_book", read)
  monkeypatch.setattr(matcher_module, "auto_book_customer_payment", book)
  return w


def row(reference: str | None) -> IngestRow:
  tx = {"id": "tx-1", "amount": 1000, "currency": "SEK", "date": "2026-11-20", "reference": reference, "description": "Inbetalning", "merchant_name": None}
  return IngestRow(tx=tx, raw={}, reread=False)


async def test_books_a_row_whose_ocr_names_its_invoice_when_the_switch_is_on(world: World) -> None:
  batch = world.batch()
  assert await MATCHER.match(batch, await world.prepare(batch), row("202600425")) == "explained"
  assert world.booked == [("company-1", "user-1", "tx-1", "inv-a")]
  assert batch.result == {"auto_matched_invoices": 1, "auto_booked_payments": 1}
  assert batch.claims.has("customer_invoice", "inv-a")
  # Booked, so no hint and no suggestion log.
  assert (world.updates, world.logged) == ([], [])


@pytest.mark.parametrize(
  ("switch", "booking", "attempts"),
  [
    pytest.param(False, {"ok": True}, 0, id="hints as today when the switch is off"),
    pytest.param(True, {"ok": False, "code": "MATCH_INVOICE_UNATTENDED_FILED_VAT_PERIOD"}, 1, id="hints when the booking is refused"),
    pytest.param(RuntimeError("down"), {"ok": True}, 0, id="reads an unreadable switch as off"),
  ],
)
async def test_hints(world: World, switch: Any, booking: dict[str, Any], attempts: int) -> None:
  world.switch, world.booking = switch, booking
  batch = world.batch()
  assert await MATCHER.match(batch, await world.prepare(batch), row("202600425")) == "explained"
  assert len(world.booked) == attempts
  assert world.updates == [{"potential_invoice_id": "inv-a"}]
  assert batch.result == {"auto_matched_invoices": 1}


async def test_only_hints_a_row_matched_by_amount_or_by_a_reference_in_a_message(world: World) -> None:
  batch = world.batch()
  state = await world.prepare(batch)
  await MATCHER.match(batch, state, row(None))
  await MATCHER.match(world.batch(), state, row("Faktura 202600425"))
  assert world.booked == []
  assert world.updates[0] == {"potential_invoice_id": "inv-a"}


async def test_reads_the_switch_once_per_batch_and_only_for_a_row_it_could_book(world: World) -> None:
  world.switch = False
  batch = world.batch()
  state = await world.prepare(batch)
  await MATCHER.match(batch, state, row(None))
  assert world.reads == 0
  await MATCHER.match(world.batch(), state, row("202600425"))
  await MATCHER.match(world.batch(), state, row("202600425"))
  assert world.reads == 1
