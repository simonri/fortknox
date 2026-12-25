"""Port of src/lib/transactions/__tests__/match-batch-booked-row.test.ts (6): match_transaction_batch asks the gate every
booking door asks, on a dry run and a commit alike, before a sale or a registration is booked for the row. The document
rule is the single match's: a credit note, or an original with one, takes no allocation. Every row is a database row; the
book-first steps and the RPC only record that they ran (match_batch_world)."""

from datetime import date
from uuid import UUID

import pytest
import structlog
from api.tests.banking.conftest import replica
from api.tests.banking.ingest_world import failing_statement
from api.tests.banking.match_batch_world import BatchWorld, customer, supplier, world
from api.tests.ledger.conftest import insert_entry, insert_period
from api.transactions.match_batch import match_transaction_batch
from sqlalchemy import text

pytestmark = pytest.mark.asyncio
__all__ = ["world"]


async def booked_through_a_link(world: BatchWorld, tx_id: UUID) -> UUID:
  async with replica(world.session):
    period = await insert_period(world.session, world.company, world.user.id)
    entry_id, _ = await insert_entry(
      world.session, world.company, world.user.id, period, [("1930", 1500, 0), ("1510", 0, 1500)], entry_date=date(2026, 5, 12), voucher_number=12
    )
    await world.session.execute(
      text("""
        INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
        VALUES (:u, :c, :t, :je, 1500, 'bank_line')
      """),
      {"u": world.user.id, "c": world.company, "t": tx_id, "je": entry_id},
    )
  return entry_id


def assert_nothing_ran(world: BatchWorld) -> None:
  assert not {"book_sales", "rpc"} & set(world.steps())


class TestTheAgentRefusedAForeignRow:
  @pytest.mark.needs_stub("src/lib/operations/transactions.ts:transactionsMatchBatch (agent.api.11)")
  async def test_is_told_which_door_takes_it_on_either_ledger(self) -> None:
    from api.agent import transaction_operations  # type: ignore[attr-defined]

    refusal = transaction_operations.transactions_match_batch.mcp.stage.refusal({"code": "BATCH_FOREIGN_CURRENCY", "details": {"currency": "EUR"}}, {}, [])
    assert "gnubok_match_transaction_to_invoice" in refusal["message"]
    assert "matcha betalningen mot fakturan i Fortknox" in refusal["message"]


@pytest.mark.parametrize("dry_run", [False, True])
class TestMatchTransactionBatch:
  async def test_refuses_a_foreign_row_its_figure_never_lands_in_the_kronor_columns_and_nothing_is_booked_first(self, world: BatchWorld, dry_run: bool) -> None:
    tx_id = await world.row(1500, currency="EUR")
    outcome = await world.run(tx_id, [customer(await world.invoice(1500), 1500)], dry_run=dry_run)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "BATCH_FOREIGN_CURRENCY", {"currency": "EUR"})
    assert_nothing_ran(world)

  async def test_refuses_a_row_booked_through_a_voucher_link_naming_the_verifikat(self, world: BatchWorld, dry_run: bool) -> None:
    tx_id = await world.row(1500)
    entry_id = await booked_through_a_link(world, tx_id)
    outcome = await world.run(tx_id, [customer(await world.invoice(1500), 1500)], dry_run=dry_run)
    assert (outcome.ok, outcome.code) == (False, "BATCH_TX_ALREADY_BOOKED")
    assert outcome.details == {"journal_entry_id": str(entry_id), "voucher": "A12", "via": "link", "undo": "reverse_voucher"}
    assert_nothing_ran(world)

  async def test_refuses_an_ignored_row(self, world: BatchWorld, dry_run: bool) -> None:
    tx_id = await world.row(1500, is_ignored=True)
    outcome = await world.run(tx_id, [customer(await world.invoice(1500), 1500)], dry_run=dry_run)
    assert (outcome.ok, outcome.code) == (False, "BANK_ROW_IGNORED")
    assert_nothing_ran(world)

  async def test_answers_a_retry_when_a_read_fails_that_says_nothing_about_the_row(self, world: BatchWorld, dry_run: bool) -> None:
    tx_id, invoice = await world.row(1500), await world.invoice(1500)
    async with failing_statement(world.session, "FROM transaction_voucher_links", "timeout"):
      outcome = await world.run(tx_id, [customer(invoice, 1500)], dry_run=dry_run)
    assert (outcome.ok, outcome.code) == (False, "BANK_ROW_READ_FAILED")
    assert (outcome.details["via"], outcome.details["undo"]) == ("read_error", None)
    assert_nothing_ran(world)

  async def test_refuses_a_credit_note_and_an_invoice_with_an_active_credit_note(self, world: BatchWorld, dry_run: bool) -> None:
    tx_id, original = await world.row(1500), await world.invoice(1500, invoice_number="F-1")
    async with replica(world.session):
      credit_note = await world.invoice(-1500, invoice_number="K-1", credited_invoice_id=UUID(original), creation_complete=True)

    outcome = await world.run(tx_id, [customer(credit_note, 1500)], dry_run=dry_run)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "MATCH_INVOICE_CREDIT_NOTE", {"invoiceId": credit_note})

    outcome = await world.run(tx_id, [customer(original, 1500)], dry_run=dry_run)
    assert (outcome.ok, outcome.code) == (False, "MATCH_INVOICE_CREDIT_NOTE")
    assert outcome.details == {"invoiceId": original, "reason": "active_credit_note"}
    assert_nothing_ran(world)


@pytest.mark.parametrize("incoming", [True, False])
async def test_a_dry_run_refuses_a_row_from_before_on_the_other_side_of_the_batch(world: BatchWorld, incoming: bool) -> None:
  # Not in the TS suite: the route schema refuses it first; the dry run of the other doors (agent, approvals) reaches this one.
  tx_id = await world.row(1500 if incoming else -1500)
  allocation = customer(await world.invoice(1000), 1000) if incoming else supplier(await world.supplier_invoice(1000), 1000)
  extra = {"supplier_debts": [{"account": "2440", "amount": 500}]} if incoming else {"customer_receivables": [{"account": "1510", "amount": 500}]}
  outcome = await match_transaction_batch(
    world.session, world.company, world.user.id, structlog.get_logger(), str(tx_id), {"allocations": [allocation], **extra}, dry_run=True
  )
  assert (outcome.ok, outcome.code) == (False, "BATCH_DEBT_SUPPLIER_ONLY" if incoming else "BATCH_RECEIVABLE_CUSTOMER_ONLY")
  assert_nothing_ran(world)
