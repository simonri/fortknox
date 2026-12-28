"""DELETE /import/bank-file/{id}/undo (port of src/app/api/import/bank-file/[id]/undo/__tests__/route.test.ts, and of
src/lib/import/bank-file/__tests__/undo.test.ts and src/lib/import/__tests__/undo-bank-file-import.pg.test.ts below it).
The TS mocked the undo service; here the undo runs against the rows it deletes and reports."""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
import structlog
from api.bookkeeping.fiscal_year_service import OperationContext
from api.models.user import User
from api.sie.bank_file import undo
from api.tests.fixtures.pg import Seeded, insert_company_member, insert_fiscal_period, insert_posted_journal_entry, insert_user
from api.tests.import_export.conftest import insert_import, insert_transaction
from api.tests.parties.conftest import anonymous, as_viewer, insert_row, refuse
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def _url(import_id: UUID | str) -> str:
  return f"/import/bank-file/{import_id}/undo"


async def _status(session: AsyncSession, import_id: UUID) -> str:
  return (await session.execute(text("SELECT status FROM bank_file_imports WHERE id = :i"), {"i": import_id})).scalar_one()


async def _transactions(session: AsyncSession, company: UUID) -> set[UUID]:
  return set((await session.execute(text("SELECT id FROM transactions WHERE company_id = :c"), {"c": company})).scalars())


async def _set_role(session: AsyncSession, company: UUID, user: User, role: str) -> None:
  await session.execute(text("UPDATE company_members SET role = :r WHERE company_id = :c AND user_id = :u"), {"r": role, "c": company, "u": user.id})


@pytest_asyncio.fixture
async def imported(session: AsyncSession, company: UUID, user: User) -> tuple[UUID, UUID]:
  """A completed import with one unbooked row."""
  import_id = await insert_import(session, company, user.id)
  return import_id, await insert_transaction(session, company, user.id, bank_file_import_id=import_id, external_id="unbooked")


