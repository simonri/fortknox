"""Port of tests/pg/match-batch-allocate-debt-lines.pg.test.ts (crm#1954, migration 20261120150000): match_batch_allocate
books the rest of a supplier payment against a supplier debt from before the company kept its books here.

A company that moved in with SIE files has the invoices it registered in the old system only as part of the 2440 balance
(SIE carries no reskontra). One outgoing bank row paid two invoices registered here and older ones registered there: the
split could settle the two and send the rest to a fee row on class 6, a bank cost. Now the rest is a debit on an active
244x account (debt_lines), no VAT, not a fee: it may be larger than the invoices, and the bank leg is the invoices plus
the debt rows.

The first case's preview half runs on its own: invoicing's build_batch_allocation_preview reads supplierDebts only at the
pin (behind_pin). Accounted's asServiceRole + p_user_id is a backend session passing user_id.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping.supplier_debt_lines import SUPPLIER_DEBT_DESCRIPTION_MAX
from api.invoices.service import build_batch_allocation_preview
from api.tests.fixtures.pg import scalar
from api.tests.port_manifest import behind_pin
from api.tests.reconciliation.bank_booking_fakes import bank_booking  # noqa: F401 - fixture
from api.tests.reconciliation.match_batch_rows import SplitWorld, line_shapes, one, seed_tenant
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("bank_booking")]

D = Decimal

OLD_DEBT = {"account": "2440", "amount": D("18546.5"), "description": "  Fakturor från tidigare system  "}
TWO_INVOICES_AND_THE_DEBT = ["1930 D0 K28546.5", "2440 D18546.5 K0", "2440 D4000 K0", "2440 D6000 K0"]


def supplier_debt_lines(debts: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """src/lib/bookkeeping/supplier-debt-lines.ts supplierDebtLines (bookkeeping.api.15): the rows as match_batch_allocate
  takes them, the default text where the request gives none."""
  default = "Leverantörsskuld från tidigare bokföring"
  return [{**d, "description": ((d.get("description") or "").strip() or default)[:SUPPLIER_DEBT_DESCRIPTION_MAX]} for d in debts]


@pytest_asyncio.fixture
async def world(session: AsyncSession) -> SplitWorld:
  owner = await seed_tenant(session)
  w = SplitWorld(session, owner)
  await w.chart_account("2440")
  await w.chart_account("6570")
  return w


class TestSupplierDebtRows:
  async def test_two_invoices_and_an_old_debt_larger_than_both_one_balanced_verifikat_invoices_paid(self, session: AsyncSession, world: SplitWorld) -> None:
    allocations = [await world.supplier_invoice(6000), await world.supplier_invoice(4000)]
    tx_id = await world.bank_row(D("-28546.5"))

    result = await world.allocate(tx_id, allocations, supplier_debt_lines([OLD_DEBT]))
    assert (result["ok"], result["total_allocated"], result["total_fees"], result["total_debts"]) == (True, 10000, 0, D("18546.5"))

    entry_id = result["journal_entry_id"]
    lines = await world.posted_lines(entry_id)
    assert sorted(line_shapes(lines)) == TWO_INVOICES_AND_THE_DEBT
    # Balanced: the bank credit is the invoices plus the debt row.
    assert sum(line["debit_amount"] for line in lines) == sum(line["credit_amount"] for line in lines) == D("28546.5")
    # The debt row: its own text, trimmed, after the invoices and before the bank leg, no dimensions.
    assert lines[2] == {
      "account_number": "2440",
      "debit_amount": D("18546.5"),
      "credit_amount": 0,
      "line_description": "Fakturor från tidigare system",
      "dimensions": {},
    }
    assert lines[3]["account_number"] == "1930"
    # No VAT line: nothing on a 26xx account.
    assert not any(line["account_number"].startswith("26") for line in lines)

    entry = await one(session, "SELECT status, description, source_type FROM journal_entries WHERE id = CAST(:id AS uuid)", id=entry_id)
    assert entry == {"status": "posted", "description": "Samlingsbetalning 2026-11-18", "source_type": "supplier_invoice_paid"}

    ids = [UUID(a["supplier_invoice_id"]) for a in allocations]
    invoices = await session.execute(
      text("SELECT status, remaining_amount, payment_journal_entry_id::text FROM supplier_invoices WHERE id = ANY(:ids)"), {"ids": ids}
    )
    assert [tuple(row) for row in invoices] == [("paid", 0, entry_id)] * 2
    payments = await session.execute(text("SELECT amount FROM supplier_invoice_payments WHERE supplier_invoice_id = ANY(:ids) ORDER BY amount"), {"ids": ids})
    assert payments.scalars().all() == [4000, 6000]
    assert await world.bank_row_links(tx_id) == (entry_id, None)

  @behind_pin("files", "src/lib/invoices/batch-allocation-preview.ts", "the preview reads supplierDebts")
  async def test_two_invoices_and_an_old_debt_the_staged_preview_names_what_is_posted(self, world: SplitWorld) -> None:
    allocations = [await world.supplier_invoice(6000), await world.supplier_invoice(4000)]
    built = build_batch_allocation_preview(
      {
        "transaction": {"amount": D("-28546.5"), "currency": "SEK", "date": "2026-11-18"},
        "bankAccount": "1930",
        "allocations": allocations,
        "invoices": {a["supplier_invoice_id"]: {"currency": "SEK", "remaining_amount": a["amount"], "total": a["amount"]} for a in allocations},
        "supplierDebts": [OLD_DEBT],
      }
    )
    lines = [{**line, "debit_amount": line["debit"], "credit_amount": line["credit"]} for line in built["lines"]]
    assert sorted(line_shapes(lines)) == TWO_INVOICES_AND_THE_DEBT

  async def test_one_invoice_a_bank_fee_and_an_old_debt_a_samlingsbetalning_the_row_not_linked_to_the_one_invoice(
    self, session: AsyncSession, world: SplitWorld
  ) -> None:
    allocation = await world.supplier_invoice(2000)
    tx_id = await world.bank_row(D("-28546.5"))
    result = await world.allocate(tx_id, [allocation], [{"account": "2440", "amount": D("26521.5")}], [{"account": "6570", "amount": 25}])
    assert (result["ok"], result["total_fees"], result["total_debts"]) == (True, 25, D("26521.5"))

    entry_id = result["journal_entry_id"]
    lines = await world.posted_lines(entry_id)
    assert line_shapes(lines) == ["2440 D2000 K0", "6570 D25 K0", "2440 D26521.5 K0", "1930 D0 K28546.5"]
    assert lines[2]["line_description"] == "Leverantörsskuld från tidigare bokföring"

    description = await scalar(session, "SELECT description FROM journal_entries WHERE id = CAST(:id AS uuid)", id=entry_id)
    assert description == "Samlingsbetalning 2026-11-18"
    assert await world.bank_row_links(tx_id) == (entry_id, None)
    status = await scalar(session, "SELECT status FROM supplier_invoices WHERE id = CAST(:id AS uuid)", id=allocation["supplier_invoice_id"])
    assert status == "paid"

  async def test_without_debt_rows_a_batch_books_as_before(self, world: SplitWorld) -> None:
    allocation = await world.supplier_invoice(500)
    tx_id = await world.bank_row(-500)
    result = await world.allocate(tx_id, [allocation])
    assert (result["ok"], result["total_debts"]) == (True, 0)
    assert line_shapes(await world.posted_lines(result["journal_entry_id"])) == ["2440 D500 K0", "1930 D0 K500"]
    assert (await world.bank_row_links(tx_id))[1] == allocation["supplier_invoice_id"]


class TestRefusalsBookNothing:
  async def test_a_244x_row_on_a_customer_batch(self, world: SplitWorld) -> None:
    """Since 20261124100000 a customer batch's rows from before are customer receivable rows: a supplier debt account on
    one is the wrong account, never a debit."""
    allocation = await world.customer_invoice(1000)
    result = await world.refused(await world.bank_row(1500), [allocation], [{"account": "2440", "amount": 500}])
    assert result["code"] == "BATCH_RECEIVABLE_ACCOUNT_INVALID"
    assert result["details"]["account"] == "2440"

  async def test_an_account_outside_244x_an_inactive_244x_account_and_one_outside_the_chart(self, world: SplitWorld) -> None:
    await world.chart_account("2448", active=False)
    await world.chart_account("2640")
    await world.chart_account("2450")
    allocation = await world.supplier_invoice(1000)
    tx_id = await world.bank_row(-1500)
    for account in ("6570", "2640", "2450", "2448", "2441"):
      result = await world.refused(tx_id, [allocation], [{"account": account, "amount": 500}])
      assert (result["code"], result["details"]["account"]) == ("BATCH_DEBT_ACCOUNT_INVALID", account)

  async def test_a_negative_or_zero_amount_a_fraction_of_an_ore_a_text_amount_or_not_an_array(self, world: SplitWorld) -> None:
    allocation = await world.supplier_invoice(1000)
    tx_id = await world.bank_row(-1500)
    for debts in (
      [{"account": "2440", "amount": -500}],
      [{"account": "2440", "amount": 0}],
      [{"account": "2440", "amount": D("499.995")}],
      [{"account": "2440", "amount": "500"}],
      {"account": "2440", "amount": 500},
    ):
      assert (await world.refused(tx_id, [allocation], debts))["code"] == "BATCH_DEBT_INVALID"

  async def test_more_than_five_extra_rows_with_the_fee_rows(self, world: SplitWorld) -> None:
    allocation = await world.supplier_invoice(1000)
    result = await world.refused(await world.bank_row(-1006), [allocation], [{"account": "2440", "amount": 1}] * 3, [{"account": "6570", "amount": 1}] * 3)
    assert result["code"] == "BATCH_DEBT_INVALID"
    assert result["details"]["reason"] == "at_most_five_extra_rows"

  async def test_invoices_plus_debt_rows_short_of_the_row_names_the_debt_rows(self, world: SplitWorld) -> None:
    allocation = await world.supplier_invoice(1000)
    result = await world.refused(await world.bank_row(-1600), [allocation], [{"account": "2440", "amount": 500}])
    assert result["code"] == "BATCH_AMOUNT_BELOW_TX"
    expected = {"allocated": 1000, "fees": 0, "debts": 500, "tx_amount_abs": 1600}
    assert {key: result["details"][key] for key in expected} == expected
