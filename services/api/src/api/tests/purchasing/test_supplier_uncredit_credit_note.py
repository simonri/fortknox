"""Port of src/lib/supplier-invoices/__tests__/uncredit-credit-note.test.ts (6): "Ångra kreditering" undoes a credit from
the original invoice, never from the credit note. A credit note rests at 'credited' as well (SUPPLIER_CREDIT_NOTE_STATUS),
so its own id passed the "is it credited" gate: the dry run, and with it the MCP staging, promised to restore the credit
note as an invoice to pay, and the commit tried to write that, which supplier_invoices_credit_note_not_payable refuses.

The TS queued the credit note's row and asserted which tables were read; here the rows are real, the statements are
counted, and the rows are compared afterwards.
"""

from collections.abc import AsyncGenerator, Generator
from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.structured_errors import get_error_entry
from api.events.bus import event_bus
from api.models.user import User
from api.supplier_invoices.manage import uncredit_supplier_invoice
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.purchasing.si_fakes import insert_si, insert_supplier, rows
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ORIGINAL_ID = "11111111-1111-4111-8111-111111111111"
CREDIT_ID = "22222222-2222-4222-8222-222222222222"
SUPPLIER_ID = "55555555-5555-4555-8555-555555555555"


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  events: list[Any] = []

  async def emit(evt: Any, *_args: Any, **_kwargs: Any) -> None:
    events.append(evt)

  monkeypatch.setattr(event_bus, "emit", emit)
  return events


@pytest_asyncio.fixture(autouse=True)
async def credited_original(session: AsyncSession, company: UUID, user: User) -> AsyncGenerator[None]:
  await insert_supplier(session, company, user.id, supplier_id=SUPPLIER_ID)
  await insert_si(session, company, user.id, id=ORIGINAL_ID, supplier_id=SUPPLIER_ID, status="credited", total=1000, remaining_amount=0)
  yield


async def credit_note(session: AsyncSession, company: UUID, user: User, **overrides: Any) -> None:
  """A credit note as Kreditera writes it: 'credited', nothing to pay, its original named, past due today."""
  values: dict[str, Any] = {
    "id": CREDIT_ID,
    "supplier_id": SUPPLIER_ID,
    "supplier_invoice_number": "KREDIT-LF-001",
    "status": "credited",
    "is_credit_note": True,
    "credited_invoice_id": ORIGINAL_ID,
    "total": 1000,
    "remaining_amount": 0,
    "invoice_date": date(2026, 11, 2),
    "due_date": date(2026, 11, 2),
    "registration_journal_entry_id": await posted_entry(session, company, user),
    **overrides,
  }
  await insert_si(session, company, user.id, **values)


class Run:
  """One uncredit, with the statements it sent."""

  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session = session
    self.ctx = OperationContext(session=session, company_id=company, user_id=user.id, log=structlog.get_logger("test"))
    self.statements: list[str] = []

  async def __call__(self, *, dry_run: bool) -> OperationOutcome:
    connection = (await self.session.connection()).sync_connection

    def before(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
      if not statement.upper().startswith(("SAVEPOINT", "RELEASE", "ROLLBACK")):
        self.statements.append(statement)

    event.listen(connection, "before_cursor_execute", before)
    try:
      return await uncredit_supplier_invoice(self.ctx, CREDIT_ID, dry_run=dry_run)
    finally:
      event.remove(connection, "before_cursor_execute", before)

  def read_only_the_named_row(self) -> bool:
    return len(self.statements) == 1 and "FROM supplier_invoices" in self.statements[0]


@pytest.fixture
def run(session: AsyncSession, company: UUID, user: User) -> Generator[Run]:
  yield Run(session, company, user)


async def statuses(session: AsyncSession, company: UUID) -> dict[str, str]:
  return {str(r["id"]): r["status"] for r in await rows(session, "SELECT id, status FROM supplier_invoices WHERE company_id = :c", c=company)}


class TestUncreditACreditNotesOwnId:
  async def test_is_a_registered_400_with_a_swedish_sentence_that_sends_the_user_to_the_original(self) -> None:
    entry = get_error_entry("SI_UNCREDIT_CREDIT_NOTE")
    assert entry is not None
    assert entry.http_status == 400
    assert "originalfakturan" in entry.message_sv
    assert "Ångra kreditering" in entry.message_sv
    assert entry.remediation is not None and "credited_invoice_id" in entry.remediation["description"]
    assert not entry.retryable

  async def test_sends_no_one_to_an_original_that_is_not_the_way_none_linked_or_the_credit_already_undone(self) -> None:
    entry = get_error_entry("SI_UNCREDIT_CREDIT_NOTE")
    assert entry is not None and entry.remediation is not None
    assert "krediterad originalfaktura och inte redan ångrad" in entry.message_sv
    assert "Annars går krediteringen inte att ångra här" in entry.message_sv
    assert "a null credited_invoice_id links no original" in entry.message_en
    assert "a reversed credit note is already undone" in entry.message_en
    description = entry.remediation["description"]
    assert "ask the person" in description
    assert "details.credit_note_status is reversed" in description

  async def test_a_dry_run_refuses_it_so_neither_a_preview_nor_a_staged_proposal_promises_a_restore(
    self, session: AsyncSession, company: UUID, user: User, run: Run
  ) -> None:
    await credit_note(session, company, user)
    outcome = await run(dry_run=True)
    assert (outcome.ok, outcome.code) == (False, "SI_UNCREDIT_CREDIT_NOTE")
    assert outcome.details == {"credit_note_id": CREDIT_ID, "credit_note_status": "credited", "credited_invoice_id": ORIGINAL_ID}
    # Refused on the row the id names: no credit note lookup, no verifikat read.
    assert run.read_only_the_named_row(), run.statements

  async def test_the_commit_refuses_it_and_writes_nothing_no_storno_no_status_no_event(
    self, session: AsyncSession, company: UUID, user: User, run: Run, emitted: list[Any]
  ) -> None:
    await credit_note(session, company, user)
    before = await statuses(session, company)
    outcome = await run(dry_run=False)
    assert (outcome.ok, outcome.code) == (False, "SI_UNCREDIT_CREDIT_NOTE")
    assert run.read_only_the_named_row(), run.statements
    assert await statuses(session, company) == before
    assert emitted == []

  async def test_an_imported_credit_note_that_names_no_original_is_refused_the_same_way(
    self, session: AsyncSession, company: UUID, user: User, run: Run
  ) -> None:
    await credit_note(session, company, user, credited_invoice_id=None, registration_journal_entry_id=None)
    outcome = await run(dry_run=False)
    assert (outcome.ok, outcome.code) == (False, "SI_UNCREDIT_CREDIT_NOTE")
    assert (outcome.details["credit_note_id"], outcome.details["credited_invoice_id"]) == (CREDIT_ID, None)

  async def test_a_credit_note_already_undone_is_refused_too_never_answered_as_a_no_op_on_the_credit_note(
    self, session: AsyncSession, company: UUID, user: User, run: Run
  ) -> None:
    # The status says the credit is already undone: its original may carry a newer credit since.
    await credit_note(session, company, user, status="reversed")
    before = await statuses(session, company)
    outcome = await run(dry_run=False)
    assert (outcome.ok, outcome.code) == (False, "SI_UNCREDIT_CREDIT_NOTE")
    assert (outcome.details["credit_note_status"], outcome.details["credited_invoice_id"]) == ("reversed", ORIGINAL_ID)
    assert await statuses(session, company) == before
