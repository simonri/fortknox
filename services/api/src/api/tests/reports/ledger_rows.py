"""Accounted's in-memory ledger (tests/ledger-fake-db.ts) over a fixture's rows: the same rows, stored past the triggers."""

import json
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from api.tests.fixtures.report_books import LedgerRow
from api.tests.reports.conftest import Books
from sqlalchemy import text

_REFERENCES = ("fiscal_period_id", "journal_entry_id", "opening_balance_entry_id", "closing_entry_id", "previous_period_id", "reverses_id", "correction_of_id")


async def store_ledger(books: Books, tables: Mapping[str, list[LedgerRow]]) -> dict[str, str]:
  """The periods, chart, verifikat and lines of `tables` as the company's. Returns each fixture id (fp-2025) with its UUID; the
  UUIDs sort as the fixture ids do, so rows read by id keep the fixture's order."""
  rows = {table: tables[table] for table in ("fiscal_periods", "chart_of_accounts", "journal_entries", "journal_entry_lines")}
  names = sorted({row["id"] for of in rows.values() for row in of})
  ids = {name: str(UUID(int=number)) for number, name in enumerate(names, 1)}
  await books.session.execute(text("SET LOCAL session_replication_role = replica"))
  for table, of in rows.items():
    stored = [_stored(books, table, row, ids) for row in of]
    columns = ", ".join(stored[0])
    await books.session.execute(
      text(f"INSERT INTO {table} ({columns}) SELECT {columns} FROM jsonb_populate_recordset(CAST(NULL AS {table}), CAST(:rows AS jsonb))"),
      {"rows": json.dumps(stored, default=str)},
    )
  await books.session.execute(text("SET LOCAL session_replication_role = origin"))
  await books.session.execute(text("DELETE FROM ledger_account_days_companies WHERE company_id = :c"), {"c": books.company_id})
  return ids


def _stored(books: Books, table: str, row: LedgerRow, ids: Mapping[str, str]) -> dict[str, Any]:
  stored = {**row, "id": ids[row["id"]], **{key: ids[row[key]] for key in _REFERENCES if row.get(key)}}
  if table == "journal_entry_lines":
    del stored["company_id"]
    return {**stored, "currency": "SEK"}
  stored |= {"company_id": books.company_id, "user_id": books.user_id}
  if table == "chart_of_accounts":
    stored |= {"account_group": row["account_number"][:2], "account_type": "asset", "normal_balance": "debit"}
  return stored
