"""Port of tests/pg/match-batch-allocate-receivable-lines.pg.test.ts (migration 20261124100000): match_batch_allocate
books the rest of a customer payment against a customer receivable from before the company kept its books here, the
customer side of the supplier debt rows (test_pg_match_batch_allocate_debt_lines.py).

A Bankgirot deposit arrives as one bank row. Its payments pay an invoice issued here and an invoice issued in the
bookkeeping kept before, which a company that moved in with SIE files has only as part of the 1510 balance. The split
settles the invoice issued here and books the rest as a credit on an active 151x account (debt_lines on a customer
batch), no VAT, not a fee: the bank leg is the invoices less the fees plus the receivable rows.

The first case's preview half runs on its own: invoicing's build_batch_allocation_preview reads customerReceivables only
at the pin (behind_pin).
"""

from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping.customer_receivable_lines import CUSTOMER_RECEIVABLE_DESCRIPTION_MAX
from api.invoices.service import build_batch_allocation_preview
from api.tests.fixtures.pg import scalar
from api.tests.port_manifest import behind_pin
from api.tests.reconciliation.bank_booking_fakes import bank_booking  # noqa: F401 - fixture
from api.tests.reconciliation.match_batch_rows import SplitWorld, line_shapes, one, seed_tenant
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("bank_booking")]

D = Decimal

OLD_RECEIVABLE = {"account": "1510", "amount": 1250, "description": "  Faktura 9001 från tidigare system  "}
INVOICE_AND_THE_RECEIVABLE = ["1510 D0 K3000", "1510 D0 K1250", "1930 D4250 K0"]


