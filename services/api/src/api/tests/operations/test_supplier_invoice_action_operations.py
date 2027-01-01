"""The supplier invoice action operations (src/lib/operations/supplier-invoice-actions.ts) called as a door calls them, on real rows and the
real engine. Their TS tests go through the v1 routes and the MCP server, which public_api and mcp port; the rules themselves are covered by
tests/purchasing."""

from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.operations.supplier_invoice_actions import (
  SUPPLIER_INVOICES_DELETE,
  SUPPLIER_INVOICES_MARK_BANK_ENTERED,
  SUPPLIER_INVOICES_UNCREDIT,
  SUPPLIER_INVOICES_UPDATE,
  SUPPLIER_INVOICES_UPDATE_ITEM_ACCOUNT,
)
from api.operations.types import Operation, OperationOutcome
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.operations.door import Door
from api.tests.purchasing.conftest import company as company
from api.tests.purchasing.si_fakes import insert_si, put, rows
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def door(session: AsyncSession, company: UUID, user: User) -> Door:
  return Door(session, company, user.id)


def refused(operation: Operation, outcome: OperationOutcome, code: str) -> None:
  assert (outcome.ok, outcome.code) == (False, code)
  assert code in operation.error_codes


async def invoice_row(door: Door, invoice: str) -> dict[str, Any] | None:
  found = await rows(door.session, "SELECT * FROM supplier_invoices WHERE id = :id", id=invoice)
  return found[0] if found else None


async def entries(door: Door) -> int:
  return (await rows(door.session, "SELECT count(*) AS n FROM journal_entries WHERE company_id = :c", c=door.company_id))[0]["n"]


