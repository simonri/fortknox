"""Port of tests/pg/payment-match-log-unmatched-index.pg.test.ts (1): the koppla-bort history a rättelse asks
(_any_unlinked_from_bank_row, api.reconciliation.voucher_bank_link) is read through the two partial indexes
payment_match_log_unmatched_entry_idx (the row's pointer) and payment_match_log_unmatched_entry_ids_idx (among a split
row's), never through a scan of every 'unmatched' row, a slice every koppla bort grows across all companies.

Accounted asked two queries, which the test restated; Fortknox asks both in one statement, so the plan explained here is
the plan of the statement the port sends, caught on its way to the database. With sequential scans priced out, a plan that
can use a partial index does; the controls, the same questions without the reason, cannot, so the assertions tell an index
read from a table read. Whether the planner picks them at production sizes shows only there (pg_stat_user_indexes)."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from typing import Any
from uuid import uuid4

import pytest
from api.reconciliation.voucher_bank_link import _any_unlinked_from_bank_row
from api.tests.fixtures.pg import insert_transaction, seed_company
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

POINTER_INDEX = "payment_match_log_unmatched_entry_idx"
SPLIT_INDEX = "payment_match_log_unmatched_entry_ids_idx"
REASON = "AND previous_state->>'reason' IS NULL"


@contextmanager
def statements(session: AsyncSession) -> Iterator[list[tuple[str, Any]]]:
  """What reaches the driver: each statement with its parameters."""
  sent: list[tuple[str, Any]] = []

  def record(_conn: Any, _cursor: Any, statement: str, parameters: Any, _context: Any, _many: bool) -> None:
    sent.append((statement, parameters))

  engine = session.get_bind().engine
  event.listen(engine, "before_cursor_execute", record)
  try:
    yield sent
  finally:
    event.remove(engine, "before_cursor_execute", record)


async def indexes_used(session: AsyncSession, statement: str, parameters: Any) -> set[str]:
  """The index names a plan reads, with sequential scans priced out."""
  names: set[str] = set()

  def walk(node: Any) -> None:
    if isinstance(node, list):
      for child in node:
        walk(child)
    elif isinstance(node, dict):
      if "Index Name" in node:
        names.add(node["Index Name"])
      for child in node.values():
        walk(child)

  async with session.begin_nested() as nested:
    await session.execute(text("SET LOCAL enable_seqscan = off"))
    connection = await session.connection()
    plan = (await connection.exec_driver_sql(f"EXPLAIN (FORMAT JSON) {statement}", parameters)).scalar_one()
    walk(json.loads(plan) if isinstance(plan, str) else plan)
    await nested.rollback()
  return names


class TestTheKopplaBortHistoryARattelseAsks:
  async def test_is_read_through_a_partial_index_each_way_and_answers_what_the_table_answers(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=-500, transaction_date=date(2026, 3, 10))
    unlinked_by_pointer, unlinked_in_split, ignored_release, never = (str(uuid4()) for _ in range(4))

    # The log as it fills: mostly matches and suggestions, a few koppla bort.
    await session.execute(
      text("""
        INSERT INTO payment_match_log (user_id, transaction_id, action, new_state)
        SELECT :u, :t, 'matched', jsonb_build_object('journal_entry_id', gen_random_uuid()) FROM generate_series(1, 500)
      """),
      {"u": s.user_id, "t": tx},
    )
    for previous in (
      {"journal_entry_id": unlinked_by_pointer, "journal_entry_ids": [unlinked_by_pointer], "reconciliation_method": "auto_exact"},
      {"journal_entry_id": str(uuid4()), "journal_entry_ids": [str(uuid4()), unlinked_in_split], "reconciliation_method": "manual"},
      {"journal_entry_id": ignored_release, "reconciliation_method": None, "reason": "verifikat_books_no_bank_line"},
    ):
      await session.execute(
        text("INSERT INTO payment_match_log (user_id, transaction_id, action, previous_state) VALUES (:u, :t, 'unmatched', CAST(:previous AS jsonb))"),
        {"u": s.user_id, "t": tx, "previous": json.dumps(previous)},
      )
    await session.execute(text("ANALYZE payment_match_log"))

    # It answers what the table answers, each way.
    with statements(session) as sent:
      assert await _any_unlinked_from_bank_row(session, [unlinked_by_pointer]) is True
    assert await _any_unlinked_from_bank_row(session, [unlinked_in_split]) is True
    assert await _any_unlinked_from_bank_row(session, [ignored_release]) is False
    assert await _any_unlinked_from_bank_row(session, [never]) is False

    # The read uses both indexes and nothing else; without the reason, which their predicates name, it can use neither.
    [(statement, parameters)] = [sent_one for sent_one in sent if "payment_match_log" in sent_one[0]]
    assert await indexes_used(session, statement, parameters) == {POINTER_INDEX, SPLIT_INDEX}
    assert REASON in statement
    assert await indexes_used(session, statement.replace(REASON, ""), parameters) == set()
