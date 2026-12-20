"""src/lib/documents/__tests__/inbox-delete-several.test.ts: removing several inbox items is the single removal once
per item (deleteInboxItems over deleteInboxItem): the guard for an item that became a supplier invoice or was booked
holds per item, a refusal or a failure never stops the rest, and only what was removed leaves a decision row.

The suggestion-log calls are spied on as the TS's vi.mock did (their port is agent.api.26's); the rows are real, and
the TS's count of statements is the count of reads and deletes the spy over repository.fetch saw.
"""

from datetime import date
from uuid import uuid4

import pytest
from api.common.logger import Logger
from api.documents.inbox_item_actions import delete_inbox_items
from api.documents.repository import Fetched
from api.tests.documents.conftest import insert_doc, row
from api.tests.documents.inbox_removal_spies import BOOM, DecisionSpies, StatementHook, spies_fixture, statements_fixture  # noqa: F401 (fixtures)
from api.tests.documents.test_document_actions import ctx_of, insert_item
from api.tests.documents.test_inbox_match import insert_supplier
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def open_item(session: AsyncSession, seeded: Seeded, **columns: object) -> str:
  return str(await insert_item(session, seeded, document_id=await insert_doc(session, seeded), **columns))


def recorded(spies: DecisionSpies) -> list[str]:
  return [str(args[0]["inboxItemId"]) for args in spies.decisions]


async def exists(session: AsyncSession, item: str) -> bool:
  return await row(session, "SELECT id FROM invoice_inbox_items WHERE id = :i", i=item) is not None


def counting(statements: list[StatementHook]) -> list[str]:
  seen: list[str] = []

  def hook(sql: str, params: dict[str, object]) -> None:
    if "invoice_inbox_items" in sql:
      seen.append(sql.split()[0])

  statements.append(hook)
  return seen


class TestDeleteInboxItems:
  async def test_removes_each_open_item_and_records_each_as_its_own_dismissal(self, session: AsyncSession, seeded: Seeded, spies: DecisionSpies) -> None:
    a, b = await open_item(session, seeded), await open_item(session, seeded)

    results = await delete_inbox_items(ctx_of(session, seeded), [a, b])

    assert results == [{"id": a, "removed": True}, {"id": b, "removed": True}]
    assert len(spies.snapshots) == 2
    assert recorded(spies) == [a, b]
    assert not await exists(session, a)
    assert not await exists(session, b)

  async def test_refuses_a_booked_item_and_one_that_became_a_supplier_invoice_and_still_removes_the_others(
    self, session: AsyncSession, seeded: Seeded, spies: DecisionSpies, statements: list[StatementHook]
  ) -> None:
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    supplier = await insert_supplier(session, seeded)
    invoice = (
      await session.execute(
        text("""
          INSERT INTO supplier_invoices (company_id, user_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date)
          VALUES (:c, :u, :s, 1, 'F-1', :d, :d) RETURNING id
        """),
        {"c": seeded.company_id, "u": seeded.user_id, "s": supplier, "d": date(2026, 11, 1)},
      )
    ).scalar_one()
    a = await open_item(session, seeded)
    booked = await open_item(session, seeded, created_journal_entry_id=entry)
    converted = await open_item(session, seeded, created_supplier_invoice_id=invoice)
    missing = str(uuid4())
    z = await open_item(session, seeded)
    seen = counting(statements)

    results = await delete_inbox_items(ctx_of(session, seeded), [a, booked, converted, missing, z])

    assert results == [
      {"id": a, "removed": True},
      {"id": booked, "removed": False, "code": "INBOX_ITEM_DELETE_BOOKED"},
      {"id": converted, "removed": False, "code": "INBOX_ITEM_DELETE_CONVERTED"},
      {"id": missing, "removed": False, "code": "INBOX_ITEM_NOT_FOUND"},
      {"id": z, "removed": True},
    ]
    # Seven reads and writes in all: the three refused items were read and never written.
    assert len(seen) == 7
    assert seen.count("DELETE") == 2
    assert recorded(spies) == [a, z]
    assert await exists(session, booked)
    assert await exists(session, converted)

  async def test_a_failed_delete_or_a_thrown_error_is_that_items_outcome_and_the_next_item_is_still_removed(
    self, session: AsyncSession, seeded: Seeded, spies: DecisionSpies, statements: list[StatementHook], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    a, b, c = await open_item(session, seeded), await open_item(session, seeded), await open_item(session, seeded)
    statements.append(lambda sql, params: Fetched(rows=[], error=BOOM) if sql.startswith("DELETE") and str(params.get("id")) == a else None)
    # The first item's snapshot is the default; the second item's throws.
    spies.snapshot_failures.add(b)
    errors: list[str] = []
    monkeypatch.setattr(Logger, "error", lambda self, message, *args: errors.append(message))

    results = await delete_inbox_items(ctx_of(session, seeded), [a, b, c])

    assert results == [
      {"id": a, "removed": False, "code": "UNKNOWN_ERROR"},
      {"id": b, "removed": False, "code": "UNKNOWN_ERROR"},
      {"id": c, "removed": True},
    ]
    assert len(errors) == 2
    assert await exists(session, a)
    assert await exists(session, b)
    assert not await exists(session, c)

  async def test_takes_an_id_named_twice_once(self, session: AsyncSession, seeded: Seeded, spies: DecisionSpies, statements: list[StatementHook]) -> None:
    a = await open_item(session, seeded)
    seen = counting(statements)

    assert await delete_inbox_items(ctx_of(session, seeded), [a, a]) == [{"id": a, "removed": True}]
    assert len(seen) == 2