@pytest.mark.asyncio
class TestUndoBankFileImport:
  async def test_answers_401_when_unauthenticated(self, app: FastAPI, session: AsyncSession, company: UUID, imported: tuple[UUID, UUID]) -> None:
    import_id, row = imported
    assert (await anonymous(app, "DELETE", _url(import_id))).status_code == 401
    assert await _transactions(session, company) == {row}

  async def test_answers_403_for_a_viewer(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, imported: tuple[UUID, UUID]
  ) -> None:
    import_id, row = imported
    await as_viewer(session, company, user)
    assert (await client.delete(_url(import_id))).status_code == 403
    assert await _transactions(session, company) == {row}

  async def test_maps_the_rpc_role_rejection_to_forbidden(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, imported: tuple[UUID, UUID], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """The write checks the role itself: a caller whose pre-check passed and who is no admin when it runs."""

    async def passed(*args: Any) -> None:
      return None

    monkeypatch.setattr(undo.operations, "require_company_admin", passed)
    await _set_role(session, company, user, "member")
    import_id, row = imported

    response = await client.delete(_url(import_id))

    assert response.status_code == 403
    error = response.json()["error"]
    assert (error["code"], error["message"]) == ("BANK_FILE_UNDO_FORBIDDEN", "Endast ägare eller administratörer kan ångra en bankfilsimport.")
    assert await _transactions(session, company) == {row}
    assert await _status(session, import_id) == "completed"

  async def test_maps_an_unknown_import_to_not_found(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.delete(_url(uuid4()))
    assert response.status_code == 404
    error = response.json()["error"]
    assert (error["code"], error["message"], error["message_en"]) == (
      "BANK_FILE_UNDO_NOT_FOUND",
      "Bankfilsimporten kunde inte hittas.",
      "Bank file import not found.",
    )

  async def test_deletes_the_unbooked_rows_and_reports_what_it_left(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, imported: tuple[UUID, UUID]
  ) -> None:
    import_id, _unbooked = imported
    stamp = {"bank_file_import_id": import_id}
    await insert_transaction(session, company, user.id, **stamp, external_id="ignored", is_ignored=True)
    period = await insert_fiscal_period(session, user.id, company)
    entry = await insert_posted_journal_entry(session, Seeded(user.id, company, period), voucher_number=1)
    booked = await insert_transaction(session, company, user.id, **stamp, external_id="booked", journal_entry_id=entry, amount=1000)
    linked = await insert_transaction(session, company, user.id, **stamp, external_id="linked")
    await insert_row(
      session,
      "transaction_voucher_links",
      {"company_id": company, "user_id": user.id, "transaction_id": linked, "journal_entry_id": entry, "allocated_amount": 250},
    )
    matched = await insert_transaction(session, company, user.id, **stamp, external_id="matched")
    await insert_row(session, "payment_match_log", {"user_id": user.id, "transaction_id": matched, "action": "auto_suggested"})
    unstamped = await insert_transaction(session, company, user.id, external_id="of no import")
    other_import = await insert_import(session, company, user.id, file_hash="b" * 64)
    of_other = await insert_transaction(session, company, user.id, bank_file_import_id=other_import, external_id="of another import")

    response = await client.delete(_url(import_id))

    assert response.status_code == 200
    assert response.json() == {"success": True, "deletedTransactions": 2, "skippedBooked": 2, "skippedMatchHistory": 1}
    assert await _transactions(session, company) == {booked, linked, matched, unstamped, of_other}
    assert await _status(session, import_id) == "undone"
    trace = (
      await session.execute(
        text("SELECT actor_id, old_state, new_state FROM audit_log WHERE company_id = :c AND table_name = 'transactions' AND record_id = :i"),
        {"c": company, "i": import_id},
      )
    ).one()
    assert trace.actor_id == user.id
    assert trace.old_state == {"bank_file_import_id": str(import_id), "filename": "kontoutdrag-2026.csv"}
    assert trace.new_state == {"deleted_transactions": 2, "skipped_booked": 2, "skipped_match_history": 1}

  async def test_answers_the_failed_envelope_when_the_database_refuses(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, imported: tuple[UUID, UUID]
  ) -> None:
    import_id, row = imported
    await refuse(session, "transactions", when="BEFORE DELETE", message="statement timeout")

    response = await client.delete(_url(import_id))

    assert response.status_code == 400
    error = response.json()["error"]
    assert (error["code"], error["message"], error["message_en"]) == (
      "BANK_FILE_UNDO_FAILED",
      "Bankfilsimporten kunde inte ångras.",
      "Failed to undo bank file import.",
    )
    assert error["details"]["reason"] == "Kunde inte ångra importen: statement timeout"
    assert await _transactions(session, company) == {row}
    assert await _status(session, import_id) == "completed"

  async def test_refuses_an_import_that_is_not_completed(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    import_id = await insert_import(session, company, user.id, status="processing")
    row = await insert_transaction(session, company, user.id, bank_file_import_id=import_id, external_id="unbooked")

    response = await client.delete(_url(import_id))

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "BANK_FILE_UNDO_NOT_COMPLETED"
    assert await _transactions(session, company) == {row}

  async def test_refuses_a_member_before_any_write(
    self,
    client: httpx.AsyncClient,
    session: AsyncSession,
    company: UUID,
    user: User,
    imported: tuple[UUID, UUID],
    monkeypatch: pytest.MonkeyPatch,
  ) -> None:
    async def no_write(*args: Any) -> None:
      raise AssertionError("the pre-check refuses first")

    monkeypatch.setattr(undo, "undo_bank_file_import", no_write)
    await _set_role(session, company, user, "member")

    response = await client.delete(_url(imported[0]))

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "BANK_FILE_UNDO_FORBIDDEN"


@pytest.mark.asyncio
class TestUndoBankFileImportRpc:
  """What the write checks itself, whatever its caller checked before."""

  async def test_refuses_an_import_that_is_not_completed(self, session: AsyncSession, company: UUID, user: User) -> None:
    import_id = await insert_import(session, company, user.id, status="processing")
    row = await insert_transaction(session, company, user.id, bank_file_import_id=import_id, external_id="unbooked")
    with pytest.raises(undo._UndoRefused, match="is not in completed status"):
      await undo.undo_bank_file_import(session, company, import_id, user.id)
    assert await _transactions(session, company) == {row}

  async def test_refuses_a_plain_member_and_a_stranger(self, session: AsyncSession, company: UUID, imported: tuple[UUID, UUID]) -> None:
    import_id, row = imported
    member = await insert_user(session)
    await insert_company_member(session, company, member, "member")
    for actor in (member, uuid4()):
      with pytest.raises(undo._UndoForbidden, match="owners and admins"):
        await undo.undo_bank_file_import(session, company, import_id, actor)
    assert await _transactions(session, company) == {row}
    assert await _status(session, import_id) == "completed"


@pytest.mark.asyncio
class TestUndoBankImportOutcome:
  """The parts of the shared operation the dashboard route does not reach (v1 and MCP do)."""

  @staticmethod
  def _ctx(session: AsyncSession, company: UUID, user: User) -> OperationContext:
    return OperationContext(session=session, company_id=company, user_id=user.id, log=structlog.get_logger())

  async def test_a_dry_run_counts_and_writes_nothing(self, session: AsyncSession, company: UUID, user: User, imported: tuple[UUID, UUID]) -> None:
    import_id, row = imported
    matched = await insert_transaction(session, company, user.id, bank_file_import_id=import_id, external_id="matched")
    await insert_row(session, "payment_match_log", {"user_id": user.id, "transaction_id": matched, "action": "auto_suggested"})

    outcome = await undo.undo_bank_import(self._ctx(session, company, user), transaction_id=row, dry_run=True)

    assert outcome.ok
    assert outcome.preview["bank_file_import_id"] == str(import_id)
    assert {k: v for k, v in outcome.preview.items() if isinstance(v, int)} == {
      "would_delete_transactions": 1,
      "skipped_booked": 0,
      "skipped_match_history": 1,
      "posted_entries_touched": 0,
    }
    assert await _transactions(session, company) == {row, matched}
    assert await _status(session, import_id) == "completed"

  async def test_an_import_it_could_not_look_up_is_not_called_missing(
    self, session: AsyncSession, company: UUID, user: User, imported: tuple[UUID, UUID]
  ) -> None:
    import_id, row = imported
    await session.execute(text("ALTER TABLE bank_file_imports RENAME COLUMN status TO unreadable"))

    outcome = await undo.undo_bank_import(self._ctx(session, company, user), import_id)

    assert (outcome.ok, outcome.code) == (False, "BANK_FILE_UNDO_FAILED")
    assert outcome.error is not None
    assert await _transactions(session, company) == {row}

  async def test_a_row_of_no_import_names_none(self, session: AsyncSession, company: UUID, user: User) -> None:
    row = await insert_transaction(session, company, user.id, external_id="of no import")
    ctx = self._ctx(session, company, user)

    unstamped = await undo.undo_bank_import(ctx, transaction_id=row)
    unknown = await undo.undo_bank_import(ctx, transaction_id=uuid4())

    assert (unstamped.code, unstamped.details["reason"]) == ("BANK_FILE_UNDO_NOT_FOUND", "The transaction did not come from a bank file import.")
    assert (unknown.code, unknown.details["reason"]) == ("BANK_FILE_UNDO_NOT_FOUND", "No transaction with this id in the company.")
