"""Port of tests/pg/restated-functions.pg.test.ts (20261012100100_restate_patched_functions): the repository holds the
code that runs.

Accounted's case compared pg_get_functiondef of each function that migration restated, and no later migration
redefined, with its block in the migration file. Fortknox keeps no Accounted migrations: a function that stays SQL is
created from its file under api/models/sql/functions (the alembic_utils entity), and a python_service function is
not in the database at all, its Python port being the code that runs. So the case asks, for each of the twenty
restated functions, that a function in the database is installed exactly as its entity file states it (the body
pg_proc holds equals the file's), and that the two the TS case reached (assert_bank_anchor_journal, kept SQL, and
next_voucher_number, python_service in api.bookkeeping.journal_rpc) are where that rule puts them.
"""

import re

import pytest
from api.models import sql as sql_entities
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

RESTATED = (
  "assert_bank_anchor_journal",
  "attach_supplier_invoice_settlement_voucher",
  "bind_bank_transaction",
  "bulk_book_transactions",
  "capture_bank_booking_context",
  "commit_asset_disposal",
  "commit_journal_entry",
  "commit_opening_balance_replacement",
  "correct_entry_lines_inline",
  "create_expense_payout_batch",
  "ensure_company_dimensions",
  "guard_bank_booking_context",
  "guard_bank_configuration_writer",
  "guard_cash_transaction_binding",
  "heal_cash_account_twins",
  "next_voucher_number",
  "persist_bank_sync_result",
  "relink_stranded_transactions",
  "resolve_bank_ingest_route",
  "rotate_company_inbox",
)

_BODY = re.compile(r"\bAS (\$[A-Za-z_]*\$)(.*)\1", re.S)


def entity_bodies(name: str) -> list[str]:
  bodies = []
  for function in sql_entities.functions():
    if function.schema == "public" and function.signature.split("(", 1)[0] == name:
      found = _BODY.search(function.definition)
      assert found is not None, f"{name}: no dollar-quoted body in its entity file"
      # The entity files escape a colon (`\:`) so SQLAlchemy's text() never reads it as a bind parameter.
      bodies.append(found.group(2).replace("\\:", ":"))
  return bodies


class TestRestatedFunctions:
  async def test_installs_each_restated_function_exactly_as_the_repository_states_it(self, session: AsyncSession) -> None:
    assert len(RESTATED) == 20
    assert len(set(RESTATED)) == 20
    installed: dict[str, list[str]] = {}
    for name in RESTATED:
      rows = await session.execute(
        text("SELECT prosrc FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proname = :name ORDER BY oid"), {"name": name}
      )
      installed[name] = sorted(rows.scalars())
    for name, bodies in installed.items():
      assert (name, bodies) == (name, sorted(entity_bodies(name)))
    assert installed["assert_bank_anchor_journal"] != []
    assert installed["next_voucher_number"] == []
