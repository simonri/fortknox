"""Port of src/lib/supplier-invoices/__tests__/update-header.test.ts (17): the one rule behind the dashboard PUT, the v1
PATCH and gnubok_update_supplier_invoice (crm#1848). The doors' own envelopes are tested with the routes and the tool.

The TS answered a mocked table; here the invoice is a row. `Header.payloads` and `wheres` are what the rule handed
update_rows, `statements` is every statement sent, and "the compare-and-swap lost" is another writer changing the row
between the read and the write (`interleave`).
"""

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.models.user import User
from api.supplier_invoices import update_header
from api.supplier_invoices.update_header import update_supplier_invoice_header
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.purchasing.si_fakes import SELF_BILLED, insert_si, rows
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PAST = "2000-01-01"
FUTURE = "2999-01-01"


class Header:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user
    self.ctx = OperationContext(session=session, company_id=company, user_id=user.id, log=structlog.get_logger())
    self.payloads: list[dict[str, Any]] = []
    self.wheres: list[str] = []
    self.params: list[dict[str, Any]] = []
    self.statements: list[str] = []
    self.interleave: Callable[[], Awaitable[None]] | None = None

  async def invoice(self, **overrides: Any) -> str:
    """STORED: an unbooked registered invoice due in the far future, 1000 left."""
    values = {"due_date": FUTURE, "remaining_amount": 1000, "invoice_date": "2026-06-30", "supplier_invoice_number": "F-1001", **overrides}
    invoice_id = await insert_si(self.session, self.company, self.user.id, **values)
    self.statements.clear()
    return invoice_id

  async def entry(self) -> str:
    return str(await posted_entry(self.session, self.company, self.user))

  async def change(self, invoice_id: str, **columns: Any) -> None:
    sets = ", ".join(f"{c} = :{c}" for c in columns)
    await self.session.execute(text(f"UPDATE supplier_invoices SET {sets} WHERE id = :id"), {**columns, "id": invoice_id})

  async def stored(self, invoice_id: str) -> dict[str, Any]:
    return (await rows(self.session, "SELECT * FROM supplier_invoices WHERE id = :id", id=invoice_id))[0]

  async def update(self, invoice_id: str, patch: Mapping[str, Any], **options: Any) -> OperationOutcome:
    return await update_supplier_invoice_header(self.ctx, invoice_id, patch, **options)


@pytest_asyncio.fixture
async def header(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Header]:
  h = Header(session, company, user)
  real = update_header.update_rows

  async def update(session: AsyncSession, table: str, values: Mapping[str, Any], where: str, params: Any = None, **kwargs: Any) -> Any:
    assert table == "supplier_invoices"
    h.payloads.append(dict(values))
    h.wheres.append(where)
    h.params.append(dict(params))
    if h.interleave is not None:
      await h.interleave()
    return await real(session, table, values, where, params, **kwargs)

  def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
    h.statements.append(statement)

  monkeypatch.setattr(update_header, "update_rows", update)
  connection = (await session.connection()).sync_connection
  event.listen(connection, "before_cursor_execute", record)
  yield h
  event.remove(connection, "before_cursor_execute", record)


def assert_refused(outcome: OperationOutcome, code: str, **details: Any) -> None:
  assert not outcome.ok
  assert outcome.code == code
  assert {key: (outcome.details or {}).get(key) for key in details} == details


