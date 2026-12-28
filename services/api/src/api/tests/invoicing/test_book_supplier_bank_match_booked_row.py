"""Port of src/lib/invoices/__tests__/book-supplier-bank-match.booked-row.test.ts (17 cases).

accounted#58: a supplier match on a bank row that is already booked posted a second payment verifikat and left the first one
posted with no row, so the bank account was credited twice. book_supplier_bank_match is the one booking function behind
every door, so the refusal lives here: a booked row is refused naming the verifikat, before anything is written; only the
row's own categorization may be reversed, only with stornoExisting, after every other refusal; and the row is claimed by a
compare-and-set right after the payment verifikat posts, a match that stops after that undoing its own writes.

The TS answered from queued rows and read the update payloads; here the rows are database rows and the cases read what
stands. The mocked seams are the match route suite's (`si`, `recorder`). A concurrent request's write runs inside the faked
engine call, between the gate's read and the claim.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
import structlog
from api.accounts import account_validation
from api.bookkeeping import engine
from api.invoices.book_supplier_bank_match import book_supplier_bank_match
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import fetch_row, insert_transaction, refuse, replica
from api.tests.banking.match_fakes import Recorder, insert_supplier_invoice, recorder
from api.tests.banking.test_transaction_match_supplier_invoice_route import SI, si
from api.tests.invoicing.conftest import upsert_settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio
__all__ = ["recorder", "si"]


@dataclass
class World:
  session: AsyncSession
  company: UUID
  user: User
  si: SI
  tx: UUID
  invoice: UUID
  # findUnresolvableAccounts' answer, and what it was asked.
  unresolvable: list[str] = field(default_factory=list)
  asked: list[list[str]] = field(default_factory=list)
  cancelled: list[str] = field(default_factory=list)

  async def match(self, **args: Any) -> dict[str, Any]:
    supplier = "(SELECT to_jsonb(s) FROM suppliers s WHERE s.id = si.supplier_id) AS supplier"
    invoice = await self.session.execute(text(f"SELECT si.*, {supplier}, '[]'::jsonb AS items FROM supplier_invoices si WHERE id = :i"), {"i": self.invoice})
    return await book_supplier_bank_match(
      self.session,
      {
        "transaction": await self.row(),
        "invoice": dict(invoice.mappings().one()),
        "userId": self.user.id,
        "companyId": self.company,
        "log": structlog.get_logger("test"),
        "match": {"action": "matched", "method": "manual_confirm", "confidence": 1},
        "linkBasis": {"basis": "user_confirmed"},
        **args,
      },
    )

  async def set_row(self, **columns: Any) -> None:
    async with replica(self.session):
      sets = ", ".join(f"{k} = :{k}" for k in columns)
      await self.session.execute(text(f"UPDATE transactions SET {sets} WHERE id = :id"), {**columns, "id": self.tx})

  async def entry(self, status: str = "posted", source_type: str = "manual", source_id: UUID | None = None) -> tuple[UUID, str]:
    """A verifikat of this bank row's kronor and its voucher label."""
    entry_id = await posted_entry(self.session, self.company, self.user, [("6200", 1500, 0), ("1930", 0, 1500)])
    async with replica(self.session):
      await self.session.execute(
        text("UPDATE journal_entries SET status = :s, source_type = :t, source_id = :r WHERE id = :id"),
        {"s": status, "t": source_type, "r": source_id, "id": entry_id},
      )
    row = await fetch_row(self.session, "journal_entries", entry_id)
    return entry_id, f"{row['voucher_series']}{row['voucher_number']}"

  async def categorized(self, status: str = "posted") -> tuple[UUID, str]:
    """The row a categorize door booked: its own verifikat on the pointer."""
    entry_id, voucher = await self.entry(status, "bank_transaction", self.tx)
    await self.set_row(journal_entry_id=entry_id, is_business=True if status == "posted" else None)
    return entry_id, voucher

  async def row(self) -> dict[str, Any]:
    return await fetch_row(self.session, "transactions", self.tx)

  async def invoice_row(self) -> dict[str, Any]:
    return await fetch_row(self.session, "supplier_invoices", self.invoice)

  async def register(self) -> tuple[Any, ...]:
    """The rows a match writes: the bank row, the invoice and its payments."""
    count = await self.session.execute(text("SELECT count(*) FROM supplier_invoice_payments WHERE supplier_invoice_id = :i"), {"i": self.invoice})
    return await self.row(), await self.invoice_row(), count.scalar_one()

  @property
  def payment_entry(self) -> str:
    [entry_id] = self.si.entry_ids
    return entry_id


