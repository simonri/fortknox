"""read_transaction_with_vouchers (api.transactions.read_with_vouchers), the port of src/lib/transactions/
read-with-vouchers.ts: the cases of the MCP tool's suite (get-transaction.test.ts, mcp.api.04 ports it whole with the
tool) that this read alone answers.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.common.db_error import DatabaseError
from api.models.user import User
from api.tests.banking.cash_world import hidden
from api.tests.banking.conftest import insert_document, insert_transaction, replica
from api.tests.ledger.conftest import insert_entry, insert_period
from api.transactions.detail_columns import TRANSACTION_DETAIL_COLUMNS
from api.transactions.read_with_vouchers import read_transaction_with_vouchers
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User, period: UUID) -> None:
    self.session = session
    self.company = company
    self.user = user
    self.period = period

  async def entry(self, number: int) -> UUID:
    async with replica(self.session):
      entry, _ = await insert_entry(
        self.session, self.company, self.user.id, self.period, [("2440", 125, 0), ("1930", 0, 125)], voucher_number=number, source_type="bank_transaction"
      )
      await self.session.execute(text("UPDATE journal_entry_lines SET sort_order = 1 - sort_order WHERE journal_entry_id = :e"), {"e": entry})
    return entry

  async def document(self, entry: UUID | None, name: str) -> UUID:
    async with replica(self.session):
      return await insert_document(self.session, self.company, self.user.id, journal_entry_id=entry, file_name=name)

  async def tx(self, **columns: Any) -> UUID:
    async with replica(self.session):
      return await insert_transaction(self.session, self.company, self.user.id, amount=-125, tx_date=date(2026, 10, 3), **columns)

  async def anchor(self, tx: UUID, entry: UUID, role: str) -> None:
    async with replica(self.session):
      await self.session.execute(
        text("""
          INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
          VALUES (:u, :c, :t, :je, -125, :role)
        """),
        {"u": self.user.id, "c": self.company, "t": tx, "je": entry, "role": role},
      )

  async def pay(self, table: str, invoice_column: str, tx: UUID, entry: UUID) -> None:
    async with replica(self.session):
      await self.session.execute(
        text(f"""
          INSERT INTO {table} (user_id, company_id, {invoice_column}, payment_date, amount, currency, journal_entry_id, transaction_id)
          VALUES (:u, :c, :i, '2026-10-03', 125, 'SEK', :je, :t)
        """),
        {"u": self.user.id, "c": self.company, "i": uuid4(), "je": entry, "t": tx},
      )

  async def read(self, tx: UUID) -> dict[str, Any]:
    found = await read_transaction_with_vouchers(self.session, self.company, tx)
    assert found is not None
    return found


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> World:
  return World(session, company, user, await insert_period(session, company, user.id))


class TestReadTransactionWithVouchers:
  async def test_reads_a_booked_transaction_with_its_verifikat_lines_and_every_document(self, world: World) -> None:
    entry = await world.entry(17)
    voucher_doc = await world.document(entry, "faktura-1001.pdf")
    pinned = await world.document(entry, "kvitto.jpg")
    tx = await world.tx(journal_entry_id=entry, document_id=pinned, category="uncategorized")
    result = await world.read(tx)

    assert (result["transaction_id"], result["amount"], result["category"], result["booked"]) == (str(tx), Decimal("-125.00"), None, True)
    assert (result["journal_entry_id"], result["is_ignored"], result["date"]) == (str(entry), False, "2026-10-03")
    [verifikat] = result["verifikat"]
    assert {k: verifikat[k] for k in ("journal_entry_id", "voucher", "status", "anchored_by")} == {
      "journal_entry_id": str(entry),
      "voucher": "A17",
      "status": "posted",
      "anchored_by": ["pointer"],
    }
    assert verifikat["lines"] == [
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 125, "line_description": None},
      {"account_number": "2440", "debit_amount": 125, "credit_amount": 0, "line_description": None},
    ]
    assert [(d["document_id"], d["file_name"], d["journal_entry_id"], d["pinned_to_transaction"]) for d in result["documents"]] == [
      (str(pinned), "kvitto.jpg", str(entry), True),
      (str(voucher_doc), "faktura-1001.pdf", str(entry), False),
    ]

  async def test_returns_every_field_the_v1_detail_endpoint_returns_crm_1347(self, world: World) -> None:
    result = await world.read(await world.tx(import_source="stripe", external_id="stripe_acct_1_txn_1_fee", balance_after=Decimal("4875")))
    columns = {c.strip() for c in TRANSACTION_DETAIL_COLUMNS.split(",")} - {"id"}
    assert set(result) == columns | {"transaction_id", "is_ignored", "booked", "verifikat", "documents"}
    assert (result["external_id"], result["import_source"], result["balance_after"]) == ("stripe_acct_1_txn_1_fee", "stripe", 4875)

  async def test_finds_the_verifikat_of_a_bulk_booked_row_that_has_no_pointer_of_its_own(self, world: World) -> None:
    entry, tx = await world.entry(18), await world.tx()
    await world.anchor(tx, entry, "bank_line")
    result = await world.read(tx)
    assert (result["booked"], result["journal_entry_id"]) == (True, None)
    assert [(v["journal_entry_id"], v["voucher"], v["anchored_by"]) for v in result["verifikat"]] == [(str(entry), "A18", ["bank_line"])]

  async def test_names_every_way_a_verifikat_is_anchored_the_pointers_first(self, world: World) -> None:
    pointed, residual, paid, supplier_paid = [await world.entry(n) for n in (20, 21, 22, 23)]
    tx = await world.tx(journal_entry_id=pointed)
    await world.anchor(tx, residual, "other")
    await world.pay("invoice_payments", "invoice_id", tx, paid)
    await world.pay("supplier_invoice_payments", "supplier_invoice_id", tx, supplier_paid)
    await world.pay("supplier_invoice_payments", "supplier_invoice_id", tx, pointed)
    result = await world.read(tx)
    assert [(v["voucher"], v["anchored_by"]) for v in result["verifikat"]] == [
      ("A20", ["pointer", "supplier_invoice_payment"]),
      ("A21", ["other"]),
      ("A22", ["invoice_payment"]),
      ("A23", ["supplier_invoice_payment"]),
    ]

  async def test_reads_an_unbooked_transaction_with_its_pinned_document_and_no_verifikat(self, world: World) -> None:
    pinned = await world.document(None, "kvitto.jpg")
    result = await world.read(await world.tx(document_id=pinned))
    assert (result["booked"], result["verifikat"]) == (False, [])
    assert [(d["document_id"], d["pinned_to_transaction"]) for d in result["documents"]] == [(str(pinned), True)]

  async def test_answers_none_outside_the_company(self, world: World) -> None:
    tx = await world.tx()
    assert await read_transaction_with_vouchers(world.session, uuid4(), tx) is None
    assert await read_transaction_with_vouchers(world.session, world.company, uuid4()) is None

  async def test_fails_when_an_anchor_cannot_be_read_never_answering_not_booked(self, world: World) -> None:
    tx = await world.tx()
    async with hidden(world.session, "invoice_payments"):
      with pytest.raises(DatabaseError):
        await world.read(tx)
