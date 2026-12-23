"""Port of src/lib/documents/__tests__/inbox-item-claim.test.ts. The compare-and-set and the booking read run against
the migrated database instead of the TS's queued reads; the storno service is replaced as the TS mocked it, and a
failed statement is injected at repository.fetch, where the TS queued an `{ error }`."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import cancel_orphaned_entry
from api.documents import repository
from api.documents.inbox_item_claim import ClaimOptions, claim_inbox_item_for_entry, claim_inbox_item_or_reverse_entry, read_inbox_item_booking_state
from api.documents.repository import Fetched
from api.tests.documents.conftest import insert_doc, row, seed
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, insert_posted_journal_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class FetchSpy:
  """Records every statement repository.fetch runs; `fail` names a statement prefix to answer with an error instead."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch, fail: str | None = None) -> None:
    self.calls: list[tuple[str, dict[str, Any]]] = []
    self.fail = fail
    real = repository.fetch

    async def spy(session: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> Fetched:
      statement = " ".join(sql.split())
      self.calls.append((statement, dict(params or {})))
      if self.fail is not None and statement.startswith(self.fail):
        self.fail = None
        return Fetched(rows=[], error={"message": "connection reset"})
      return await real(session, sql, params)

    monkeypatch.setattr(repository, "fetch", spy)

  def statements(self, prefix: str) -> list[tuple[str, dict[str, Any]]]:
    return [call for call in self.calls if call[0].startswith(prefix)]


@pytest.fixture
def reversals(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
  calls: list[tuple[Any, ...]] = []

  async def reverse(session: AsyncSession, company_id: Any, user_id: Any, journal_entry_id: str, gap_explanation: str, storno_event: Any = None) -> None:
    calls.append((company_id, user_id, journal_entry_id, gap_explanation, storno_event))

  monkeypatch.setattr(cancel_orphaned_entry, "reverse_orphaned_journal_entry", reverse)
  return calls


async def _item(session: AsyncSession, s: Seeded, **columns: Any) -> UUID:
  values = {"company_id": s.company_id, "user_id": s.user_id, "status": "received", "source": "upload", **columns}
  names = ", ".join(values)
  binds = ", ".join(f":{k}" for k in values)
  return (await session.execute(text(f"INSERT INTO invoice_inbox_items ({names}) VALUES ({binds}) RETURNING id"), values)).scalar_one()


async def _entry(session: AsyncSession, s: Seeded, number: int = 1, status: str = "posted") -> UUID:
  if status == "cancelled":
    entry = await insert_draft_journal_entry(session, s, voucher_number=number)
  else:
    entry = await insert_posted_journal_entry(session, s, voucher_number=number, fiscal_period_id=s.fiscal_period_id)
  if status != "posted":
    await session.execute(text("UPDATE journal_entries SET status = :st WHERE id = :id"), {"st": status, "id": entry})
  return entry


async def _supplier_invoice(session: AsyncSession, s: Seeded) -> UUID:
  supplier_id = uuid4()
  await session.execute(
    text("INSERT INTO suppliers (id, user_id, company_id, name) VALUES (:id, :u, :c, 'Test Leverantör AB')"),
    {"id": supplier_id, "u": s.user_id, "c": s.company_id},
  )
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, total, remaining_amount)
      VALUES (:id, :u, :c, :sup, 1, 'SI-1', '2026-06-01', '2026-06-30', 1000, 1000)
    """),
    {"id": invoice_id, "u": s.user_id, "c": s.company_id, "sup": supplier_id},
  )
  return invoice_id


async def _pointer(session: AsyncSession, item: UUID) -> Any:
  found = await row(session, "SELECT created_journal_entry_id FROM invoice_inbox_items WHERE id = :id", id=item)
  assert found is not None
  return found["created_journal_entry_id"]


class TestClaimInboxItemForEntry:
  async def test_claims_an_empty_pointer_only_while_no_supplier_invoice_holds_the_item(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed(session)
    entry = await _entry(session, s)
    item = await _item(session, s)
    spy = FetchSpy(monkeypatch)
    assert await claim_inbox_item_for_entry(session, s.company_id, str(item), str(entry)) == {"status": "claimed"}
    assert await _pointer(session, item) == entry
    [(update, _)] = spy.statements("UPDATE invoice_inbox_items")
    assert "SET created_journal_entry_id = " in update and "matched_transaction_id" not in update
    assert "created_journal_entry_id IS NULL AND created_supplier_invoice_id IS NULL" in update

    held = await _item(session, s, created_supplier_invoice_id=await _supplier_invoice(session, s))
    assert await claim_inbox_item_for_entry(session, s.company_id, str(held), str(entry)) == {"status": "taken"}
    assert await _pointer(session, held) is None

  async def test_answers_taken_when_the_compare_and_set_matched_no_row(self, session: AsyncSession) -> None:
    s = await seed(session)
    winner, loser = await _entry(session, s, 1), await _entry(session, s, 2)
    item = await _item(session, s, created_journal_entry_id=winner)
    assert await claim_inbox_item_for_entry(session, s.company_id, str(item), str(loser)) == {"status": "taken"}
    assert await _pointer(session, item) == winner

  async def test_compares_against_a_stale_pointer_it_was_told_to_replace(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed(session)
    reversed_entry = await _entry(session, s, 1, "reversed")
    entry = await _entry(session, s, 2)
    item = await _item(session, s, created_journal_entry_id=reversed_entry)
    spy = FetchSpy(monkeypatch)
    claim = await claim_inbox_item_for_entry(session, s.company_id, str(item), str(entry), ClaimOptions(expected=str(reversed_entry)))
    assert claim == {"status": "claimed"}
    [(update, params)] = spy.statements("UPDATE invoice_inbox_items")
    assert params["expected"] == str(reversed_entry)
    assert "created_journal_entry_id IS NULL" not in update and "created_supplier_invoice_id IS NULL" in update
    assert await _pointer(session, item) == entry


class TestClaimInboxItemOrReverseEntry:
  async def test_reverses_nothing_when_the_claim_lands(self, session: AsyncSession, reversals: list[tuple[Any, ...]]) -> None:
    s = await seed(session)
    entry = await _entry(session, s)
    item = await _item(session, s)
    assert await claim_inbox_item_or_reverse_entry(session, s.company_id, s.user_id, str(item), str(entry)) == {"status": "claimed"}
    assert reversals == []

  async def test_reverses_its_own_verifikat_when_another_booking_holds_the_item(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, reversals: list[tuple[Any, ...]]
  ) -> None:
    s = await seed(session)
    winner, loser = await _entry(session, s, 1), await _entry(session, s, 2)
    item = await _item(session, s, created_journal_entry_id=winner)
    spy = FetchSpy(monkeypatch)
    assert await claim_inbox_item_or_reverse_entry(session, s.company_id, s.user_id, str(item), str(loser)) == {"status": "taken"}
    assert reversals == [(s.company_id, s.user_id, str(loser), reversals[0][3], None)]
    assert isinstance(reversals[0][3], str) and reversals[0][3]
    # Nothing to release: the row holds someone else's stamp.
    assert len(spy.statements("UPDATE invoice_inbox_items")) == 1

  async def test_releases_a_claim_that_may_have_landed_before_reversing_back_to_the_value_it_replaced(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, reversals: list[tuple[Any, ...]]
  ) -> None:
    s = await seed(session)
    old, entry = await _entry(session, s, 1, "reversed"), await _entry(session, s, 2)
    item = await _item(session, s, created_journal_entry_id=old)
    spy = FetchSpy(monkeypatch, fail="UPDATE invoice_inbox_items")
    claim = await claim_inbox_item_or_reverse_entry(session, s.company_id, s.user_id, str(item), str(entry), ClaimOptions(expected=str(old)))
    assert claim["status"] == "failed"
    release = spy.statements("UPDATE invoice_inbox_items")[1]
    assert release[1]["restore"] == str(old) and release[1]["je"] == str(entry)
    assert "AND created_journal_entry_id = " in release[0]
    assert len(reversals) == 1
    assert await _pointer(session, item) == old

  async def test_a_lost_claims_storno_carries_the_doors_own_event(self, session: AsyncSession, reversals: list[tuple[Any, ...]]) -> None:
    s = await seed(session)
    winner, loser = await _entry(session, s, 1), await _entry(session, s, 2)
    item = await _item(session, s, created_journal_entry_id=winner)

    def event() -> dict[str, Any]:
      return {"type": "ledger.storno"}

    options = ClaimOptions(storno_event=event)
    assert await claim_inbox_item_or_reverse_entry(session, s.company_id, s.user_id, str(item), str(loser), options) == {"status": "taken"}
    assert reversals[0][4] is event


class TestReadInboxItemBookingState:
  async def test_missing_item(self, session: AsyncSession) -> None:
    s = await seed(session)
    assert await read_inbox_item_booking_state(session, s.company_id, str(uuid4())) == {"state": "missing"}

  async def test_open_item_with_an_empty_pointer_reads_no_verifikat(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed(session)
    item = await _item(session, s)
    spy = FetchSpy(monkeypatch)
    assert await read_inbox_item_booking_state(session, s.company_id, str(item)) == {"state": "open", "replaces": None}
    assert spy.statements("SELECT status FROM journal_entries") == []

  async def test_an_open_item_carries_its_extracted_underlag_for_the_doors_own_checks(self, session: AsyncSession) -> None:
    s = await seed(session)
    extracted = {"invoice": {"currency": "EUR"}, "totals": {"total": 100}}
    item = await _item(session, s)
    await session.execute(
      text("UPDATE invoice_inbox_items SET extracted_data = CAST(:e AS jsonb) WHERE id = :id"),
      {"e": '{"invoice": {"currency": "EUR"}, "totals": {"total": 100}}', "id": item},
    )
    assert await read_inbox_item_booking_state(session, s.company_id, str(item)) == {"state": "open", "replaces": None, "extracted_data": extracted}

  async def test_an_open_item_carries_its_own_document_the_underlag_a_door_that_books_it_links(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seed(session)
    doc = await insert_doc(session, s)
    item = await _item(session, s, document_id=doc)
    spy = FetchSpy(monkeypatch)
    assert await read_inbox_item_booking_state(session, s.company_id, str(item)) == {"state": "open", "replaces": None, "document_id": str(doc)}
    assert "document_id" in spy.calls[0][0]

  async def test_a_booked_item_answers_no_document_to_link(self, session: AsyncSession) -> None:
    s = await seed(session)
    invoice = await _supplier_invoice(session, s)
    item = await _item(session, s, created_supplier_invoice_id=invoice, document_id=await insert_doc(session, s))
    assert await read_inbox_item_booking_state(session, s.company_id, str(item)) == {
      "state": "booked",
      "journal_entry_id": None,
      "supplier_invoice_id": str(invoice),
    }

  async def test_a_supplier_invoice_books_the_item(self, session: AsyncSession) -> None:
    s = await seed(session)
    invoice = await _supplier_invoice(session, s)
    item = await _item(session, s, created_supplier_invoice_id=invoice)
    assert await read_inbox_item_booking_state(session, s.company_id, str(item)) == {
      "state": "booked",
      "journal_entry_id": None,
      "supplier_invoice_id": str(invoice),
    }

  async def test_a_live_verifikat_on_its_document_books_the_item_stamp_or_not(self, session: AsyncSession) -> None:
    s = await seed(session)
    held = await _entry(session, s)
    item = await _item(session, s, document_id=await insert_doc(session, s, journal_entry_id=held))
    assert await read_inbox_item_booking_state(session, s.company_id, str(item)) == {
      "state": "booked",
      "journal_entry_id": str(held),
      "supplier_invoice_id": None,
    }

  async def test_a_reversed_verifikat_on_its_document_does_not(self, session: AsyncSession) -> None:
    s = await seed(session)
    gone = await _entry(session, s, 1, "reversed")
    doc = await insert_doc(session, s, journal_entry_id=gone)
    item = await _item(session, s, document_id=doc)
    # The TS row named no document_id; a real row carries the one its hold is read from.
    assert await read_inbox_item_booking_state(session, s.company_id, str(item)) == {"state": "open", "replaces": None, "document_id": str(doc)}

  async def test_a_stale_pointer_stays_replaceable_unless_a_live_verifikat_holds_the_document(self, session: AsyncSession) -> None:
    s = await seed(session)
    gone = await _entry(session, s, 1, "reversed")
    stale = await _item(session, s, created_journal_entry_id=gone)
    assert await read_inbox_item_booking_state(session, s.company_id, str(stale)) == {"state": "open", "replaces": str(gone)}

    correction = await _entry(session, s, 2)
    held = await _item(session, s, created_journal_entry_id=gone, document_id=await insert_doc(session, s, journal_entry_id=correction))
    assert await read_inbox_item_booking_state(session, s.company_id, str(held)) == {
      "state": "booked",
      "journal_entry_id": str(correction),
      "supplier_invoice_id": None,
    }

  async def test_a_posted_verifikat_books_the_item(self, session: AsyncSession) -> None:
    s = await seed(session)
    entry = await _entry(session, s)
    item = await _item(session, s, created_journal_entry_id=entry)
    assert await read_inbox_item_booking_state(session, s.company_id, str(item)) == {
      "state": "booked",
      "journal_entry_id": str(entry),
      "supplier_invoice_id": None,
    }

  @pytest.mark.parametrize("status", ["reversed", "cancelled"])
  async def test_a_pointer_at_a_spent_verifikat_is_stale_and_replaceable(self, session: AsyncSession, status: str) -> None:
    s = await seed(session)
    entry = await _entry(session, s, 1, status)
    item = await _item(session, s, created_journal_entry_id=entry)
    assert await read_inbox_item_booking_state(session, s.company_id, str(item)) == {"state": "open", "replaces": str(entry)}

  async def test_a_read_error_is_an_error_never_open(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed(session)
    entry = await _entry(session, s)
    item = await _item(session, s, created_journal_entry_id=entry)
    FetchSpy(monkeypatch, fail="SELECT status FROM journal_entries")
    assert (await read_inbox_item_booking_state(session, s.company_id, str(item)))["state"] == "error"
