"""Port of src/lib/transactions/__tests__/match-batch-fx.test.ts (9): the dry run of a batch that takes a foreign invoice
reads what the ledger carries as the RPC does under its locks, so the staged verifikat is the one approval posts, and it
answers the RPC's limit before a staged booking waits for an approval that cannot post.

document_carried_sek answers what a case says and records its calls; the bank row, the invoices and the issue verifikat are
database rows. The lines that need the preview to read `carried_sek` are strict behind_pin on batch-allocation-preview.ts
(invoicing.delta.13); TestCarriedSekReachesThePreview holds the door's half of them until then."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.documents import carried_sek as document_ledger
from api.invoices import service as invoices_service
from api.invoices.sale_first import SaleFirstBatchPlan, SaleFirstPlan
from api.tests.banking.conftest import replica
from api.tests.banking.match_batch_world import BatchWorld, customer, supplier, world
from api.tests.ledger.conftest import insert_entry, insert_period
from api.tests.port_manifest import behind_pin

pytestmark = pytest.mark.asyncio
__all__ = ["world"]

READS_CARRIED = behind_pin("files", "src/lib/invoices/batch-allocation-preview.ts", "the preview reads carried_sek")
FOREIGN = {"currency": "EUR", "exchange_rate": Decimal("11.123")}
CARRIED = {"ok": True, "sek": Decimal("1965.44")}


class Ledger:
  def __init__(self) -> None:
    self.answer: dict[str, Any] | None = None
    self.calls: list[tuple[str, str]] = []


@pytest.fixture
def ledger(monkeypatch: pytest.MonkeyPatch) -> Ledger:
  asked = Ledger()

  async def carried(_session: Any, _company: UUID, side: str, document_id: UUID) -> Any:
    asked.calls.append((side, str(document_id)))
    return asked.answer

  monkeypatch.setattr(document_ledger, "document_carried_sek", carried)
  return asked


async def foreign_invoice(world: BatchWorld, side: str) -> str:
  return await (world.invoice(176.7, **FOREIGN) if side == "customer" else world.supplier_invoice(176.7, **FOREIGN))


async def dry_run(world: BatchWorld, side: str, invoice_id: str, amount: Any) -> Any:
  tx_id = await world.row(amount if side == "customer" else -amount, date(2026, 6, 5))
  allocation = customer(invoice_id, amount) if side == "customer" else supplier(invoice_id, amount)
  return await world.run(tx_id, [allocation], dry_run=True)


def rows(outcome: Any) -> list[tuple[str, float, float]]:
  assert outcome.ok, outcome
  return [(line["account_number"], float(line["debit"]), float(line["credit"])) for line in outcome.preview["expected_lines"]]


def registration_plan(invoice_id: str) -> dict[str, Any]:
  plan = {"ok": True, "required": True, "supplierInvoiceId": invoice_id, "entry": {"lines": []}, "payableSek": CARRIED["sek"]}
  return {"ok": True, "plans": [{**plan, "createsAccrualSchedules": False}]}


def sale_plan(invoice_id: str) -> SaleFirstBatchPlan:
  return SaleFirstBatchPlan([SaleFirstPlan(required=True, invoice_id=invoice_id, entry={"lines": []}, receivable_sek=Decimal("1965.44"))])


class TestTheDryRunOfABatchWithAForeignInvoice:
  @READS_CARRIED
  async def test_shows_the_clearing_of_what_1510_carries_not_the_remainder_at_the_rate(self, world: BatchWorld, ledger: Ledger) -> None:
    ledger.answer, invoice = CARRIED, await foreign_invoice(world, "customer")
    assert rows(await dry_run(world, "customer", invoice, 1970)) == [("1510", 0, 1965.44), ("3960", 0, 4.56), ("1930", 1970, 0)]
    assert ledger.calls == [("customer", invoice)]

  @READS_CARRIED
  async def test_shows_the_clearing_of_what_2440_carries_on_a_supplier_invoice(self, world: BatchWorld, ledger: Ledger) -> None:
    ledger.answer, invoice = CARRIED, await foreign_invoice(world, "supplier")
    assert rows(await dry_run(world, "supplier", invoice, 1970))[0] == ("2440", 1965.44, 0)
    assert ledger.calls == [("supplier", invoice)]

  async def test_falls_back_to_the_remainder_at_the_rate_when_the_ledger_cannot_say_as_the_rpc_does(self, world: BatchWorld, ledger: Ledger) -> None:
    ledger.answer, invoice = {"ok": False, "reason": "payment_voucher_shared"}, await foreign_invoice(world, "customer")
    assert rows(await dry_run(world, "customer", invoice, 1970))[0] == ("1510", 0, 1965.43)
    assert ledger.calls == [("customer", invoice)]

  @READS_CARRIED
  async def test_a_registration_booked_first_says_what_it_will_leave_on_2440(self, world: BatchWorld, ledger: Ledger) -> None:
    invoice = await foreign_invoice(world, "supplier")
    world.registration_plan = registration_plan(invoice)
    assert rows(await dry_run(world, "supplier", invoice, 1970))[0] == ("2440", 1965.44, 0)
    assert ledger.calls == []

  @READS_CARRIED
  async def test_a_sale_booked_first_says_what_it_will_leave_on_1510(self, world: BatchWorld, ledger: Ledger) -> None:
    invoice = await foreign_invoice(world, "customer")
    world.sale_plan = sale_plan(invoice)
    assert rows(await dry_run(world, "customer", invoice, 1970))[0] == ("1510", 0, 1965.44)

  async def test_refuses_an_amount_past_the_limit_from_the_booked_sek_as_approval_would(self, world: BatchWorld, ledger: Ledger) -> None:
    ledger.answer, invoice = CARRIED, await foreign_invoice(world, "customer")
    outcome = await dry_run(world, "customer", invoice, 2200)
    assert (outcome.ok, outcome.code) == (False, "BATCH_FX_DEVIATION_TOO_LARGE")
    assert outcome.details == {"invoice_id": invoice, "allocation_amount": 2200, "expected_sek": Decimal("1965.44")}


async def kronor_invoice(world: BatchWorld, *, booked: bool) -> str:
  """#119 (migration 20261119090000): an invoice of 12 500,25 whose issue verifikat put 1510 at the rounded "Att betala"
  and the öre on 3740; or one with no verifikat."""
  issue: UUID | None = None
  if booked:
    async with replica(world.session):
      period = await insert_period(world.session, world.company, world.user.id)
      lines = [("1510", 12500, 0), ("3740", 0.25, 0), ("3001", 0, 12500.25)]
      issue, _ = await insert_entry(world.session, world.company, world.user.id, period, lines, entry_date=date(2026, 5, 1))
  return await world.invoice(12500.25, journal_entry_id=issue)


class TestTheDryRunOfABatchWithAKronorInvoiceWhoseIssueVerifikatBookedTheOre:
  @READS_CARRIED
  async def test_shows_1510_cleared_at_what_it_carries_and_no_second_oresavrundning(self, world: BatchWorld, ledger: Ledger) -> None:
    ledger.answer, invoice = {"ok": True, "sek": Decimal(12500)}, await kronor_invoice(world, booked=True)
    assert rows(await dry_run(world, "customer", invoice, 12500)) == [("1510", 0, 12500), ("1930", 12500, 0)]
    assert ledger.calls == [("customer", invoice)]

  async def test_an_invoice_without_a_verifikat_costs_no_read_and_keeps_the_whole_remainder_on_1510(self, world: BatchWorld, ledger: Ledger) -> None:
    ledger.answer, invoice = {"ok": True, "sek": Decimal(12500)}, await kronor_invoice(world, booked=False)
    assert rows(await dry_run(world, "customer", invoice, 12500)) == [("1510", 0, 12500.25), ("3740", 0.25, 0), ("1930", 12500, 0)]
    assert ledger.calls == []

  async def test_a_supplier_invoice_in_kronor_costs_no_read(self, world: BatchWorld, ledger: Ledger) -> None:
    ledger.answer, invoice = {"ok": True, "sek": Decimal(12500)}, await world.supplier_invoice(12500.25)
    assert rows(await dry_run(world, "supplier", invoice, 12500))[0] == ("2440", 12500.25, 0)
    assert ledger.calls == []


class TestCarriedSekReachesThePreview:
  """Not cases of the TS suite: what match_batch hands build_batch_allocation_preview for the five cases above whose lines
  wait for it, so the door's reads are held while they are behind the pin."""

  @pytest.mark.parametrize(
    ("case", "side", "carried", "reads"),
    [
      ("foreign", "customer", Decimal("1965.44"), True),
      ("foreign", "supplier", Decimal("1965.44"), True),
      ("registration first", "supplier", Decimal("1965.44"), False),
      ("sale first", "customer", Decimal("1965.44"), False),
      ("kronor", "customer", Decimal(12500), True),
    ],
  )
  async def test_the_figure_the_door_hands_on(
    self, world: BatchWorld, ledger: Ledger, monkeypatch: pytest.MonkeyPatch, case: str, side: str, carried: Decimal, reads: bool
  ) -> None:
    handed: list[Any] = []
    build = invoices_service.build_batch_allocation_preview

    def record(input_: Any) -> Any:
      handed.append(input_)
      return build(input_)

    monkeypatch.setattr(invoices_service, "build_batch_allocation_preview", record)
    ledger.answer = {"ok": True, "sek": carried}
    invoice = await (kronor_invoice(world, booked=True) if case == "kronor" else foreign_invoice(world, side))
    if case == "registration first":
      world.registration_plan = registration_plan(invoice)
    if case == "sale first":
      world.sale_plan = sale_plan(invoice)
    outcome = await dry_run(world, side, invoice, 12500 if case == "kronor" else 1970)
    assert outcome.ok, outcome
    assert handed[0]["invoices"][invoice]["carried_sek"] == carried
    assert ledger.calls == ([(side, invoice)] if reads else [])

  async def test_a_row_that_is_not_there_is_the_dry_runs_refusal(self, world: BatchWorld, ledger: Ledger) -> None:
    outcome = await world.run(uuid4(), [customer(await world.invoice(), 1000)], dry_run=True)
    assert (outcome.ok, outcome.code) == (False, "BATCH_TX_NOT_FOUND")
