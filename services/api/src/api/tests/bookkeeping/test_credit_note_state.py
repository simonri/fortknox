"""Port of src/lib/bookkeeping/__tests__/credit-note-state.test.ts (7 cases, 15 runs), with the statuses of
creditable-statuses.ts (untested upstream). The PostgREST twins are SQL conditions here, read by Postgres itself over the
TS's rows."""

from typing import Any

import pytest
from api.bookkeeping.credit_note_state import CREDIT_NOTE_SQL, EXCLUDE_CREDIT_NOTES_SQL, HAS_ISSUE_STEP_SQL, is_credit_note_document, is_settled_credit_note
from api.bookkeeping.creditable_statuses import is_creditable_invoice_status, is_creditable_supplier_invoice_status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class TestIsCreditNoteDocument:
  def test_is_a_link_to_the_original(self) -> None:
    assert is_credit_note_document({"credited_invoice_id": "inv-1", "total": -100}) is True
    assert is_credit_note_document({"credited_invoice_id": "inv-1"}) is True

  def test_is_a_total_below_zero_for_one_imported_without_a_link(self) -> None:
    assert is_credit_note_document({"credited_invoice_id": None, "total": -0.01}) is True
    assert is_credit_note_document({"total": "-500.00"}) is True

  def test_is_neither_on_an_ordinary_invoice_a_zero_total_or_a_row_that_did_not_read_the_columns(self) -> None:
    assert is_credit_note_document({"credited_invoice_id": None, "total": 100}) is False
    assert is_credit_note_document({"credited_invoice_id": None, "total": 0}) is False
    assert is_credit_note_document({"total": None}) is False
    assert is_credit_note_document({}) is False


class TestIsSettledCreditNote:
  def test_is_a_credit_note_the_migration_left_at_credited(self) -> None:
    assert is_settled_credit_note({"status": "credited", "total": -500}) is True
    assert is_settled_credit_note({"status": "credited", "credited_invoice_id": "inv-1", "total": -500}) is True

  def test_is_not_the_original_a_credit_note_reverses_nor_one_issued_here(self) -> None:
    assert is_settled_credit_note({"status": "credited", "total": 500}) is False
    assert is_settled_credit_note({"status": "sent", "credited_invoice_id": "inv-1", "total": -500}) is False


ROWS = [(None, 100), (None, 0), (None, -100), ("inv-1", -100), ("inv-1", 0)]


async def holds(session: AsyncSession, condition: str, credited: str | None, total: int) -> bool:
  statement = f"SELECT {condition} FROM (SELECT CAST(:credited AS text) AS credited_invoice_id, CAST(:total AS numeric) AS total) i"
  return (await session.execute(text(statement), {"credited": credited, "total": total})).scalar_one()


@pytest.mark.asyncio
class TestTheSqlTwinsReadThePredicate:
  @pytest.mark.parametrize(("credited", "total"), ROWS)
  async def test_exclude_credit_notes_keeps_exactly_what_the_predicate_calls_no_credit_note(
    self, session: AsyncSession, credited: str | None, total: int
  ) -> None:
    row: dict[str, Any] = {"credited_invoice_id": credited, "total": total}
    assert await holds(session, EXCLUDE_CREDIT_NOTES_SQL, credited, total) is not is_credit_note_document(row)

  @pytest.mark.parametrize(("credited", "total"), ROWS)
  async def test_the_or_arms_match_exactly_what_the_predicate_calls_a_credit_note(self, session: AsyncSession, credited: str | None, total: int) -> None:
    row: dict[str, Any] = {"credited_invoice_id": credited, "total": total}
    assert await holds(session, CREDIT_NOTE_SQL, credited, total) is is_credit_note_document(row)

  async def test_only_a_negative_row_without_a_link_has_no_issue_step(self, session: AsyncSession) -> None:
    assert [await holds(session, HAS_ISSUE_STEP_SQL, *row) for row in ROWS] == [True, True, False, True, True]


def test_kreditera_is_offered_on_an_issued_invoice_and_on_an_attested_unpaid_supplier_invoice() -> None:
  statuses = ["draft", "sent", "paid", "overdue", "partially_paid", "credited", "registered", "approved", None]
  assert [s for s in statuses if is_creditable_invoice_status(s)] == ["sent", "paid", "overdue"]
  assert [s for s in statuses if is_creditable_supplier_invoice_status(s)] == ["overdue", "approved"]