@pytest_asyncio.fixture
async def w(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User, si: SI, recorder: Recorder) -> World:
  await upsert_settings(session, company, user.id, accounting_method="accrual")
  registration = await posted_entry(session, company, user, [("5410", 1200, 0), ("2641", 300, 0), ("2440", 0, 1500)])
  invoice = await insert_supplier_invoice(
    session, company, user.id, total=1500, supplier_name="Kontorsbolaget AB", supplier_invoice_number="F-4001", registration_journal_entry_id=registration
  )
  async with replica(session):
    tx = await insert_transaction(session, company, user.id, amount=-1500, tx_date=date(2026, 9, 28), potential_supplier_invoice_id=invoice)
  world = World(session, company, user, si, tx, invoice)

  async def unresolvable(_session: Any, company_id: Any, numbers: Any) -> list[str]:
    world.asked.append(list(numbers))
    return world.unresolvable

  async def cancel(_session: Any, _company_id: Any, _user_id: Any, entry_id: Any, **_: Any) -> None:
    world.cancelled.append(str(entry_id))

  monkeypatch.setattr(account_validation, "find_unresolvable_accounts", unresolvable)
  monkeypatch.setattr(engine, "cancel_orphaned_entry", cancel)
  return world


@pytest.fixture
def meanwhile(monkeypatch: pytest.MonkeyPatch, w: World) -> Callable[[Callable[[], Awaitable[Any]]], None]:
  """Runs another request's write after the gate's reads, right before the payment verifikat posts."""
  create = engine.create_journal_entry

  def install(write: Callable[[], Awaitable[Any]]) -> None:
    async def raced(*args: Any, **kwargs: Any) -> Any:
      await write()
      return await create(*args, **kwargs)

    monkeypatch.setattr(engine, "create_journal_entry", raced)

  return install


def lines(credit_account: str, credit: int) -> list[dict[str, Any]]:
  return [
    {"account_number": "2440", "debit_amount": 1500, "credit_amount": 0},
    {"account_number": credit_account, "debit_amount": 0, "credit_amount": credit},
  ]


