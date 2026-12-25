"""Port of src/lib/supplier-invoices/__tests__/uncredit-registered-again.test.ts (3) and uncredit-registered-since.test.ts
(2): "Ångra kreditering" is refused once the underlag the credit released has been registered again, since the original
would come back beside the new invoice and the purchase would be booked twice. It asks before anything else, again right
before its first write, and once more after the restore, where it can only log.

The TS held the rows in a double; here they are real, with byte-identical documents (one hash). The verifikat cases are
ours: liveHolderOf also answers for a posted verifikat that holds the underlag.
"""

import datetime as dt
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import engine
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.models.user import User
from api.supplier_invoices import manage
from api.supplier_invoices.manage import uncredit_supplier_invoice
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.purchasing.si_fakes import insert_si, insert_supplier, put, rows
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ORIGINAL_ID = "11111111-1111-4111-8111-111111111111"
CREDIT_ID = "22222222-2222-4222-8222-222222222222"
AGAIN_ID = "33333333-3333-4333-8333-333333333333"
SAME_BYTES = "5a" * 32


class Log:
  """Records what the operation logged as an error."""

  def __init__(self) -> None:
    self.errors: list[tuple[str, dict[str, Any]]] = []

  def error(self, message: str, **context: Any) -> None:
    self.errors.append((message, context))

  def warning(self, message: str, **context: Any) -> None:
    raise AssertionError((message, context))


class Books:
  """A credited original with its document, and whatever the case registers beside it."""

  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user, self.log = session, company, user, Log()
    self.supplier = ""

  async def document(self, entry: UUID | None = None) -> UUID:
    document_id = uuid4()
    values = {
      "id": document_id,
      "user_id": self.user.id,
      "company_id": self.company,
      "storage_path": f"documents/{document_id}.pdf",
      "file_name": "faktura.pdf",
      "sha256_hash": SAME_BYTES,
      "journal_entry_id": entry,
    }
    await put(self.session, "document_attachments", values)
    return document_id

  async def invoice(self, invoice_id: str, **columns: Any) -> None:
    values = {"supplier_id": self.supplier, "supplier_invoice_number": f"LF-{invoice_id[:4]}", "total": 1000, "due_date": dt.date(2099, 12, 31), **columns}
    await insert_si(self.session, self.company, self.user.id, id=invoice_id, **values)

  async def credited(self, *, entry: UUID | None = None, credit_entry: UUID | None = None) -> None:
    self.supplier = await insert_supplier(self.session, self.company, self.user.id)
    await self.invoice(ORIGINAL_ID, status="credited", remaining_amount=0, document_id=await self.document(entry), registration_journal_entry_id=entry)
    await self.credit_of(ORIGINAL_ID, CREDIT_ID, credit_entry)

  async def credit_of(self, original: str, credit: str, entry: UUID | None = None) -> None:
    await self.invoice(credit, status="credited", remaining_amount=0, is_credit_note=True, credited_invoice_id=original, registration_journal_entry_id=entry)

  async def uncredit(self, *, dry_run: bool = False) -> OperationOutcome:
    ctx = OperationContext(session=self.session, company_id=self.company, user_id=self.user.id, log=self.log)
    return await uncredit_supplier_invoice(ctx, ORIGINAL_ID, dry_run=dry_run)

  async def statuses(self) -> dict[str, str]:
    found = await rows(self.session, "SELECT id, status FROM supplier_invoices WHERE company_id = :c", c=self.company)
    return {str(r["id"]): r["status"] for r in found}

  async def refuses(self, details: dict[str, str]) -> None:
    before = await self.statuses()
    for dry_run in (True, False):
      outcome = await self.uncredit(dry_run=dry_run)
      assert (outcome.ok, outcome.code, outcome.details) == (False, "SI_UNCREDIT_REGISTERED_AGAIN", details)
    assert await self.statuses() == before


@pytest.fixture
def books(session: AsyncSession, company: UUID, user: User) -> Books:
  return Books(session, company, user)