class TestDelete:
  async def test_removes_an_unbooked_invoice(self, door: Door) -> None:
    invoice = await insert_si(door.session, door.company_id, door.user_id)
    outcome = await door.call(SUPPLIER_INVOICES_DELETE, {"supplier_invoice_id": invoice})
    assert outcome.data == {"supplier_invoice_id": invoice, "deleted": True}
    assert await invoice_row(door, invoice) is None

  async def test_a_dry_run_leaves_it(self, door: Door) -> None:
    invoice = await insert_si(door.session, door.company_id, door.user_id)
    outcome = await door.call(SUPPLIER_INVOICES_DELETE, {"supplier_invoice_id": invoice}, dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert await invoice_row(door, invoice) is not None

  async def test_refuses_a_booked_invoice(self, door: Door, user: User) -> None:
    entry = await posted_entry(door.session, door.company_id, user)
    invoice = await insert_si(door.session, door.company_id, door.user_id, registration_journal_entry_id=str(entry))
    refused(SUPPLIER_INVOICES_DELETE, await door.call(SUPPLIER_INVOICES_DELETE, {"supplier_invoice_id": invoice}), "SI_DELETE_HAS_BOOKING")
    assert await invoice_row(door, invoice) is not None

  async def test_another_companys_invoice_is_not_found(self, door: Door, user: User) -> None:
    other = await make_company(door.session, user, name="Annat AB", active=False)
    invoice = await insert_si(door.session, other, door.user_id)
    refused(SUPPLIER_INVOICES_DELETE, await door.call(SUPPLIER_INVOICES_DELETE, {"supplier_invoice_id": invoice}), "SI_NOT_FOUND")
    assert await invoice_row(door, invoice) is not None


class TestUncredit:
  async def credited(self, door: Door, user: User) -> tuple[str, str]:
    await insert_accounts(door.session, door.company_id, door.user_id, "2440", "4010")
    booked = str(await posted_entry(door.session, door.company_id, user, [("4010", 12500, 0), ("2440", 0, 12500)]))
    original = await insert_si(
      door.session,
      door.company_id,
      door.user_id,
      status="credited",
      remaining_amount=0,
      due_date="2099-12-31",
      approved_at="2026-01-15T10:00:00Z",
      arrival_number=118,
      registration_journal_entry_id=booked,
    )
    credit = str(await posted_entry(door.session, door.company_id, user, [("2440", 12500, 0), ("4010", 0, 12500)]))
    note = await insert_si(
      door.session,
      door.company_id,
      door.user_id,
      status="credited",
      is_credit_note=True,
      credited_invoice_id=original,
      remaining_amount=0,
      supplier_invoice_number="KREDIT-1",
      registration_journal_entry_id=credit,
    )
    # The verifikat above were inserted with their numbers: the series goes on after them.
    await door.session.execute(
      text("""
        INSERT INTO voucher_sequences (company_id, user_id, fiscal_period_id, voucher_series, last_number)
        SELECT company_id, CAST(:u AS uuid), fiscal_period_id, voucher_series, max(voucher_number) FROM journal_entries
        WHERE company_id = :c GROUP BY 1, 3, 4
      """),
      {"c": door.company_id, "u": door.user_id},
    )
    return original, note

  async def test_stornoes_the_credit_and_answers_the_restored_invoice(self, door: Door, user: User) -> None:
    original, note = await self.credited(door, user)
    outcome = await door.call(SUPPLIER_INVOICES_UNCREDIT, {"supplier_invoice_id": original})
    data = dict(outcome.data)
    storno = data.pop("reversal_entry_id")
    assert data == {
      "supplier_invoice": {
        "supplier_invoice_id": original,
        "arrival_number": 118,
        "supplier_invoice_number": "LF-001",
        "status": "approved",
        "invoice_date": "2024-06-01",
        "due_date": "2099-12-31",
        "currency": "SEK",
        "total": 12500,
        "remaining_amount": 12500,
        "registration_journal_entry_id": data["supplier_invoice"]["registration_journal_entry_id"],
      },
      "reversed_credit_note_id": note,
      "changed": True,
    }
    (entry,) = await rows(door.session, "SELECT status, reverses_id FROM journal_entries WHERE id = CAST(:id AS uuid)", id=storno)
    credit = await invoice_row(door, note)
    assert credit is not None
    assert credit["status"] == "reversed"
    assert (entry["status"], entry["reverses_id"]) == ("posted", credit["registration_journal_entry_id"])

  async def test_an_invoice_that_is_not_credited_is_left_as_it_is(self, door: Door) -> None:
    invoice = await insert_si(door.session, door.company_id, door.user_id)
    outcome = await door.call(SUPPLIER_INVOICES_UNCREDIT, {"supplier_invoice_id": invoice})
    assert outcome.data["supplier_invoice"]["supplier_invoice_id"] == invoice
    assert (outcome.data["changed"], outcome.data["reversal_entry_id"], outcome.data["reversed_credit_note_id"]) == (False, None, None)

  async def test_refuses_the_credit_notes_own_id_and_a_dry_run_posts_nothing(self, door: Door, user: User) -> None:
    original, note = await self.credited(door, user)
    before = await entries(door)
    preview = await door.call(SUPPLIER_INVOICES_UNCREDIT, {"supplier_invoice_id": original}, dry_run=True)
    assert (preview.ok, preview.dry_run) == (True, True)
    refused(SUPPLIER_INVOICES_UNCREDIT, await door.call(SUPPLIER_INVOICES_UNCREDIT, {"supplier_invoice_id": note}), "SI_UNCREDIT_CREDIT_NOTE")
    assert await entries(door) == before


class TestUpdateTheHeader:
  async def test_answers_the_header_without_the_columns_only_the_rules_read(self, door: Door) -> None:
    invoice = await insert_si(door.session, door.company_id, door.user_id, arrival_number=118, due_date="2099-07-01")
    body = {"supplier_invoice_id": invoice, "due_date": "2099-10-15", "payment_reference": "5501200018", "delivery_date": ""}
    outcome = await door.call(SUPPLIER_INVOICES_UPDATE, body)
    assert outcome.data == {
      "supplier_invoice_id": invoice,
      "arrival_number": 118,
      "supplier_invoice_number": "LF-001",
      "invoice_date": "2024-06-01",
      "due_date": "2099-10-15",
      "delivery_date": None,
      "payment_reference": "5501200018",
      "notes": None,
      "status": "registered",
      "currency": "SEK",
      "total": 12500,
      "remaining_amount": 12500,
      "registration_journal_entry_id": None,
    }

  async def test_a_dry_run_shows_the_changes_and_writes_nothing(self, door: Door) -> None:
    invoice = await insert_si(door.session, door.company_id, door.user_id, due_date="2099-07-01")
    outcome = await door.call(SUPPLIER_INVOICES_UPDATE, {"supplier_invoice_id": invoice, "due_date": "2099-10-15"}, dry_run=True)
    assert outcome.dry_run is True
    assert outcome.preview["supplier_invoice_id"] == invoice
    assert outcome.preview["changes"] == {"due_date": {"from": "2099-07-01", "to": "2099-10-15"}}
    assert {"id", "is_credit_note", "is_self_billed", "approved_at"} & set(outcome.preview) == set()
    row = await invoice_row(door, invoice)
    assert row is not None
    assert row["due_date"].isoformat() == "2099-07-01"

  async def test_refuses_nothing_to_change_a_settled_invoice_and_what_the_verifikat_holds(self, door: Door, user: User) -> None:
    entry = str(await posted_entry(door.session, door.company_id, user))
    booked = await insert_si(door.session, door.company_id, door.user_id, registration_journal_entry_id=entry)
    paid = await insert_si(door.session, door.company_id, door.user_id, status="paid", remaining_amount=0, paid_amount=12500)
    for body, code in (
      ({"supplier_invoice_id": booked}, "VALIDATION_ERROR"),
      ({"supplier_invoice_id": paid, "notes": "x"}, "SI_EDIT_INVALID_STATUS"),
      ({"supplier_invoice_id": booked, "invoice_date": "2024-06-02"}, "SI_EDIT_VERIFIKAT_LOCKED"),
    ):
      refused(SUPPLIER_INVOICES_UPDATE, await door.call(SUPPLIER_INVOICES_UPDATE, body), code)


class TestMoveALine:
  async def line(self, door: Door, invoice: str) -> str:
    values = {"supplier_invoice_id": invoice, "description": "Juridiskt biträde", "account_number": "6580", "line_total": 12500}
    return str((await put(door.session, "supplier_invoice_items", values))["id"])

  async def test_corrects_the_registration_verifikat_inside_itself(self, door: Door, user: User) -> None:
    entry = str(await posted_entry(door.session, door.company_id, user, [("6580", 12500, 0), ("2440", 0, 12500)]))
    invoice = await insert_si(door.session, door.company_id, door.user_id, registration_journal_entry_id=entry)
    item = await self.line(door, invoice)
    before = await entries(door)
    body = {"supplier_invoice_id": invoice, "supplier_invoice_item_id": item, "account_number": "6550"}
    preview = await door.call(SUPPLIER_INVOICES_UPDATE_ITEM_ACCOUNT, body, dry_run=True)
    assert (preview.ok, preview.dry_run) == (True, True)
    outcome = await door.call(SUPPLIER_INVOICES_UPDATE_ITEM_ACCOUNT, body)
    assert outcome.data == {"changed": True, "corrected": True}
    assert await entries(door) == before
    lines = await rows(
      door.session, "SELECT account_number, debit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(:e AS uuid) AND debit_amount > 0", e=entry
    )
    assert [(line["account_number"], line["debit_amount"]) for line in lines] == [("6550", 12500)]
    again = await door.call(SUPPLIER_INVOICES_UPDATE_ITEM_ACCOUNT, body)
    assert again.data == {"changed": False}

  async def test_an_unknown_line_is_not_found(self, door: Door) -> None:
    invoice = await insert_si(door.session, door.company_id, door.user_id)
    body = {"supplier_invoice_id": invoice, "supplier_invoice_item_id": str(uuid4()), "account_number": "6550"}
    refused(SUPPLIER_INVOICES_UPDATE_ITEM_ACCOUNT, await door.call(SUPPLIER_INVOICES_UPDATE_ITEM_ACCOUNT, body), "SI_ITEM_NOT_FOUND")


class TestTheBankMark:
  async def test_marks_keeps_the_first_timestamp_and_clears(self, door: Door) -> None:
    invoice = await insert_si(door.session, door.company_id, door.user_id, status="approved", approved_at="2026-01-15T10:00:00Z")
    preview = await door.call(SUPPLIER_INVOICES_MARK_BANK_ENTERED, {"supplier_invoice_id": invoice, "entered": True}, dry_run=True)
    assert preview.preview["bank_entered_at_before"] is None
    first = await door.call(SUPPLIER_INVOICES_MARK_BANK_ENTERED, {"supplier_invoice_id": invoice, "entered": True})
    assert first.data["supplier_invoice_id"] == invoice
    assert first.data["bank_entered_at"] is not None
    assert (await door.call(SUPPLIER_INVOICES_MARK_BANK_ENTERED, {"supplier_invoice_id": invoice, "entered": True})).data == first.data
    cleared = await door.call(SUPPLIER_INVOICES_MARK_BANK_ENTERED, {"supplier_invoice_id": invoice, "entered": False})
    assert cleared.data == {"supplier_invoice_id": invoice, "bank_entered_at": None}

  async def test_refuses_a_paid_invoice(self, door: Door) -> None:
    invoice = await insert_si(door.session, door.company_id, door.user_id, status="paid", remaining_amount=0, paid_amount=12500)
    outcome = await door.call(SUPPLIER_INVOICES_MARK_BANK_ENTERED, {"supplier_invoice_id": invoice, "entered": True})
    refused(SUPPLIER_INVOICES_MARK_BANK_ENTERED, outcome, "SI_BANK_ENTERED_NOT_PAYABLE")
