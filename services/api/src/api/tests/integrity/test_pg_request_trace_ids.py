"""Port of tests/pg/request-trace-ids.pg.test.ts (migration 20261109090000): the request trace id on pending_operations,
business_events and suggestion_log.

- each table takes a W3C trace-id (32 lowercase hex) or NULL, and its named CHECK refuses anything else;
- a member's own INSERT may carry it (business_events, suggestion_log). Accounted ran it as the authenticated role under
  the table grant and policies; Fortknox has no database roles (PLAN 4.1 step 4), so it runs under `as_user()`, the
  app.* context the triggers read;
- the append-only rows keep it as written: UPDATE stays refused;
- each table has the partial (company_id, trace_id) index.
"""

import json
import re
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.tests.fixtures.pg import Seeded, as_user, insert_transaction, refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
MALFORMED = [
  "4BF92F3577B34DA6A3CE929D0E0E4736",  # uppercase
  "4bf92f3577b34da6a3ce929d0e0e473",  # 31 characters
  "4bf92f3577b34da6a3ce929d0e0e47360",  # 33 characters
  "4bf92f3577b34da6a3ce929d0e0e473g",  # not hex
  "",
]

SUGGESTIONS = json.dumps(
  [{"source": "pending_operation", "source_id": "op", "rank": 0, "proposal": {"operation_type": "categorize_transaction"}, "confidence": None}]
)
FINAL = json.dumps({"journal_entry_id": None, "account": "5410", "vat_treatment": "standard_25", "lines": []})
UUID_SHAPE = re.compile(r"^[0-9a-f-]{36}$")


class Books:
  def __init__(self, s: Seeded, transaction_id: UUID) -> None:
    self.s = s
    self.transaction_id = transaction_id


@pytest_asyncio.fixture
async def books(session: AsyncSession) -> Books:
  s = await seed_company(session)
  return Books(s, await insert_transaction(session, s.company_id, s.user_id))


async def stage(session: AsyncSession, b: Books, trace_id: str | None) -> str:
  # Staging runs on the server: pending_operations has no member INSERT.
  return str(
    await scalar(
      session,
      """
        INSERT INTO pending_operations (user_id, company_id, operation_type, title, params, trace_id)
        VALUES (:u, :c, 'create_supplier', 'Skapa leverantör', '{}', :t)
        RETURNING id
      """,
      u=b.s.user_id,
      c=b.s.company_id,
      t=trace_id,
    )
  )


async def record_event(session: AsyncSession, b: Books, trace_id: str | None) -> str:
  event_id = uuid4()
  await session.execute(
    text("INSERT INTO business_events (id, company_id, kind, occurred_on, trace_id) VALUES (:id, :c, 'bank.categorized', '2026-03-14', :t)"),
    {"id": event_id, "c": b.s.company_id, "t": trace_id},
  )
  return str(event_id)


async def receipt(session: AsyncSession, b: Books, trace_id: str | None) -> str:
  return str(
    await scalar(
      session,
      """
        INSERT INTO suggestion_log
          (company_id, kind, transaction_id, suggestions, acted_on, final, outcome, actor_type, resolved_by, trace_id)
        VALUES (:c, 'bank_line', :tx, CAST(:suggestions AS jsonb), 0, CAST(:final AS jsonb), 'accepted', 'user', :u, :t)
        RETURNING id
      """,
      c=b.s.company_id,
      tx=b.transaction_id,
      suggestions=SUGGESTIONS,
      final=FINAL,
      u=b.s.user_id,
      t=trace_id,
    )
  )


WRITERS = {"pending_operations": stage, "business_events": record_event, "suggestion_log": receipt}


class TestTraceIdFormat:
  @pytest.mark.parametrize("table", list(WRITERS))
  async def test_takes_a_trace_id_or_null_and_refuses_a_malformed_one(self, session: AsyncSession, books: Books, table: str) -> None:
    write = WRITERS[table]
    assert UUID_SHAPE.match(await write(session, books, TRACE_ID))
    assert UUID_SHAPE.match(await write(session, books, None))
    for bad in MALFORMED:
      async with refused(session, f"{table}_trace_id_format"):
        await write(session, books, bad)


class TestTraceIdUnderTheExistingTriggers:
  async def test_a_member_records_a_business_event_and_a_receipt_with_a_trace_id_and_reads_it_back(self, session: AsyncSession, books: Books) -> None:
    async with as_user(session, books.s.user_id, books.s.company_id):
      event_id = await record_event(session, books, TRACE_ID)
      receipt_id = await receipt(session, books, TRACE_ID)
      read = {
        "event": await scalar(session, "SELECT trace_id FROM business_events WHERE id = :id", id=event_id),
        "receipt": await scalar(session, "SELECT trace_id FROM suggestion_log WHERE id = :id", id=receipt_id),
      }
    assert read == {"event": TRACE_ID, "receipt": TRACE_ID}

  async def test_the_append_only_rows_keep_their_trace_id(self, session: AsyncSession, books: Books) -> None:
    event_id = await record_event(session, books, TRACE_ID)
    receipt_id = await receipt(session, books, None)
    async with refused(session, "append-only"):
      await session.execute(text("UPDATE business_events SET trace_id = NULL WHERE id = :id"), {"id": event_id})
    async with refused(session, "append-only"):
      await session.execute(text("UPDATE suggestion_log SET trace_id = :t WHERE id = :id"), {"id": receipt_id, "t": TRACE_ID})

  async def test_has_the_partial_company_id_trace_id_index_on_each_table(self, session: AsyncSession) -> None:
    rows = list(
      await session.execute(
        text("""
          SELECT tablename, indexname, indexdef
            FROM pg_indexes
           WHERE schemaname = 'public'
             AND indexname IN ('idx_pending_operations_company_trace', 'idx_business_events_company_trace', 'idx_suggestion_log_company_trace')
           ORDER BY indexname
        """)
      )
    )
    assert [r.tablename for r in rows] == ["business_events", "pending_operations", "suggestion_log"]
    for row in rows:
      assert "(company_id, trace_id)" in row.indexdef
      assert re.search(r"WHERE \(?trace_id IS NOT NULL\)?", row.indexdef)
      assert not re.search("UNIQUE", row.indexdef, re.I)

  async def test_a_pending_operation_without_a_trace_id_still_updates(self, session: AsyncSession, books: Books) -> None:
    operation_id = await stage(session, books, None)
    rows = await session.execute(
      text("UPDATE pending_operations SET title = 'Skapa leverantör (ändrad)' WHERE id = :id RETURNING title, trace_id"), {"id": operation_id}
    )
    assert [tuple(r) for r in rows] == [("Skapa leverantör (ändrad)", None)]