class TestWhatItChanges:
  async def test_moves_the_due_date_of_an_unpaid_invoice_and_answers_the_stored_row(self, header: Header) -> None:
    invoice = await header.invoice()
    outcome = await header.update(invoice, {"due_date": "2999-02-01", "notes": "Ny förfallodag"})
    assert outcome.ok
    assert outcome.data is not None
    assert (outcome.data["id"], outcome.data["due_date"], outcome.data["notes"]) == (invoice, "2999-02-01", "Ny förfallodag")
    assert header.payloads == [{"due_date": "2999-02-01", "notes": "Ny förfallodag"}]
    # The write holds only while the invoice is still in the status the gate read.
    assert "status = :prev_status" in header.wheres[0]
    assert "company_id = CAST(:c AS uuid)" in header.wheres[0]
    assert (header.params[0]["prev_status"], header.params[0]["c"]) == ("registered", str(header.company))

  async def test_reads_and_writes_supplier_invoices_only_never_a_journal_entry_or_line(self, header: Header) -> None:
    invoice = await header.invoice(registration_journal_entry_id=await header.entry())
    assert (await header.update(invoice, {"due_date": "2999-02-01", "payment_reference": "5501200018"})).ok
    sent = [s for s in header.statements if "SAVEPOINT" not in s]
    assert len(sent) == 2
    assert sent[0].startswith("SELECT * FROM supplier_invoices WHERE")
    assert sent[1].startswith("UPDATE supplier_invoices SET")

  async def test_a_booked_invoice_still_takes_due_date_and_the_stored_number_and_date_sent_back(self, header: Header) -> None:
    invoice = await header.invoice(registration_journal_entry_id=await header.entry())
    outcome = await header.update(invoice, {"due_date": "2999-02-01", "invoice_date": "2026-06-30", "supplier_invoice_number": "F-1001"})
    assert outcome.ok
    assert len(header.payloads) == 1
    # Nothing the verifikat carries moves, so the entry column is not pinned.
    assert "registration_journal_entry_id" not in header.wheres[0]

  async def test_an_unbooked_invoice_takes_a_new_date_pinned_against_a_registration_entry_posted_meanwhile(self, header: Header) -> None:
    invoice = await header.invoice()
    assert (await header.update(invoice, {"invoice_date": "2026-07-15"})).ok
    assert header.payloads == [{"invoice_date": "2026-07-15"}]
    assert "registration_journal_entry_id IS NULL" in header.wheres[0]

  async def test_the_overdue_label_follows_the_due_date_both_ways_and_keeps_an_attest(self, header: Header) -> None:
    overdue = await header.invoice(status="overdue", due_date=PAST, approved_at="2026-01-01T08:00:00Z")
    assert (await header.update(overdue, {"due_date": FUTURE})).ok
    late = await header.invoice()
    assert (await header.update(late, {"due_date": PAST})).ok
    assert header.payloads == [{"due_date": FUTURE, "status": "approved"}, {"due_date": PAST, "status": "overdue"}]
    assert (await header.stored(overdue))["approved_at"] is not None

  async def test_keep_status_leaves_the_label_to_the_daily_check(self, header: Header) -> None:
    invoice = await header.invoice()
    assert (await header.update(invoice, {"due_date": PAST}, keep_status=True)).ok
    assert header.payloads == [{"due_date": PAST}]
    assert (await header.stored(invoice))["status"] == "registered"

  async def test_a_dry_run_answers_the_resulting_header_with_each_change_and_writes_nothing(self, header: Header) -> None:
    invoice = await header.invoice()
    outcome = await header.update(invoice, {"due_date": PAST, "supplier_invoice_number": "F-1001"}, dry_run=True)
    assert outcome.ok
    assert outcome.dry_run
    assert outcome.preview is not None
    assert (outcome.preview["id"], outcome.preview["due_date"], outcome.preview["status"]) == (invoice, PAST, "overdue")
    # The number sent back unchanged is not a change.
    assert outcome.preview["changes"] == {"due_date": {"from": FUTURE, "to": PAST}}
    assert header.payloads == []


