"""Port of src/lib/supplier-invoices/__tests__/released-underlag.test.ts (32): the underlag of a credited supplier invoice
is released for a new registration. The item's pointer at the credited invoice, the verifikat its document stays on and
the credited invoice's use of the document hold nothing any more, and the new registration gets a byte-identical copy.
Released only while the credit stands and nothing else books the underlag: a live invoice, a live verifikat (with the
document or a copy) and a credit note still hold it.

The TS held the rows in a double; here they are real, and the item is read with INBOX_ITEM_DOCUMENT_HOLD. "Reads nothing"
is a session that must not be touched. The verifikat copy is mocked, as in the TS; the floating
one is archived for real.
"""

import hashlib
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.document_service import upload_documents_bucket_object
from api.documents import link_document
from api.documents.inbox_item_state import INBOX_ITEM_DOCUMENT_HOLD
from api.models.user import User
from api.supplier_invoices.released_underlag import (
  DocumentForRegistration,
  copy_released_underlag,
  document_for_registration,
  registered_again_as,
  released_for_registration,
  releases_its_underlag,
  releases_its_underlag_now,
)
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import replica
from api.tests.purchasing.si_fakes import insert_si, insert_supplier, put, rows
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

SI, CN, SI_2, CN_2, SI_3 = (str(UUID(int=n)) for n in range(1, 6))
DOC, COPY = UUID(int=11), UUID(int=12)
ITEM = UUID(int=21)
SAME_BYTES, OTHER_BYTES = "5a" * 32, "6b" * 32
NOTHING = {"supplier_invoice_id": None, "copy_from_document_id": None}
UNAVAILABLE = DocumentForRegistration(ok=False, reason="document_unavailable")
USED = "document_already_used"


class Books:
  """The rows of one company, and the reported case: SI registered from DOC on `je1`, credited by CN on `je_cn`."""

  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user
    self.supplier = ""
    self.je1: UUID | None = None
    self.je_cn: UUID | None = None

  async def entry(self, status: str = "posted") -> UUID:
    entry_id = await posted_entry(self.session, self.company, self.user)
    if status != "posted":
      async with replica(self.session):
        await self.session.execute(text("UPDATE journal_entries SET status = :s WHERE id = :id"), {"s": status, "id": entry_id})
    return entry_id

  async def document(self, document_id: UUID, entry: UUID | None = None, sha256_hash: str = SAME_BYTES) -> UUID:
    values = {
      "id": document_id,
      "user_id": self.user.id,
      "company_id": self.company,
      "storage_path": f"documents/{self.company}/{document_id}.pdf",
      "file_name": "faktura.pdf",
      "sha256_hash": sha256_hash,
      "journal_entry_id": entry,
    }
    await put(self.session, "document_attachments", values)
    return document_id

  async def invoice(self, invoice_id: str, **columns: Any) -> None:
    self.supplier = self.supplier or await insert_supplier(self.session, self.company, self.user.id)
    values = {"supplier_id": self.supplier, "supplier_invoice_number": f"LF-{invoice_id[-4:]}", "status": "credited", **columns}
    await insert_si(self.session, self.company, self.user.id, id=invoice_id, **values)

  async def credit_note(self, invoice_id: str = CN, original: str | None = SI, **columns: Any) -> None:
    await self.invoice(invoice_id, is_credit_note=True, credited_invoice_id=original, **columns)

  async def credited(self, credit_entry_status: str = "posted") -> None:
    self.je1, self.je_cn = await self.entry(), await self.entry(credit_entry_status)
    await self.document(DOC, self.je1)
    await self.invoice(SI, registration_journal_entry_id=self.je1, document_id=DOC)
    await self.credit_note(registration_journal_entry_id=self.je_cn)

  async def credited_off_the_books(self) -> None:
    """A kontantmetod credit: neither invoice posted a verifikat."""
    await self.document(DOC)
    await self.invoice(SI, document_id=DOC)
    await self.credit_note()

  async def registered_again(self, entry: UUID | None) -> None:
    await self.document(COPY, entry)
    await self.invoice(SI_2, status="registered", registration_journal_entry_id=entry, document_id=COPY)

  async def item(self, pointer: str | None = SI) -> dict[str, Any]:
    async with replica(self.session):
      await put(
        self.session,
        "invoice_inbox_items",
        {"id": ITEM, "user_id": self.user.id, "company_id": self.company, "document_id": DOC, "created_supplier_invoice_id": pointer, "status": "received"},
      )
    [row] = await rows(
      self.session, f"SELECT id, document_id, created_supplier_invoice_id, created_journal_entry_id, {INBOX_ITEM_DOCUMENT_HOLD} FROM invoice_inbox_items"
    )
    return row

  async def released(self, pointer: str | None = SI, company: UUID | None = None) -> tuple[dict[str, Any], dict[str, str | None]]:
    item, release = await released_for_registration(self.session, company or self.company, await self.item(pointer))
    assert "document_hold" not in item
    for key in ("created_supplier_invoice_id", "document_journal_entry_id"):
      item[key] = str(item[key]) if item[key] else None
    return item, release

  async def for_registration(self) -> DocumentForRegistration:
    return await document_for_registration(self.session, self.company, str(DOC))

  async def again(self, document_id: UUID | None = DOC) -> dict[str, str] | None:
    return await registered_again_as(self.session, self.company, {"id": SI, "document_id": document_id})