class TestABankRowThatIsAlreadyBooked:
  async def test_refuses_the_rows_own_categorization_and_names_it_writing_nothing_the_reported_case(self, w: World) -> None:
    own, voucher = await w.categorized()
    before = await w.register()
    assert await w.match() == {
      "ok": False,
      "code": "MATCH_SI_TX_ALREADY_BOOKED",
      "details": {"journal_entry_id": str(own), "voucher": voucher, "via": "pointer", "storno_allowed": True},
    }
    # No second verifikat, no storno, no ledger update, no payment row.
    assert (w.si.created, w.si.reversed) == ([], [])
    assert await w.register() == before

  async def test_refuses_a_row_booked_only_through_a_samlingsverifikat_link_and_never_offers_the_storno(self, w: World) -> None:
    samling, voucher = await w.entry()
    async with replica(w.session):
      await w.session.execute(
        text("""
          INSERT INTO transaction_voucher_links (company_id, user_id, transaction_id, journal_entry_id, role, allocated_amount)
          VALUES (:c, :u, :t, :je, 'bank_line', -1500)
        """),
        {"c": w.company, "u": w.user.id, "t": w.tx, "je": samling},
      )
    result = await w.match(stornoExisting=True)
    assert (result["ok"], result["code"]) == (False, "MATCH_SI_TX_ALREADY_BOOKED")
    assert result["details"] == {"journal_entry_id": str(samling), "voucher": voucher, "via": "link", "storno_allowed": False}
    assert (w.si.created, w.si.reversed) == ([], [])

  async def test_refuses_a_reconciliation_linked_row_even_with_storno_existing(self, w: World) -> None:
    sie, _ = await w.entry(source_type="import")
    await w.set_row(journal_entry_id=sie, reconciliation_method="manual")
    result = await w.match(stornoExisting=True)
    assert (result["ok"], result["code"]) == (False, "MATCH_SI_TX_ALREADY_BOOKED")
    assert (result["details"]["via"], result["details"]["storno_allowed"]) == ("reconciliation", False)
    assert (w.si.created, w.si.reversed) == ([], [])

  async def test_refuses_an_ignored_row_before_a_verifikat_posts_the_claim_could_not_land_on_it(self, w: World) -> None:
    await w.set_row(is_ignored=True)
    before = await w.register()
    result = await w.match()
    assert (result["ok"], result["code"]) == (False, "BANK_ROW_IGNORED")
    assert w.si.created == []
    assert await w.register() == before

  async def test_refuses_when_the_booked_state_read_fails_with_a_retry_the_failed_read_says_nothing_about_the_row(self, w: World) -> None:
    await w.session.execute(text("ALTER TABLE transaction_voucher_links RENAME TO transaction_voucher_links_gone"))
    result = await w.match()
    assert (result["ok"], result["code"]) == (False, "BANK_ROW_READ_FAILED")
    assert (result["details"]["via"], result["details"]["journal_entry_id"]) == ("read_error", None)
    assert w.si.created == []

  async def test_books_a_row_whose_pointer_names_a_reversed_verifikat(self, w: World) -> None:
    await w.categorized("reversed")
    result = await w.match()
    assert result["ok"] is True, result
    assert result["journalEntryId"] == w.payment_entry
    assert w.si.reversed == []
    # The claim accepts the stale pointer the gate read first.
    assert str((await w.row())["journal_entry_id"]) == w.payment_entry

  async def test_claims_the_row_once_its_stale_pointer_is_gone_the_pointer_read_first_then_none(self, w: World, meanwhile: Any) -> None:
    await w.categorized("reversed")
    meanwhile(lambda: w.set_row(journal_entry_id=None))
    result = await w.match()
    assert result["ok"] is True, result
    assert str((await w.row())["journal_entry_id"]) == result["journalEntryId"] == w.payment_entry
    assert w.cancelled == []

  async def test_cancels_the_payment_verifikat_when_both_claims_miss_another_booking_holds_the_row(self, w: World, meanwhile: Any) -> None:
    await w.categorized("reversed")
    other, _ = await w.entry()
    meanwhile(lambda: w.set_row(journal_entry_id=other))
    before = await w.invoice_row()
    result = await w.match()
    assert (result["ok"], result["code"], result["details"]["via"]) == (False, "MATCH_SI_TX_ALREADY_BOOKED", "concurrent")
    assert w.cancelled == [w.payment_entry]
    assert await w.invoice_row() == before
    assert (await w.row())["journal_entry_id"] == other

  async def test_with_storno_existing_reverses_the_rows_own_categorization_once_then_books_the_payment(self, w: World, recorder: Recorder) -> None:
    own, _ = await w.categorized()
    result = await w.match(stornoExisting=True)
    assert result["ok"] is True, result
    assert w.si.reversed == [(str(w.company), str(w.user.id), str(own))]
    # The storno runs before the payment verifikat.
    assert w.si.order == ["reverse", "create"]
    assert recorder.match_log[0] == (
      str(w.user.id),
      str(w.tx),
      "storno_conflict_resolved",
      {"supplierInvoiceId": str(w.invoice), "previousState": {"journal_entry_id": str(own)}, "newState": {"journal_entry_id": None}},
    )
    # The row is claimed for the payment.
    row = await w.row()
    assert (row["supplier_invoice_id"], str(row["journal_entry_id"]), row["reconciliation_method"]) == (w.invoice, w.payment_entry, None)
    assert w.cancelled == []

  async def test_reverses_nothing_when_a_later_check_refuses_the_match_unbalanced_custom_lines(self, w: World) -> None:
    await w.categorized()
    result = await w.match(stornoExisting=True, customLines=lines("1930", 1400))
    assert (result["ok"], result["code"]) == (False, "INVOICE_PAID_LINES_UNBALANCED")
    assert w.si.reversed == []

  async def test_reverses_nothing_when_edited_lines_name_an_account_the_engine_cannot_resolve(self, w: World) -> None:
    """crm#1550."""
    w.unresolvable = ["8022"]
    await w.categorized()
    result = await w.match(stornoExisting=True, customLines=lines("8022", 1500))
    assert (result["ok"], result["code"]) == (False, "ACCOUNTS_NOT_IN_CHART")
    assert w.asked == [["2440", "8022"]]
    assert (w.si.created, w.si.reversed) == ([], [])

  async def test_reverses_nothing_when_the_payment_account_is_not_in_the_chart(self, w: World) -> None:
    w.unresolvable = ["1930"]
    await w.categorized()
    result = await w.match(stornoExisting=True)
    assert (result["ok"], result["code"]) == (False, "ACCOUNTS_NOT_IN_CHART")
    assert (w.si.created, w.si.reversed) == ([], [])

  async def test_stops_when_the_storno_is_refused_before_any_payment_verifikat(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    class PeriodLocked(Exception):
      code = "PERIOD_LOCKED"

    async def refused(*_: Any, **__: Any) -> Any:
      raise PeriodLocked("period locked")

    monkeypatch.setattr(engine, "reverse_entry", refused)
    await w.categorized()
    result = await w.match(stornoExisting=True)
    assert (result["ok"], result["code"]) == (False, "MATCH_SI_JE_FAILED")
    assert isinstance(result["error"], PeriodLocked)
    assert w.si.created == []


class TestAfterThePaymentVerifikatPosts:
  async def test_claims_an_unbooked_row_by_a_compare_and_set_on_its_empty_pointer(self, w: World) -> None:
    assert (await w.match())["ok"] is True
    row = await w.row()
    assert (row["supplier_invoice_id"], str(row["journal_entry_id"]), row["potential_supplier_invoice_id"]) == (w.invoice, w.payment_entry, None)

  async def test_cancels_the_payment_verifikat_when_another_booking_claimed_the_row_first(self, w: World, meanwhile: Any) -> None:
    other, _ = await w.entry()
    meanwhile(lambda: w.set_row(journal_entry_id=other))
    _, invoice, payments = await w.register()
    result = await w.match()
    assert (result["ok"], result["code"], result["details"]["via"]) == (False, "MATCH_SI_TX_ALREADY_BOOKED", "concurrent")
    assert w.cancelled == [w.payment_entry]
    row, *rest = await w.register()
    assert (row["journal_entry_id"], rest) == (other, [invoice, payments])

  async def test_releases_the_row_and_cancels_the_verifikat_when_a_concurrent_request_settled_the_invoice(self, w: World, meanwhile: Any) -> None:
    async def settle_elsewhere() -> None:
      async with replica(w.session):
        await w.session.execute(text("UPDATE supplier_invoices SET status = 'paid' WHERE id = :i"), {"i": w.invoice})

    meanwhile(settle_elsewhere)
    assert await w.match() == {"ok": False, "code": "MATCH_SI_NOT_OPEN"}
    row = await w.row()
    assert (row["supplier_invoice_id"], row["potential_supplier_invoice_id"], row["journal_entry_id"], row["is_business"]) == (None, w.invoice, None, None)
    assert w.cancelled == [w.payment_entry]

  async def test_on_a_23505_payment_row_undoes_the_ledger_update_and_the_claim_and_cancels_the_verifikat(self, w: World) -> None:
    async with refuse(w.session, "supplier_invoice_payments", "INSERT", "duplicate key", "23505"):
      result = await w.match()
    assert result == {"ok": False, "code": "MATCH_SI_DUPLICATE_PAYMENT"}
    # The invoice goes back to what was read.
    invoice = await w.invoice_row()
    assert (invoice["status"], invoice["remaining_amount"], invoice["paid_amount"], invoice["paid_at"]) == ("registered", 1500, 0, None)
    assert (invoice["payment_journal_entry_id"], invoice["transaction_id"]) == (None, None)
    row = await w.row()
    assert (row["supplier_invoice_id"], row["journal_entry_id"]) == (None, None)
    # It used to leave the payment verifikat posted.
    assert w.cancelled == [w.payment_entry]