class TestWhatItRefuses:
  async def test_an_update_with_no_field_is_a_validation_error_before_anything_is_read(self, header: Header) -> None:
    invoice = await header.invoice()
    assert_refused(await header.update(invoice, {}), "VALIDATION_ERROR")
    assert header.statements == []

  async def test_an_unknown_invoice_is_not_found(self, header: Header) -> None:
    assert_refused(await header.update(str(uuid4()), {"notes": "x"}), "SI_NOT_FOUND")
    assert header.payloads == []

  async def test_another_companys_invoice_is_not_found_dry_run_included(self, header: Header) -> None:
    invoice = await header.invoice()
    header.ctx = OperationContext(session=header.session, company_id=uuid4(), user_id=header.user.id, log=structlog.get_logger())
    assert_refused(await header.update(invoice, {"notes": "x"}), "SI_NOT_FOUND")
    assert_refused(await header.update(invoice, {"notes": "x"}, dry_run=True), "SI_NOT_FOUND")
    assert header.payloads == []

  @pytest.mark.parametrize("status", ["paid", "partially_paid", "credited", "reversed"])
  async def test_a_settled_invoice_is_refused(self, header: Header, status: str) -> None:
    invoice = await header.invoice(status=status)
    assert_refused(await header.update(invoice, {"due_date": FUTURE}), "SI_EDIT_INVALID_STATUS", currentStatus=status)
    assert header.payloads == []

  @pytest.mark.parametrize(
    ("patch", "fields"),
    [
      ({"invoice_date": "2026-07-15"}, ["invoice_date"]),
      ({"supplier_invoice_number": "F-2002"}, ["supplier_invoice_number"]),
      ({"invoice_date": "2026-07-15", "supplier_invoice_number": "F-2002", "due_date": FUTURE}, ["invoice_date", "supplier_invoice_number"]),
    ],
  )
  async def test_a_field_the_posted_registration_verifikat_carries_is_refused(self, header: Header, patch: dict[str, Any], fields: list[str]) -> None:
    entry = await header.entry()
    invoice = await header.invoice(registration_journal_entry_id=entry)
    for dry_run in (False, True):
      outcome = await header.update(invoice, patch, dry_run=dry_run)
      assert_refused(outcome, "SI_EDIT_VERIFIKAT_LOCKED", fields=fields, journal_entry_id=entry)
    assert header.payloads == []

  async def test_an_issued_self_billing_invoice_keeps_its_number(self, header: Header) -> None:
    await set_settings(header.session, header.company, accounting_method="accrual")
    invoice = await header.invoice(**SELF_BILLED)
    outcome = await header.update(invoice, {"supplier_invoice_number": "SF-099"})
    assert_refused(outcome, "SI_SELF_BILL_IMMUTABLE", fields=["supplier_invoice_number"])
    assert header.payloads == []

  async def test_a_doors_own_gate_is_asked_first_and_can_only_refuse(self, header: Header) -> None:
    def draft_only(existing: Mapping[str, Any]) -> OperationOutcome | None:
      return None if existing["status"] == "registered" else OperationOutcome(ok=False, code="SI_NOT_DRAFT")

    approved = await header.invoice(status="approved")
    assert_refused(await header.update(approved, {"notes": "x"}, door_gate=draft_only), "SI_NOT_DRAFT")
    paid = await header.invoice(status="paid")
    assert_refused(await header.update(paid, {"notes": "x"}, door_gate=lambda _existing: None), "SI_EDIT_INVALID_STATUS")
    assert header.payloads == []

  async def test_a_registration_entry_that_lands_between_the_read_and_the_write_is_reported_as_the_lock(self, header: Header) -> None:
    entry = await header.entry()
    invoice = await header.invoice()

    async def posted_meanwhile() -> None:
      await header.change(invoice, registration_journal_entry_id=entry)

    header.interleave = posted_meanwhile
    outcome = await header.update(invoice, {"invoice_date": "2026-07-15"})
    assert_refused(outcome, "SI_EDIT_VERIFIKAT_LOCKED", fields=["invoice_date"], journal_entry_id=entry, reason="race")

  async def test_a_payment_that_lands_between_the_read_and_the_write_is_a_conflict(self, header: Header) -> None:
    invoice = await header.invoice()

    async def paid_meanwhile() -> None:
      await header.change(invoice, status="paid")

    header.interleave = paid_meanwhile
    outcome = await header.update(invoice, {"notes": "x"})
    assert_refused(outcome, "SI_EDIT_CONFLICT", expectedStatus="registered", reason="race")
    assert (await header.stored(invoice))["notes"] is None

  async def test_a_failed_read_or_write_is_a_failure_never_a_silent_success(self, header: Header) -> None:
    invoice = await header.invoice()
    read_fails = await header.update(invoice, {"notes": "x"}, columns="no_such_column")
    assert_refused(read_fails, "UNKNOWN_ERROR")
    assert read_fails.error is not None
    assert header.payloads == []
    write_fails = await header.update(invoice, {"no_such_column": "x"})
    assert_refused(write_fails, "UNKNOWN_ERROR")
    assert write_fails.error is not None
    assert len(header.payloads) == 1
