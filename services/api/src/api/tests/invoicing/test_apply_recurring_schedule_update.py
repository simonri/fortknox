"""Port of src/lib/invoices/__tests__/apply-recurring-schedule-update.test.ts (13 cases).

A combined edit writes two tables in separate statements: the header update lands before the item replace runs. These
cases pin that BOTH writes are compensated, that an unchecked delete can no longer double-insert, and that a failed
compensation is reported instead of swallowed (issue #1275).

The TS ran a table-aware Supabase harness that recorded every write and injected errors. Here the writes run against a
real schedule: `Statements` records the statements on the two schedule tables, an injected error is a statement the
database refuses (a temporary trigger, or a refused read), and a concurrent writer is a row moved on between our update
and the rollback.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices import apply_recurring_schedule_update as module
from api.invoices.apply_recurring_schedule_update import apply_recurring_schedule_update, error_code
from api.models.user import User
from api.tests.banking.conftest import replica
from api.tests.banking.session_sharing_world import failing_reads
from api.tests.invoicing.conftest import insert_customer, refuse
from api.tests.invoicing.test_recurring_routes import insert_schedule, item_rows, refuse_items, schedule_row
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SCHEDULES = "recurring_invoice_schedules"
ITEMS = "recurring_invoice_schedule_items"


def make_item(**overrides: Any) -> dict[str, Any]:
  return {"description": "Support", "quantity": 1, "unit": "st", "unit_price": 5000, **overrides}


def stored_item(**overrides: Any) -> dict[str, Any]:
  """A stored item row (the server columns come from the database)."""
  return {"description": "Gammal rad", "quantity": 2, "unit": "st", "unit_price": 500, "vat_rate": 25, "dimensions": {}, **overrides}


class Log:
  def __init__(self) -> None:
    self.errors: list[tuple[str, dict[str, Any]]] = []

  def error(self, message: str, **fields: Any) -> None:
    self.errors.append((message, fields))

  def find(self, needle: str) -> dict[str, Any] | None:
    return next((fields for message, fields in self.errors if needle in message), None)


class Statements:
  """Every statement on the two schedule tables, in order, with its parameters."""

  def __init__(self) -> None:
    self.sql: list[tuple[str, dict[str, Any]]] = []

  def on(self, verb: str, table: str) -> list[dict[str, Any]]:
    """The parameters of the `verb` statements whose target is `table` (INSERT INTO / UPDATE / DELETE FROM / SELECT ... FROM)."""
    target = {"INSERT": f"INSERT INTO {table} ", "UPDATE": f"UPDATE {table} ", "DELETE": f"DELETE FROM {table} ", "SELECT": f"FROM {table} "}[verb]
    return [params for sql, params in self.sql if sql.lstrip().startswith(verb) and target in sql + " "]

  def touched(self, table: str) -> bool:
    return any(f"{table} " in sql + " " for sql, _ in self.sql)


@pytest.fixture
def statements(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Statements:
  recorded = Statements()
  original = session.execute

  async def execute(statement: Any, params: Any = None, *args: Any, **kwargs: Any) -> Any:
    sql = str(statement)
    if SCHEDULES in sql or ITEMS in sql:
      recorded.sql.append((" ".join(sql.split()), dict(params or {})))
    return await original(statement, params, *args, **kwargs)

  monkeypatch.setattr(session, "execute", execute)
  return recorded


@pytest_asyncio.fixture
async def customer(session: AsyncSession, company: UUID, user: User) -> UUID:
  return await insert_customer(session, company, user.id, "Kund AB")


async def make_schedule(session: AsyncSession, company: UUID, user: User, customer: UUID, items: list[dict[str, Any]] | None = None) -> UUID:
  """The header row of the TS harness (day 25, dimensions {'1': 'A'}) with its stored items (one by default)."""
  return await insert_schedule(
    session,
    company,
    user,
    customer,
    items=[stored_item()] if items is None else items,
    day_of_month=25,
    default_dimensions='{"1": "A"}',
    next_run_date=date(2026, 8, 25),
  )


async def apply(session: AsyncSession, schedule_id: UUID, company: UUID, log: Log, fields: dict[str, Any], items: list[Any] | None = None) -> Any:
  return await apply_recurring_schedule_update(session, schedule_id=str(schedule_id), company_id=company, fields=fields, items=items, log=log)


@asynccontextmanager
async def refuse_schedule_update(session: AsyncSession, when: str = "true") -> AsyncIterator[None]:
  """A header UPDATE the database refuses when `when` holds for NEW."""
  name = f"refuse_{uuid4().hex[:8]}"
  await session.execute(
    text(f"""
      CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN IF {when} THEN RAISE EXCEPTION 'restore update boom'; END IF; RETURN NEW; END $$
    """)
  )
  await session.execute(text(f"CREATE TRIGGER {name} BEFORE UPDATE ON {SCHEDULES} FOR EACH ROW EXECUTE FUNCTION {name}()"))
  try:
    yield
  finally:
    await session.execute(text(f"DROP TRIGGER {name} ON {SCHEDULES}"))
    await session.execute(text(f"DROP FUNCTION {name}()"))


async def test_writes_only_the_header_for_a_header_only_edit(session: AsyncSession, company: UUID, user: User, customer: UUID, statements: Statements) -> None:
  schedule_id = await make_schedule(session, company, user, customer)
  statements.sql.clear()
  log = Log()

  result = await apply(session, schedule_id, company, log, {"name": "Nytt namn"})
  written = list(statements.sql)

  assert result.ok is True
  assert (await schedule_row(session, schedule_id))["name"] == "Nytt namn"
  # No snapshot read: exactly one statement, the header update, and the items table is never touched.
  assert len(written) == 1
  assert written[0][0].startswith(f"UPDATE {SCHEDULES} ")
  assert written[0][1]["v_name"] == "Nytt namn"


async def test_writes_only_the_items_for_an_item_only_edit(session: AsyncSession, company: UUID, user: User, customer: UUID, statements: Statements) -> None:
  schedule_id = await make_schedule(session, company, user, customer)
  statements.sql.clear()

  result = await apply(session, schedule_id, company, Log(), {}, [make_item(description="Rad A"), make_item(description="Rad B", vat_rate=25)])

  assert result.ok is True
  # The schedules table is READ (the ownership proof for the schedule_id-only item writes) but never written.
  assert statements.on("SELECT", SCHEDULES) != []
  assert statements.on("UPDATE", SCHEDULES) == []
  assert len(statements.on("INSERT", ITEMS)) == 1
  rows = [
    {k: r[k] for k in ("schedule_id", "sort_order", "line_type", "description", "quantity", "unit", "unit_price", "vat_rate", "dimensions", "article_id")}
    for r in await item_rows(session, schedule_id)
  ]
  assert rows == [
    {
      "schedule_id": schedule_id,
      "sort_order": 0,
      "line_type": "product",
      "description": "Rad A",
      "quantity": 1,
      "unit": "st",
      "unit_price": 5000,
      "vat_rate": None,
      "dimensions": {},
      "article_id": None,
    },
    {
      "schedule_id": schedule_id,
      "sort_order": 1,
      "line_type": "product",
      "description": "Rad B",
      "quantity": 1,
      "unit": "st",
      "unit_price": 5000,
      "vat_rate": 25,
      "dimensions": {},
      "article_id": None,
    },
  ]


async def test_rolls_the_header_fields_back_when_the_items_insert_fails_on_a_combined_edit(
  session: AsyncSession, company: UUID, user: User, customer: UUID, statements: Statements
) -> None:
  schedule_id = await make_schedule(session, company, user, customer, [stored_item(), stored_item(sort_order=1, description="Rad 2")])
  before = await item_rows(session, schedule_id)
  statements.sql.clear()

  async with refuse_items(session, "NEW.description = 'Support'"):
    result = await apply(session, schedule_id, company, Log(), {"day_of_month": 5, "default_dimensions": {}}, [make_item()])

  assert (result.ok, result.stage, result.items_restored, result.header_restored) == (False, "items_insert", True, True)
  assert isinstance(result.error, DBAPIError)
  assert error_code(result.error) == "23514"
  # The second header update restores exactly the written keys, nothing else.
  updates = statements.on("UPDATE", SCHEDULES)
  assert len(updates) == 2
  assert {k.removeprefix("v_") for k in updates[1] if k.startswith("v_")} == {"day_of_month", "default_dimensions"}
  header = await schedule_row(session, schedule_id)
  assert (header["day_of_month"], header["default_dimensions"]) == (25, {"1": "A"})
  # Guarded on the stamp our own update produced, so a concurrent writer wins.
  assert set(updates[1]) >= {"w_id", "w_company_id", "w_updated_at"}
  # Items restored from the snapshot, server columns regenerated.
  assert len(statements.on("INSERT", ITEMS)) == 2
  after = await item_rows(session, schedule_id)
  assert [r["description"] for r in after] == ["Gammal rad", "Rad 2"]
  assert {r["id"] for r in after}.isdisjoint({r["id"] for r in before})
  assert all(r["schedule_id"] == schedule_id for r in after)


async def test_reports_items_restored_false_and_logs_the_lost_rows_when_the_items_restore_fails(
  session: AsyncSession, company: UUID, user: User, customer: UUID
) -> None:
  schedule_id = await make_schedule(session, company, user, customer)
  log = Log()

  async with refuse_items(session, "true"):
    result = await apply(session, schedule_id, company, log, {"name": "Nytt namn"}, [make_item()])

  assert (result.ok, result.stage, result.items_restored, result.header_restored) == (False, "items_insert", False, True)
  logged = log.find("may be left with no items")
  assert logged is not None
  assert logged["scheduleId"] == str(schedule_id)
  assert len(logged["previousItems"]) == 1


async def test_reports_header_restored_false_when_the_rollback_update_errors(session: AsyncSession, company: UUID, user: User, customer: UUID) -> None:
  schedule_id = await make_schedule(session, company, user, customer)
  log = Log()

  async with refuse_items(session, "NEW.description = 'Support'"), refuse_schedule_update(session, "NEW.day_of_month = 25"):
    result = await apply(session, schedule_id, company, log, {"day_of_month": 5}, [make_item()])

  assert (result.ok, result.header_restored, result.items_restored) == (False, False, True)
  logged = log.find("half-saved")
  assert logged is not None
  assert datetime.fromisoformat(logged["headerStamp"]) == (await schedule_row(session, schedule_id))["updated_at"]


async def test_reports_header_restored_false_when_a_concurrent_writer_moved_the_row_on(
  session: AsyncSession, company: UUID, user: User, customer: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
  # updated_at changes between our write and the rollback, so the other writer's value must stand.
  schedule_id = await make_schedule(session, company, user, customer)
  log = Log()
  real_update = module.update_returning

  async def update(session_: AsyncSession, table: str, values: dict[str, Any], where: dict[str, Any], returning: str = "*") -> Any:
    if "updated_at" in where:
      async with replica(session):
        await session.execute(
          text("UPDATE recurring_invoice_schedules SET updated_at = '2000-01-01T00:00:00Z', day_of_month = 12 WHERE id = :id"), {"id": schedule_id}
        )
    return await real_update(session_, table, values, where, returning)

  monkeypatch.setattr(module, "update_returning", update)

  async with refuse_items(session, "NEW.description = 'Support'"):
    result = await apply(session, schedule_id, company, log, {"day_of_month": 5}, [make_item()])

  assert (result.ok, result.header_restored) == (False, False)
  assert log.find("half-saved") is not None
  assert (await schedule_row(session, schedule_id))["day_of_month"] == 12


async def test_writes_nothing_at_all_when_the_header_row_is_missing(
  session: AsyncSession, company: UUID, user: User, customer: UUID, statements: Statements
) -> None:
  # No snapshot means no rollback source and no proof the schedule belongs to this company: nothing may be written.
  schedule_id = await make_schedule(session, company, user, customer)
  log = Log()
  statements.sql.clear()

  result = await apply(session, uuid4(), company, log, {"day_of_month": 5}, [make_item()])

  assert (result.ok, result.stage) == (False, "header")
  assert log.find("nothing was written") is not None
  assert statements.on("UPDATE", SCHEDULES) == []
  assert statements.on("INSERT", ITEMS) == []
  assert statements.on("DELETE", ITEMS) == []
  assert len(await item_rows(session, schedule_id)) == 1


async def test_writes_nothing_at_all_when_the_header_snapshot_read_errors(
  session: AsyncSession, company: UUID, user: User, customer: UUID, statements: Statements, monkeypatch: pytest.MonkeyPatch
) -> None:
  schedule_id = await make_schedule(session, company, user, customer)
  statements.sql.clear()

  with failing_reads(session, monkeypatch, SCHEDULES):
    result = await apply(session, schedule_id, company, Log(), {"day_of_month": 5}, [make_item()])

  assert (result.ok, result.stage) == (False, "header")
  assert isinstance(result.error, DBAPIError)
  assert statements.on("UPDATE", SCHEDULES) == []
  assert not statements.touched(ITEMS)


async def test_leaves_the_items_untouched_and_rolls_the_header_back_when_the_item_snapshot_errors(
  session: AsyncSession, company: UUID, user: User, customer: UUID, statements: Statements, monkeypatch: pytest.MonkeyPatch
) -> None:
  # The single branch that could end with a schedule holding zero items: an unreadable snapshot aborts BEFORE the delete.
  schedule_id = await make_schedule(session, company, user, customer)
  before = await item_rows(session, schedule_id)
  log = Log()
  statements.sql.clear()

  with failing_reads(session, monkeypatch, ITEMS):
    result = await apply(session, schedule_id, company, log, {"day_of_month": 5}, [make_item()])

  assert (result.ok, result.stage, result.items_restored, result.header_restored) == (False, "items_delete", True, True)
  assert "boom" in result.error["message"]
  # Nothing was deleted and nothing was inserted: the schedule keeps its lines.
  assert statements.on("DELETE", ITEMS) == []
  assert statements.on("INSERT", ITEMS) == []
  assert [r["id"] for r in await item_rows(session, schedule_id)] == [r["id"] for r in before]
  # The header edit is undone, so the failure is clean rather than partial.
  updates = statements.on("UPDATE", SCHEDULES)
  assert len(updates) == 2
  assert updates[1]["v_day_of_month"] == "25"
  assert log.find("snapshot unreadable") is not None


async def test_stops_at_the_delete_stage_without_inserting_anything(
  session: AsyncSession, company: UUID, user: User, customer: UUID, statements: Statements
) -> None:
  schedule_id = await make_schedule(session, company, user, customer)
  statements.sql.clear()

  async with refuse(session, ITEMS, "DELETE", "delete boom"):
    result = await apply(session, schedule_id, company, Log(), {"day_of_month": 5}, [make_item()])

  assert (result.ok, result.stage, result.items_restored, result.header_restored) == (False, "items_delete", True, True)
  assert isinstance(result.error, DBAPIError)
  # Nothing was removed, so nothing may be inserted: a blind insert after a failed delete would duplicate every line.
  assert statements.on("INSERT", ITEMS) == []
  # The header edit is still rolled back.
  updates = statements.on("UPDATE", SCHEDULES)
  assert len(updates) == 2
  assert (await schedule_row(session, schedule_id))["day_of_month"] == 25


async def test_stops_at_the_header_stage_without_touching_the_items_table(
  session: AsyncSession, company: UUID, user: User, customer: UUID, statements: Statements
) -> None:
  schedule_id = await make_schedule(session, company, user, customer)
  statements.sql.clear()

  async with refuse_schedule_update(session):
    result = await apply(session, schedule_id, company, Log(), {"day_of_month": 5}, [make_item()])

  assert (result.ok, result.stage) == (False, "header")
  assert isinstance(result.error, DBAPIError)
  assert not statements.touched(ITEMS)


async def test_is_a_no_op_when_there_is_nothing_to_write(session: AsyncSession, company: UUID, user: User, customer: UUID, statements: Statements) -> None:
  schedule_id = await make_schedule(session, company, user, customer)
  statements.sql.clear()

  result = await apply(session, schedule_id, company, Log(), {})

  assert result.ok is True
  assert statements.sql == []


async def test_restores_an_empty_item_set_without_a_write_when_there_were_no_items_before(
  session: AsyncSession, company: UUID, user: User, customer: UUID, statements: Statements
) -> None:
  schedule_id = await make_schedule(session, company, user, customer, items=[])
  statements.sql.clear()

  async with refuse_items(session, "true"):
    result = await apply(session, schedule_id, company, Log(), {}, [make_item()])

  assert (result.ok, result.items_restored, result.header_restored) == (False, True, True)
  assert len(statements.on("INSERT", ITEMS)) == 1