@pytest.fixture
def books(session: AsyncSession, company: UUID, user: User) -> Books:
  return Books(session, company, user)


class TestReleasesItsUnderlag:
  def test_a_credited_or_reversed_original_may_release_it(self) -> None:
    assert releases_its_underlag({"status": "credited", "is_credit_note": False}) is True
    assert releases_its_underlag({"status": "reversed", "is_credit_note": False}) is True

  def test_a_live_invoice_holds_it_and_so_does_a_credit_note_which_rests_at_credited_too(self) -> None:
    for status in ("registered", "approved", "overdue", "paid", "partially_paid"):
      assert releases_its_underlag({"status": status, "is_credit_note": False}) is False
    assert releases_its_underlag({"status": "credited", "is_credit_note": True}) is False


@pytest.mark.asyncio
class TestReleasedForRegistration:
  async def test_an_item_whose_invoice_was_credited_is_free_and_its_document_goes_on_as_a_copy(self, books: Books) -> None:
    await books.credited()
    item, release = await books.released()
    assert (item["created_supplier_invoice_id"], item["document_journal_entry_id"]) == (None, None)
    assert release == {"supplier_invoice_id": SI, "copy_from_document_id": str(DOC)}

  async def test_an_item_whose_invoice_still_stands_stays_converted(self, books: Books) -> None:
    je1 = await books.entry()
    await books.document(DOC, je1)
    await books.invoice(SI, status="approved", registration_journal_entry_id=je1, document_id=DOC)
    item, release = await books.released()
    assert (item["created_supplier_invoice_id"], item["document_journal_entry_id"]) == (SI, str(je1))
    assert release == NOTHING

  async def test_a_credit_whose_verifikat_was_reversed_by_hand_releases_nothing_the_registration_books_the_purchase_again(self, books: Books) -> None:
    await books.credited("reversed")
    item, release = await books.released()
    assert (item["created_supplier_invoice_id"], item["document_journal_entry_id"]) == (SI, str(books.je1))
    assert release == NOTHING

  async def test_an_underlag_registered_again_on_a_copy_is_held_by_that_invoice_the_item_answers_as_converted_to_it(self, books: Books) -> None:
    await books.credited()
    await books.registered_again(await books.entry())
    item, release = await books.released()
    assert item["created_supplier_invoice_id"] == SI_2
    assert release == NOTHING

  async def test_a_purchase_booked_again_on_another_verifikat_with_a_copy_holds_it_the_item_answers_as_booked_there(self, books: Books) -> None:
    await books.credited()
    bank = await books.entry()
    await books.document(COPY, bank)
    item, release = await books.released()
    assert (item["created_supplier_invoice_id"], item["document_journal_entry_id"]) == (SI, str(bank))
    assert release == NOTHING

  async def test_a_copy_of_the_original_on_the_kreditfakturas_own_verifikat_holds_nothing(self, books: Books) -> None:
    await books.credited()
    await books.document(COPY, books.je_cn)
    _, release = await books.released()
    assert release == {"supplier_invoice_id": SI, "copy_from_document_id": str(DOC)}

  async def test_a_document_on_a_reversed_verifikat_no_released_invoice_owns_keeps_the_plain_reading_and_no_copy(self, books: Books) -> None:
    await books.document(DOC, await books.entry("reversed"))
    item, release = await books.released(pointer=None)
    assert item["document_journal_entry_id"] is None
    assert release == NOTHING

  async def test_a_kontantmetod_credit_left_the_document_on_no_verifikat_the_document_itself_is_the_underlag_again(self, books: Books) -> None:
    await books.credited_off_the_books()
    item, release = await books.released()
    assert item["created_supplier_invoice_id"] is None
    assert release == {"supplier_invoice_id": SI, "copy_from_document_id": None}

  async def test_an_invoice_of_another_company_releases_nothing(self, books: Books) -> None:
    await books.credited()
    item, release = await books.released(company=uuid4())
    assert (item["created_supplier_invoice_id"], item["document_journal_entry_id"]) == (SI, str(books.je1))
    assert release == NOTHING

  async def test_fails_closed_when_the_invoice_cannot_be_read(self, books: Books) -> None:
    await books.credited()
    row = await books.item()
    with pytest.raises(DBAPIError):
      async with books.session.begin_nested():
        await books.session.execute(text("ALTER TABLE supplier_invoices RENAME TO supplier_invoices_gone"))
        await released_for_registration(books.session, books.company, row)