@pytest.fixture
def stornos(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
  calls: list[tuple[Any, ...]] = []

  async def reverse_entry(*args: Any, **_kwargs: Any) -> dict[str, Any]:
    calls.append(args)
    return {"id": "je-storno"}

  monkeypatch.setattr(engine, "reverse_entry", reverse_entry)
  return calls


class TestAngraKrediteringAfterTheUnderlagWasRegisteredAgain:
  async def test_is_refused_naming_the_invoice_that_registers_it_now_and_writes_nothing(self, books: Books) -> None:
    await books.credited()
    await books.invoice(AGAIN_ID, document_id=await books.document())
    await books.refuses({"supplier_invoice_id": AGAIN_ID})

  async def test_goes_ahead_when_that_registration_was_credited_too(self, books: Books) -> None:
    await books.credited()
    await books.invoice(AGAIN_ID, status="credited", remaining_amount=0, document_id=await books.document())
    await books.credit_of(AGAIN_ID, "44444444-4444-4444-8444-444444444444")
    outcome = await books.uncredit(dry_run=True)
    assert outcome.ok and outcome.dry_run
    assert outcome.preview is not None and outcome.preview["changed"] is True

  async def test_goes_ahead_when_the_underlag_was_never_registered_again(self, books: Books) -> None:
    await books.credited()
    outcome = await books.uncredit(dry_run=True)
    assert outcome.ok and outcome.dry_run
    assert outcome.preview is not None and outcome.preview["changed"] is True

  async def test_a_posted_verifikat_holding_a_copy_refuses_it_too_the_invoices_own_verifikat_never_does(
    self, books: Books, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # The credit note posted nothing, so the credit does not stand and only the invoice's own claim on it is left out.
    await books.credited(entry=await posted_entry(session, company, user))
    assert (await books.uncredit(dry_run=True)).ok
    other = await posted_entry(session, company, user)
    await books.document(other)
    await books.refuses({"journal_entry_id": str(other)})


class TestAngraKrediteringAndARegistrationOfTheSameUnderlag:
  async def answers(self, monkeypatch: pytest.MonkeyPatch, *answers: dict[str, str] | None) -> None:
    queue = list(answers)

    async def registered_again_as(*_args: Any) -> dict[str, str] | None:
      return queue.pop(0)

    monkeypatch.setattr(manage, "registered_again_as", registered_again_as)

  async def test_a_registration_between_the_first_check_and_the_storno_stops_the_undo_before_anything_is_written(
    self, books: Books, session: AsyncSession, company: UUID, user: User, stornos: list[tuple[Any, ...]], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await books.credited(credit_entry=await posted_entry(session, company, user))
    await self.answers(monkeypatch, None, {"supplier_invoice_id": AGAIN_ID})
    outcome = await books.uncredit()
    assert (outcome.ok, outcome.code, outcome.details) == (False, "SI_UNCREDIT_REGISTERED_AGAIN", {"supplier_invoice_id": AGAIN_ID})
    assert stornos == []
    assert await books.statuses() == {ORIGINAL_ID: "credited", CREDIT_ID: "credited"}

  async def test_one_that_slips_in_after_the_storno_is_logged_with_both_invoices(
    self, books: Books, session: AsyncSession, company: UUID, user: User, stornos: list[tuple[Any, ...]], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await books.credited(credit_entry=await posted_entry(session, company, user))
    await self.answers(monkeypatch, None, None, {"supplier_invoice_id": AGAIN_ID})
    outcome = await books.uncredit()
    assert outcome.ok and outcome.data is not None
    assert (outcome.data["changed"], outcome.data["reversal_entry_id"]) == (True, "je-storno")
    assert len(stornos) == 1
    [(message, context)] = books.log.errors
    assert "registered again while the credit was undone" in message
    assert context == {
      "error": "two live invoices for one underlag",
      "supplierInvoiceId": ORIGINAL_ID,
      "registeredAgainAs": {"supplier_invoice_id": AGAIN_ID},
    }