def customer_receivable_lines(receivables: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """src/lib/bookkeeping/customer-receivable-lines.ts customerReceivableLines (bookkeeping.api.14): the rows as
  match_batch_allocate takes them, the default text where the request gives none."""
  default = "Kundfordran från tidigare bokföring"
  return [{**r, "description": ((r.get("description") or "").strip() or default)[:CUSTOMER_RECEIVABLE_DESCRIPTION_MAX]} for r in receivables]


async def deposit(world: SplitWorld, amount: Decimal | int) -> UUID:
  return await world.bank_row(amount, date="2026-11-24", description="Summa insättningar")


@pytest_asyncio.fixture
async def world(session: AsyncSession) -> SplitWorld:
  w = SplitWorld(session, await seed_tenant(session))
  for account in ("1510", "2440", "6570"):
    await w.chart_account(account)
  return w


class TestCustomerReceivableRows:
  async def test_one_invoice_here_and_one_from_before_one_balanced_verifikat_the_invoice_paid_the_rest_on_1510(
    self, session: AsyncSession, world: SplitWorld
  ) -> None:
    allocation = await world.customer_invoice(3000)
    tx_id = await deposit(world, 4250)

    result = await world.allocate(tx_id, [allocation], customer_receivable_lines([OLD_RECEIVABLE]))
    assert (result["ok"], result["total_allocated"], result["total_fees"], result["total_debts"]) == (True, 3000, 0, 1250)

    entry_id = result["journal_entry_id"]
    lines = await world.posted_lines(entry_id)
    assert line_shapes(lines) == INVOICE_AND_THE_RECEIVABLE
    # The receivable row: its own text, trimmed, after the invoice and before the bank leg, no dimensions.
    assert lines[1]["line_description"] == "Faktura 9001 från tidigare system"
    assert lines[1]["dimensions"] == {}
    # No VAT line: nothing on a 26xx account.
    assert not any(line["account_number"].startswith("26") for line in lines)

    entry = await one(session, "SELECT status, description, source_type FROM journal_entries WHERE id = CAST(:id AS uuid)", id=entry_id)
    assert entry == {"status": "posted", "description": "Samlingsinbetalning 2026-11-24", "source_type": "invoice_paid"}

    invoice_id = UUID(allocation["invoice_id"])
    settled = await one(session, "SELECT status, remaining_amount FROM invoices WHERE id = :id", id=invoice_id)
    assert settled == {"status": "paid", "remaining_amount": 0}
    payments = await session.execute(text("SELECT amount, journal_entry_id::text FROM invoice_payments WHERE invoice_id = :id"), {"id": invoice_id})
    assert [tuple(row) for row in payments] == [(3000, entry_id)]

    # The row pays more than the one invoice: booked, but not linked to it.
    row = await one(session, "SELECT journal_entry_id::text AS je, invoice_id FROM transactions WHERE id = :id", id=tx_id)
    assert row == {"je": entry_id, "invoice_id": None}

  @behind_pin("files", "src/lib/invoices/batch-allocation-preview.ts", "the preview reads customerReceivables")
  async def test_one_invoice_here_and_one_from_before_the_staged_preview_names_what_is_posted(self, world: SplitWorld) -> None:
    allocation = await world.customer_invoice(3000)
    built = build_batch_allocation_preview(
      {
        "transaction": {"amount": 4250, "date": "2026-11-24"},
        "bankAccount": "1930",
        "allocations": [allocation],
        "invoices": {allocation["invoice_id"]: {"currency": "SEK", "remaining_amount": 3000, "total": 3000}},
        "customerReceivables": [OLD_RECEIVABLE],
      }
    )
    lines = [{**line, "debit_amount": line["debit"], "credit_amount": line["credit"]} for line in built["lines"]]
    assert line_shapes(lines) == INVOICE_AND_THE_RECEIVABLE
    assert built["description"] == "Samlingsinbetalning 2026-11-24"

  async def test_two_invoices_a_payout_fee_and_a_receivable_larger_than_both(self, world: SplitWorld) -> None:
    allocations = [await world.customer_invoice(600), await world.customer_invoice(400)]
    tx_id = await deposit(world, 9975)
    result = await world.allocate(tx_id, allocations, [{"account": "1510", "amount": 9000}], [{"account": "6570", "amount": 25}])
    assert (result["ok"], result["total_allocated"], result["total_fees"], result["total_debts"]) == (True, 1000, 25, 9000)

    lines = await world.posted_lines(result["journal_entry_id"])
    assert sorted(line_shapes(lines)) == ["1510 D0 K400", "1510 D0 K600", "1510 D0 K9000", "1930 D9975 K0", "6570 D25 K0"]
    assert next(line for line in lines if line["credit_amount"] == 9000)["line_description"] == "Kundfordran från tidigare bokföring"
    assert sum(line["debit_amount"] for line in lines) == sum(line["credit_amount"] for line in lines)

  async def test_without_receivable_rows_a_customer_batch_books_as_before_and_links_the_row_to_its_one_invoice(
    self, session: AsyncSession, world: SplitWorld
  ) -> None:
    allocation = await world.customer_invoice(500)
    tx_id = await deposit(world, 500)
    result = await world.allocate(tx_id, [allocation])
    assert (result["ok"], result["total_debts"]) == (True, 0)
    assert line_shapes(await world.posted_lines(result["journal_entry_id"])) == ["1510 D0 K500", "1930 D500 K0"]
    assert await scalar(session, "SELECT invoice_id::text FROM transactions WHERE id = :id", id=tx_id) == allocation["invoice_id"]

  async def test_a_supplier_batch_still_books_its_rows_from_before_as_a_debit_on_244x(self, world: SplitWorld) -> None:
    allocation = await world.supplier_invoice(1000)
    result = await world.allocate(await deposit(world, -1500), [allocation], [{"account": "2440", "amount": 500}])
    assert (result["ok"], result["total_debts"]) == (True, 500)
    assert line_shapes(await world.posted_lines(result["journal_entry_id"])) == ["2440 D1000 K0", "2440 D500 K0", "1930 D0 K1500"]


class TestRefusalsBookNothing:
  async def test_an_account_outside_151x_an_inactive_151x_account_and_one_outside_the_chart(self, world: SplitWorld) -> None:
    await world.chart_account("1519", active=False)
    allocation = await world.customer_invoice(1000)
    tx_id = await deposit(world, 1500)
    for account in ("2440", "1930", "6570", "1519", "1511"):
      result = await world.refused(tx_id, [allocation], [{"account": account, "amount": 500}])
      assert (result["code"], result["details"]["account"]) == ("BATCH_RECEIVABLE_ACCOUNT_INVALID", account)

  async def test_a_151x_row_on_a_supplier_batch(self, world: SplitWorld) -> None:
    allocation = await world.supplier_invoice(1000)
    result = await world.refused(await deposit(world, -1500), [allocation], [{"account": "1510", "amount": 500}])
    assert (result["code"], result["details"]["account"]) == ("BATCH_DEBT_ACCOUNT_INVALID", "1510")

  async def test_a_negative_or_zero_amount_a_fraction_of_an_ore_a_text_amount_or_not_an_array(self, world: SplitWorld) -> None:
    allocation = await world.customer_invoice(1000)
    tx_id = await deposit(world, 1500)
    for receivables in (
      [{"account": "1510", "amount": -500}],
      [{"account": "1510", "amount": 0}],
      [{"account": "1510", "amount": D("499.995")}],
      [{"account": "1510", "amount": "500"}],
      {"account": "1510", "amount": 500},
    ):
      assert (await world.refused(tx_id, [allocation], receivables))["code"] == "BATCH_RECEIVABLE_INVALID"

  async def test_more_than_five_extra_rows_with_the_fee_rows(self, world: SplitWorld) -> None:
    allocation = await world.customer_invoice(1000)
    result = await world.refused(await deposit(world, 1000), [allocation], [{"account": "1510", "amount": 1}] * 3, [{"account": "6570", "amount": 1}] * 3)
    assert (result["code"], result["details"]["reason"]) == ("BATCH_RECEIVABLE_INVALID", "at_most_five_extra_rows")

  async def test_the_invoice_plus_the_receivable_rows_short_of_the_row_names_the_rows(self, world: SplitWorld) -> None:
    allocation = await world.customer_invoice(1000)
    result = await world.refused(await deposit(world, 1600), [allocation], [{"account": "1510", "amount": 500}])
    assert result["code"] == "BATCH_AMOUNT_BELOW_TX"
    expected = {"allocated": 1000, "fees": 0, "debts": 500, "tx_amount_abs": 1600}
    assert {key: result["details"][key] for key in expected} == expected

  async def test_the_invoice_plus_the_receivable_rows_above_the_row(self, world: SplitWorld) -> None:
    allocation = await world.customer_invoice(1000)
    result = await world.refused(await deposit(world, 1200), [allocation], [{"account": "1510", "amount": 500}])
    assert result["code"] == "BATCH_AMOUNT_EXCEEDS_TX"