@pytest.mark.asyncio
class TestDocumentForRegistration:
  async def test_a_document_nothing_holds_is_taken_as_it_is(self, books: Books) -> None:
    await books.document(DOC)
    assert await books.for_registration() == DocumentForRegistration(ok=True, copy=False)

  async def test_the_underlag_of_a_credited_invoice_is_released_as_a_copy_while_its_verifikat_keeps_it(self, books: Books) -> None:
    await books.credited()
    assert await books.for_registration() == DocumentForRegistration(ok=True, copy=True)

  async def test_a_credited_invoice_that_never_reached_the_books_leaves_the_document_itself(self, books: Books) -> None:
    await books.credited_off_the_books()
    assert await books.for_registration() == DocumentForRegistration(ok=True, copy=False)

  async def test_a_live_invoice_on_the_document_refuses_it_as_used(self, books: Books) -> None:
    await books.document(DOC)
    await books.invoice(SI, status="registered", document_id=DOC)
    assert await books.for_registration() == DocumentForRegistration(ok=False, reason=USED, supplier_invoice_id=SI)

  async def test_a_credit_note_on_the_document_holds_it(self, books: Books) -> None:
    await books.document(DOC)
    await books.invoice(SI)
    await books.credit_note(document_id=DOC)
    assert await books.for_registration() == DocumentForRegistration(ok=False, reason=USED, supplier_invoice_id=CN)

  @pytest.mark.parametrize("status", ["posted", "reversed"])
  async def test_a_document_on_a_verifikat_no_released_invoice_owns_is_unavailable(self, books: Books, status: str) -> None:
    await books.document(DOC, await books.entry(status))
    assert await books.for_registration() == UNAVAILABLE

  async def test_a_credit_whose_verifikat_was_reversed_by_hand_keeps_the_document_unavailable(self, books: Books) -> None:
    await books.credited("reversed")
    assert await books.for_registration() == UNAVAILABLE

  async def test_the_underlag_registered_again_on_a_copy_is_used(self, books: Books) -> None:
    await books.credited()
    await books.registered_again(await books.entry())
    assert await books.for_registration() == DocumentForRegistration(ok=False, reason=USED, supplier_invoice_id=SI_2)

  async def test_the_underlag_booked_again_on_another_verifikat_with_a_copy_is_unavailable(self, books: Books) -> None:
    await books.credited()
    await books.document(COPY, await books.entry())
    assert await books.for_registration() == UNAVAILABLE

  async def test_another_companys_document_is_unavailable_and_so_is_a_malformed_id(self, books: Books) -> None:
    await books.document(DOC)
    assert await document_for_registration(books.session, uuid4(), str(DOC)) == UNAVAILABLE
    assert await document_for_registration(books.session, books.company, "doc-1") == UNAVAILABLE


@pytest.mark.asyncio
class TestRegisteredAgainAs:
  async def test_names_the_live_invoice_that_holds_a_copy_of_the_credited_invoices_underlag(self, books: Books) -> None:
    await books.credited()
    await books.registered_again(None)
    assert await books.again() == {"supplier_invoice_id": SI_2}

  async def test_names_the_verifikat_that_books_a_copy_of_it(self, books: Books) -> None:
    await books.credited()
    bank = await books.entry()
    await books.document(COPY, bank)
    assert await books.again() == {"journal_entry_id": str(bank)}

  async def test_names_nothing_when_every_other_use_was_credited_too_or_is_another_document(self, books: Books) -> None:
    await books.credited()
    await books.document(COPY)
    await books.invoice(SI_2, document_id=COPY)
    await books.credit_note(CN_2, SI_2)
    await books.invoice(SI_3, status="registered", document_id=await books.document(uuid4(), sha256_hash=OTHER_BYTES))
    assert await books.again() is None

  async def test_never_counts_the_asking_invoices_own_verifikat_also_once_it_stands_again(self, books: Books) -> None:
    je1 = await books.entry()
    await books.document(DOC, je1)
    await books.invoice(SI, status="registered", registration_journal_entry_id=je1, document_id=DOC)
    assert await books.again() is None

  async def test_finds_the_live_invoice_however_many_byte_identical_documents_the_company_holds(self, books: Books) -> None:
    await books.credited()
    many = [await books.document(uuid4()) for _ in range(120)]
    await books.invoice(SI_2, status="registered", document_id=many[-1])
    assert await books.again() == {"supplier_invoice_id": SI_2}

  async def test_an_invoice_without_an_underlag_names_nothing_and_reads_nothing(self, company: UUID) -> None:
    untouchable: Any = SimpleNamespace()
    assert await registered_again_as(untouchable, company, {"id": SI, "document_id": None}) is None


@pytest.mark.asyncio
class TestReleasesItsUnderlagNow:
  @pytest.mark.parametrize(("credit_entry", "releases"), [("posted", True), ("reversed", False)])
  async def test_reads_whether_the_credit_stands(self, books: Books, credit_entry: str, releases: bool) -> None:
    await books.credited(credit_entry)
    [invoice] = await rows(books.session, "SELECT id, status, is_credit_note, registration_journal_entry_id FROM supplier_invoices WHERE id = :id", id=SI)
    assert await releases_its_underlag_now(books.session, books.company, invoice) is releases


@pytest.mark.asyncio
class TestCopyReleasedUnderlag:
  async def registered(self, books: Books) -> None:
    await books.document(DOC)
    await books.invoice(SI_2, status="registered", document_id=DOC)

  async def copy(self, books: Books, entry: UUID | None) -> str:
    return await copy_released_underlag(
      books.session,
      books.company,
      books.user.id,
      source_document_id=str(DOC),
      supplier_invoice_id=SI_2,
      journal_entry_id=str(entry) if entry else None,
    )

  async def names(self, books: Books) -> UUID:
    [invoice] = await rows(books.session, "SELECT document_id FROM supplier_invoices WHERE id = :id", id=SI_2)
    return invoice["document_id"]  # type: ignore[no-any-return]

  async def test_copies_onto_the_new_registration_verifikat_booked_from_the_document_and_the_invoice_names_the_copy(
    self, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await self.registered(books)
    entry, copy_id = await books.entry(), await books.document(COPY)
    calls: list[tuple[Any, ...]] = []

    async def link(_session: Any, *args: Any, link_basis: dict[str, Any]) -> Any:
      calls.append((*args, link_basis["link_basis"]))
      return SimpleNamespace(document={"id": copy_id})

    monkeypatch.setattr(link_document, "link_document_copy_to_voucher", link)
    assert await self.copy(books, entry) == str(copy_id)
    assert calls == [(books.company, books.user.id, link_document.LinkDocumentInput(document_id=str(DOC), journal_entry_id=str(entry)), "user_created")]
    assert await self.names(books) == copy_id

    # Only while the invoice still names the original.
    other = await books.document(uuid4())
    await books.session.execute(text("UPDATE supplier_invoices SET document_id = :d WHERE id = :id"), {"d": other, "id": SI_2})
    await self.copy(books, entry)
    assert await self.names(books) == other

  async def test_with_no_verifikat_now_the_copy_waits_on_no_verifikat_for_the_booking_to_anchor_it(self, books: Books) -> None:
    pdf = b"%PDF-1.4 the supplier invoice as it was received"
    path = f"documents/{books.company}/{DOC}.pdf"
    assert await upload_documents_bucket_object(path, pdf, "application/pdf", upsert=False) is None
    await books.document(DOC, await books.entry(), hashlib.sha256(pdf).hexdigest())
    await books.invoice(SI_2, status="registered", document_id=DOC)
    copy_id = await self.copy(books, None)
    assert copy_id != str(DOC)
    assert str(await self.names(books)) == copy_id
    [copy] = await rows(books.session, "SELECT journal_entry_id, sha256_hash FROM document_attachments WHERE id = CAST(:id AS uuid)", id=copy_id)
    assert copy == {"journal_entry_id": None, "sha256_hash": hashlib.sha256(pdf).hexdigest()}

  async def test_a_refused_copy_raises_and_the_invoice_keeps_the_original(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    await self.registered(books)

    async def refuse(*_args: Any, **_kwargs: Any) -> Any:
      return link_document.LinkDocumentRefusal(code="PERIOD_LOCKED", details={"period": {}})

    monkeypatch.setattr(link_document, "link_document_copy_to_voucher", refuse)
    with pytest.raises(RuntimeError, match="PERIOD_LOCKED"):
      await self.copy(books, await books.entry())
    assert await self.names(books) == DOC
