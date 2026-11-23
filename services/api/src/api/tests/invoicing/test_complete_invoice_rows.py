"""Ports of src/lib/invoices/__tests__/complete-invoice-rows.test.ts (6 cases) and, early (invoicing.tests.01's row),
tests/pg/complete-invoice-rows-rpc.pg.test.ts (10 cases), against the ported RPCs on the migrated database.

The TS unit test spied on the RPC; here the RPC is the real port, so its answers are the rows and the
processing_history event the test reads back. A queued `{ error }` is a statement the database refuses. The pg
test's callers map onto the session's acting user (api.common.db context): `asUser`/`withUserContext` is a session
with that user, `runAsServiceRole` a session without one (the trusted worker path). Two cases differ by design, both
recorded in docs/port/DECISIONS.md: "no JWT at all" has no Fortknox equivalent (a session without an acting user IS
the trusted path), and the grants case pins that the RPC is not a callable SQL function any more.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.audit.processing_history import PROCESSING_EVENT_TYPES
from api.common.db import DBContext, set_session_context
from api.invoices import complete_invoice_rows as module
from api.invoices.complete_invoice_rows import (
  INVOICE_ROWS_COMPLETED_EVENT,
  CompleteInvoiceRowsTrail,
  complete_invoice_rows,
  complete_invoice_rows_rpc,
  complete_invoice_rows_with_history_rpc,
  finish_invoice_completion,
)
from api.parties.rpc import RpcError
from api.tests.fixtures.pg import insert_company_member, insert_user, seed_company
from api.tests.fixtures.scratch import scratch_database
from api.tests.invoicing.conftest import refuse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

pytestmark = pytest.mark.asyncio

ROWS: list[dict[str, Any]] = [
  {
    "sort_order": 1,
    "description": "Konsulttid",
    "quantity": 8,
    "unit": "h",
    "unit_price": 100,
    "line_total": 800,
    "vat_rate": 25,
    "vat_amount": 200,
    "line_type": "product",
  },
  {
    "sort_order": 2,
    "description": "Resa",
    "quantity": 1,
    "unit": "st",
    "unit_price": 200,
    "line_total": 200,
    "vat_rate": 25,
    "vat_amount": 50,
    "line_type": "product",
  },
]
HEADER: dict[str, Any] = {"subtotal": 1000, "subtotal_sek": 1000, "vat_amount": 250, "vat_amount_sek": 250, "vat_rate": 25, "vat_treatment": "standard_25"}
# The pre-#1745 shape: 25 % label beside 0 kr VAT and subtotal = total.
BEFORE: dict[str, Any] = {"subtotal": 1250, "vat_amount": 0, "vat_rate": 25, "vat_treatment": "standard_25"}


async def insert_invoice(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  """A migrated invoice the way the pre-#1745 import left it: total right, 25 % label beside 0 kr VAT, no rows."""
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Kund AB', 'swedish_business')"),
    {"id": customer_id, "u": user_id, "c": company_id},
  )
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, document_type, invoice_date, due_date, currency,
        subtotal, subtotal_sek, vat_amount, vat_amount_sek, total, total_sek, vat_treatment, vat_rate, status)
      VALUES (:id, :u, :c, :cust, :num, 'invoice', '2026-03-14', '2026-04-13', 'SEK', 1250, 1250, 0, 0, 1250, 1250, 'standard_25', 25, 'sent')
    """),
    {"id": invoice_id, "u": user_id, "c": company_id, "cust": customer_id, "num": f"1001-{str(invoice_id)[:8]}"},
  )
  return invoice_id


async def insert_consent(session: AsyncSession, company_id: UUID, provider: str = "fortnox") -> str:
  consent_id = uuid4()
  await session.execute(
    text("INSERT INTO provider_consents (id, company_id, name, status, provider) VALUES (:id, :c, 'Fortnox', 1, :p)"),
    {"id": consent_id, "c": company_id, "p": provider},
  )
  return str(consent_id)


async def stored_rows(session: AsyncSession, invoice_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT description, sort_order, quantity, unit, line_total, vat_rate, line_type FROM invoice_items
      WHERE invoice_id = :i ORDER BY sort_order, description
    """),
    {"i": invoice_id},
  )
  return [dict(r) for r in rows.mappings()]


async def stored_header(session: AsyncSession, invoice_id: UUID) -> dict[str, Any]:
  row = (
    (
      await session.execute(
        text("SELECT subtotal, subtotal_sek, vat_amount, vat_amount_sek, vat_rate, vat_treatment, total FROM invoices WHERE id = :i"), {"i": invoice_id}
      )
    )
    .mappings()
    .one()
  )
  return {k: (float(v) if isinstance(v, Decimal) else v) for k, v in row.items()}


async def as_user(session: AsyncSession, user_id: UUID | None) -> None:
  await set_session_context(session, DBContext(user_id=user_id, actor_type="user" if user_id else None))


async def events(session: AsyncSession, invoice_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT event_id, company_id, correlation_id, aggregate_type, aggregate_id, event_type, payload, actor, payload_schema_version
      FROM processing_history WHERE aggregate_id = :i
    """),
    {"i": invoice_id},
  )
  return [dict(r) for r in rows.mappings()]


# ── complete-invoice-rows.test.ts ───────────────────────────────────────────────────────────────────────────────────


class World:
  def __init__(self, company_id: UUID, user_id: UUID, invoice_id: UUID, consent_id: str, run: str) -> None:
    self.company_id = company_id
    self.user_id = user_id
    self.invoice_id = invoice_id
    self.consent_id = consent_id
    self.run = run

  def trail(self, **over: Any) -> CompleteInvoiceRowsTrail:
    values: dict[str, Any] = {
      "source": "complete-invoice-lines",
      "provider": "fortnox",
      "consent_id": self.consent_id,
      "correlation_id": self.run,
      "actor": {"type": "cron", "id": "complete-invoice-lines"},
      **over,
    }
    return CompleteInvoiceRowsTrail(**values)


@pytest_asyncio.fixture
async def world(session: AsyncSession) -> World:
  seeded = await seed_company(session)
  invoice_id = await insert_invoice(session, seeded.company_id, seeded.user_id)
  consent_id = await insert_consent(session, seeded.company_id)
  return World(seeded.company_id, seeded.user_id, invoice_id, consent_id, str(uuid4()))


class TestCompleteInvoiceRows:
  async def test_names_an_event_type_the_catalog_registers(self) -> None:
    assert INVOICE_ROWS_COMPLETED_EVENT in PROCESSING_EVENT_TYPES

  async def test_writes_through_the_rpc_and_appends_one_invoice_rows_completed_with_the_split_before_and_after(
    self, session: AsyncSession, world: World
  ) -> None:
    result = await complete_invoice_rows(
      session, company_id=world.company_id, invoice_id=world.invoice_id, rows=ROWS, header=HEADER, header_before=BEFORE, trail=world.trail()
    )

    [event] = await events(session, world.invoice_id)
    assert event["company_id"] == world.company_id
    assert str(event["correlation_id"]) == world.run
    assert event["aggregate_type"] == "Invoice"
    assert event["aggregate_id"] == world.invoice_id
    assert event["event_type"] == "InvoiceRowsCompleted"
    assert event["actor"] == {"type": "cron", "id": "complete-invoice-lines"}
    assert event["payload_schema_version"] == 1
    assert event["payload"] == {
      "source": "complete-invoice-lines",
      "provider": "fortnox",
      "consent_id": world.consent_id,
      "rows": 2,
      "header_updated": True,
      "header_before": {"subtotal": 1250, "vat_amount": 0, "vat_rate": 25, "vat_treatment": "standard_25"},
      "header_after": {"subtotal": 1000, "vat_amount": 250, "vat_rate": 25, "vat_treatment": "standard_25"},
    }
    assert "subtotal_sek" not in event["payload"]["header_after"]
    assert result == {"status": "written", "rows": 2, "headerUpdated": True, "eventId": str(event["event_id"])}
    assert [r["description"] for r in await stored_rows(session, world.invoice_id)] == ["Konsulttid", "Resa"]

  async def test_records_no_split_when_the_header_was_left_alone(self, session: AsyncSession, world: World) -> None:
    user = "55555555-5555-4555-8555-555555555555"
    result = await complete_invoice_rows(
      session,
      company_id=world.company_id,
      invoice_id=world.invoice_id,
      rows=ROWS,
      trail=world.trail(source="migration-wizard", actor={"type": "user", "id": user}),
    )

    [event] = await events(session, world.invoice_id)
    assert event["payload"] == {
      "source": "migration-wizard",
      "provider": "fortnox",
      "consent_id": world.consent_id,
      "rows": 2,
      "header_updated": False,
      "header_before": None,
      "header_after": None,
    }
    assert event["actor"] == {"type": "user", "id": user}
    assert {k: result[k] for k in ("status", "rows", "headerUpdated")} == {"status": "written", "rows": 2, "headerUpdated": False}
    assert (await stored_header(session, world.invoice_id))["subtotal"] == 1250

  async def test_keeps_a_missing_service_actor_id_as_json_null(self, session: AsyncSession, world: World) -> None:
    await complete_invoice_rows(session, company_id=world.company_id, invoice_id=world.invoice_id, rows=ROWS, trail=world.trail(actor={"type": "user"}))

    [event] = await events(session, world.invoice_id)
    assert event["actor"] == {"type": "user", "id": None}

  async def test_fails_a_service_actor_id_that_is_not_a_uuid_like_the_plpgsql_cast(self, session: AsyncSession, world: World) -> None:
    result = await complete_invoice_rows(
      session, company_id=world.company_id, invoice_id=world.invoice_id, rows=ROWS, trail=world.trail(actor={"type": "user", "id": "user-7"})
    )

    assert result == {"status": "failed", "reason": 'invalid input syntax for type uuid: "user-7"'}
    assert await events(session, world.invoice_id) == []
    assert await stored_rows(session, world.invoice_id) == []

  async def test_casts_a_missing_correlation_id_to_null_which_the_not_null_column_refuses(self, session: AsyncSession, world: World) -> None:
    event = {
      "event_id": str(uuid4()),
      "company_id": str(world.company_id),
      "aggregate_id": str(world.invoice_id),
      "event_type": INVOICE_ROWS_COMPLETED_EVENT,
      "payload": {"source": "complete-invoice-lines", "provider": "fortnox", "consent_id": world.consent_id},
      "actor": {"type": "cron", "id": "complete-invoice-lines"},
    }
    with pytest.raises(RpcError) as raised:
      await complete_invoice_rows_with_history_rpc(session, world.company_id, world.invoice_id, ROWS, None, event)

    assert raised.value.code == "23502"
    assert await events(session, world.invoice_id) == []
    assert await stored_rows(session, world.invoice_id) == []

  async def test_records_nothing_when_another_writer_filled_the_invoice_first(self, session: AsyncSession, world: World) -> None:
    await session.execute(
      text("INSERT INTO invoice_items (invoice_id, description, line_total, vat_rate, vat_amount) VALUES (:i, 'Redan där', 100, 25, 25)"),
      {"i": world.invoice_id},
    )
    result = await complete_invoice_rows(
      session, company_id=world.company_id, invoice_id=world.invoice_id, rows=ROWS, header=HEADER, header_before=BEFORE, trail=world.trail()
    )
    assert result == {"status": "already_filled"}
    assert await events(session, world.invoice_id) == []

  async def test_records_nothing_when_the_rpc_errors_or_refuses(self, session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async with refuse(session, "invoice_items", "INSERT", "check violation"):
      errored = await complete_invoice_rows(session, company_id=world.company_id, invoice_id=world.invoice_id, rows=ROWS, trail=world.trail())
    assert errored == {"status": "failed", "reason": "check violation"}

    without_rate = {k: v for k, v in ROWS[0].items() if k != "vat_rate"}
    refused = await complete_invoice_rows(session, company_id=world.company_id, invoice_id=world.invoice_id, rows=[without_rate], trail=world.trail())
    assert refused == {"status": "failed", "reason": "MISSING_REQUIRED"}

    async def empty(*_args: Any, **_kwargs: Any) -> None:
      return None

    monkeypatch.setattr(module, "complete_invoice_rows_with_history_rpc", empty)
    nothing = await complete_invoice_rows(session, company_id=world.company_id, invoice_id=world.invoice_id, rows=ROWS, trail=world.trail())
    assert nothing == {"status": "failed", "reason": "empty RPC response"}

    assert await events(session, world.invoice_id) == []
    assert await stored_rows(session, world.invoice_id) == []

  async def test_reports_an_atomic_history_failure_as_failed_without_attempting_a_separate_append(self, session: AsyncSession, world: World) -> None:
    async with refuse(session, "processing_history", "INSERT", "processing_history constraint failed"):
      result = await complete_invoice_rows(
        session, company_id=world.company_id, invoice_id=world.invoice_id, rows=ROWS, header=HEADER, header_before=BEFORE, trail=world.trail()
      )
    assert result == {"status": "failed", "reason": "processing_history constraint failed"}
    # The rows and the header rolled back with the history.
    assert await stored_rows(session, world.invoice_id) == []
    assert (await stored_header(session, world.invoice_id))["subtotal"] == 1250
    assert await events(session, world.invoice_id) == []


# ── tests/pg/complete-invoice-rows-rpc.pg.test.ts ───────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def seeded(session: AsyncSession) -> tuple[UUID, UUID, UUID]:
  s = await seed_company(session)
  return s.user_id, s.company_id, await insert_invoice(session, s.company_id, s.user_id)


class TestCompleteInvoiceRowsRpc:
  async def test_writes_the_rows_and_the_header_split_together_and_only_once(self, session: AsyncSession, seeded: tuple[UUID, UUID, UUID]) -> None:
    user_id, company_id, invoice_id = seeded
    await as_user(session, user_id)
    assert await complete_invoice_rows_rpc(session, company_id, invoice_id, ROWS, HEADER) == {"ok": True, "wrote": True, "rows": 2, "header_updated": True}

    rows = await stored_rows(session, invoice_id)
    assert [r["description"] for r in rows] == ["Konsulttid", "Resa"]
    assert (rows[0]["sort_order"], rows[0]["unit"], rows[0]["line_type"]) == (1, "h", "product")
    assert (rows[0]["quantity"], rows[0]["line_total"], rows[0]["vat_rate"]) == (8, 800, 25)
    assert await stored_header(session, invoice_id) == {**HEADER, "total": 1250}

    unchanged = {"ok": True, "wrote": False, "rows": 0, "header_updated": False}
    assert await complete_invoice_rows_rpc(session, company_id, invoice_id, ROWS, HEADER) == unchanged
    other = [{**ROWS[0], "description": "Annat", "line_total": 5, "vat_amount": 1.25}]
    assert await complete_invoice_rows_rpc(session, company_id, invoice_id, other, {**HEADER, "subtotal": 5}) == unchanged

    assert [r["description"] for r in await stored_rows(session, invoice_id)] == ["Konsulttid", "Resa"]
    assert await stored_header(session, invoice_id) == {**HEADER, "total": 1250}

  async def test_writes_the_rows_without_a_header_when_none_is_given(self, session: AsyncSession, seeded: tuple[UUID, UUID, UUID]) -> None:
    user_id, company_id, invoice_id = seeded
    before = await stored_header(session, invoice_id)
    await as_user(session, user_id)
    result = await complete_invoice_rows_rpc(session, company_id, invoice_id, [{"description": "Bara text", "line_total": 0, "vat_rate": 0, "vat_amount": 0}])
    assert result == {"ok": True, "wrote": True, "rows": 1, "header_updated": False}

    [row] = await stored_rows(session, invoice_id)
    assert (row["description"], row["sort_order"], row["unit"], row["line_type"]) == ("Bara text", 0, "st", "product")
    assert (row["quantity"], row["line_total"], row["vat_rate"]) == (1, 0, 0)
    assert await stored_header(session, invoice_id) == before

  async def test_refuses_a_row_that_omits_a_tax_fact_instead_of_defaulting_it(self, session: AsyncSession, seeded: tuple[UUID, UUID, UUID]) -> None:
    user_id, company_id, invoice_id = seeded
    await as_user(session, user_id)
    for key in ("vat_rate", "line_total", "vat_amount", "description"):
      refusal = {"ok": False, "code": "MISSING_REQUIRED", "details": {"column": key}}
      without = {k: v for k, v in ROWS[0].items() if k != key}
      assert await complete_invoice_rows_rpc(session, company_id, invoice_id, [without]) == refusal
      assert await complete_invoice_rows_rpc(session, company_id, invoice_id, [{**ROWS[0], key: None}]) == refusal
    # One bad row refuses the whole set (the TS's `vat_rate: undefined` drops the key in JSON).
    second = {k: v for k, v in ROWS[1].items() if k != "vat_rate"}
    assert await complete_invoice_rows_rpc(session, company_id, invoice_id, [ROWS[0], second]) == {
      "ok": False,
      "code": "MISSING_REQUIRED",
      "details": {"column": "vat_rate"},
    }
    assert await stored_rows(session, invoice_id) == []

  async def test_accepts_a_stated_0_and_a_foreign_rate(self, session: AsyncSession, seeded: tuple[UUID, UUID, UUID]) -> None:
    user_id, company_id, invoice_id = seeded
    await as_user(session, user_id)
    result = await complete_invoice_rows_rpc(
      session,
      company_id,
      invoice_id,
      [
        {**ROWS[0], "description": "Konsulttid DE (reverse charge)", "vat_rate": 0, "vat_amount": 0},
        {**ROWS[1], "description": "Vara DE (OSS)", "vat_rate": 19, "vat_amount": 38},
      ],
    )
    assert result == {"ok": True, "wrote": True, "rows": 2, "header_updated": False}
    assert [r["vat_rate"] for r in await stored_rows(session, invoice_id)] == [0, 19]

  async def test_rolls_the_rows_back_when_the_header_update_fails(self, session: AsyncSession, seeded: tuple[UUID, UUID, UUID]) -> None:
    user_id, company_id, invoice_id = seeded
    before = await stored_header(session, invoice_id)
    await as_user(session, user_id)
    with pytest.raises(RpcError, match="numeric"):
      await complete_invoice_rows_rpc(session, company_id, invoice_id, ROWS, {**HEADER, "vat_rate": "tjugofem"})
    assert await stored_rows(session, invoice_id) == []
    assert await stored_header(session, invoice_id) == before

  async def test_refuses_a_payload_it_cannot_store_honestly_before_locking_anything(self, session: AsyncSession, seeded: tuple[UUID, UUID, UUID]) -> None:
    user_id, company_id, invoice_id = seeded
    await as_user(session, user_id)
    assert await complete_invoice_rows_rpc(session, company_id, invoice_id, []) == {"ok": False, "code": "NO_ROWS"}
    assert await complete_invoice_rows_rpc(session, company_id, invoice_id, {"description": "x"}) == {"ok": False, "code": "NO_ROWS"}
    assert await complete_invoice_rows_rpc(session, company_id, invoice_id, ["x"]) == {"ok": False, "code": "INVALID_ROWS"}
    assert await complete_invoice_rows_rpc(session, company_id, invoice_id, [{**ROWS[0], "invoice_id": str(invoice_id)}]) == {
      "ok": False,
      "code": "UNKNOWN_COLUMN",
      "details": {"column": "invoice_id"},
    }
    assert await complete_invoice_rows_rpc(session, company_id, invoice_id, ROWS, {"subtotal": 1000}) == {"ok": False, "code": "INVALID_HEADER"}
    assert await stored_rows(session, invoice_id) == []

  async def test_refuses_an_invoice_outside_the_company_and_callers_without_a_write_role(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    invoice_a = await insert_invoice(session, a.company_id, a.user_id)

    await as_user(session, b.user_id)
    assert await complete_invoice_rows_rpc(session, b.company_id, invoice_a, ROWS) == {"ok": False, "code": "INVOICE_NOT_FOUND"}
    assert await complete_invoice_rows_rpc(session, a.company_id, invoice_a, ROWS) == {"ok": False, "code": "FORBIDDEN"}

    viewer = await insert_user(session)
    await insert_company_member(session, a.company_id, viewer, "viewer")
    await as_user(session, viewer)
    assert await complete_invoice_rows_rpc(session, a.company_id, invoice_a, ROWS) == {"ok": False, "code": "FORBIDDEN"}

    # "No JWT at all is refused": Fortknox has no anonymous database caller; a session without an acting user is the
    # trusted worker path (next case), so the refusal is pinned for a signed-in non-member instead.
    stranger = await insert_user(session)
    await as_user(session, stranger)
    assert await complete_invoice_rows_rpc(session, a.company_id, invoice_a, ROWS) == {"ok": False, "code": "FORBIDDEN"}
    assert await stored_rows(session, invoice_a) == []

  async def test_lets_the_cron_write_on_the_service_client_with_no_session_user(self, session: AsyncSession, seeded: tuple[UUID, UUID, UUID]) -> None:
    _user_id, company_id, invoice_id = seeded
    await as_user(session, None)
    assert await complete_invoice_rows_rpc(session, company_id, invoice_id, ROWS, HEADER) == {"ok": True, "wrote": True, "rows": 2, "header_updated": True}
    assert len(await stored_rows(session, invoice_id)) == 2
    assert await stored_header(session, invoice_id) == {**HEADER, "total": 1250}

  async def test_is_a_python_service_not_a_callable_sql_function(self, session: AsyncSession) -> None:
    # The grants case: anon and PUBLIC had no EXECUTE. The port leaves no SQL function to grant at all.
    exists = await session.execute(text("SELECT to_regprocedure('public.complete_invoice_rows(uuid,uuid,jsonb,jsonb)')"))
    assert exists.scalar_one() is None


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "complete_invoice_rows") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  engine = create_async_engine(scratch_url, pool_size=3)
  try:
    yield engine
  finally:
    await engine.dispose()


async def test_serializes_two_writers_on_one_invoice(scratch_engine: AsyncEngine) -> None:
  async with AsyncSession(scratch_engine, expire_on_commit=False) as seed:
    s = await seed_company(seed)
    invoice_id = await insert_invoice(seed, s.company_id, s.user_id)
    await seed.commit()

  async with AsyncSession(scratch_engine, expire_on_commit=False) as first, AsyncSession(scratch_engine, expire_on_commit=False) as second:
    await as_user(first, s.user_id)
    await as_user(second, s.user_id)
    assert (await complete_invoice_rows_rpc(first, s.company_id, invoice_id, ROWS, HEADER))["wrote"] is True

    pending = asyncio.create_task(complete_invoice_rows_rpc(second, s.company_id, invoice_id, [{**ROWS[0], "description": "Dubblett"}]))
    await asyncio.sleep(0.3)
    # Blocked on the first writer's row lock, not running ahead of it.
    assert not pending.done()

    await first.commit()
    assert await pending == {"ok": True, "wrote": False, "rows": 0, "header_updated": False}
    await second.commit()

  async with AsyncSession(scratch_engine) as check:
    assert [r["description"] for r in await stored_rows(check, invoice_id)] == ["Konsulttid", "Resa"]


# ── finish_invoice_completion (Fortknox cases: the cron's receipt path had no TS unit case) ────────────────────────


async def insert_work(session: AsyncSession, world: World, worker_id: str, *, lease: timedelta = timedelta(minutes=3)) -> None:
  await session.execute(
    text("""
      INSERT INTO invoice_completion_work (company_id, user_id, consent_id, provider, account_key, worker_id, lease_until)
      VALUES (:c, :u, :consent, 'fortnox', 'acct', :w, :lease)
    """),
    {"c": world.company_id, "u": world.user_id, "consent": world.consent_id, "w": worker_id, "lease": datetime.now(UTC) + lease},
  )


class TestFinishInvoiceCompletion:
  async def test_writes_under_the_lease_records_a_receipt_and_replays_it_on_a_retry(self, session: AsyncSession, world: World) -> None:
    await insert_work(session, world, world.run)
    result = await complete_invoice_rows(
      session,
      company_id=world.company_id,
      invoice_id=world.invoice_id,
      rows=ROWS,
      header=HEADER,
      header_before=BEFORE,
      trail=world.trail(),
      completion_worker_id=world.run,
    )
    [event] = await events(session, world.invoice_id)
    assert result == {"status": "written", "rows": 2, "headerUpdated": True, "eventId": str(event["event_id"])}
    receipt = await session.execute(
      text("SELECT outcome, run_id, CAST(receipt AS text) FROM invoice_completion_entries WHERE invoice_id = :i"), {"i": world.invoice_id}
    )
    outcome, run_id, stored = receipt.one()
    assert (outcome, str(run_id), json.loads(stored)) == ("written", world.run, result)

    replay = await complete_invoice_rows(
      session, company_id=world.company_id, invoice_id=world.invoice_id, rows=ROWS, trail=world.trail(), completion_worker_id=world.run
    )
    assert replay == result
    assert len(await events(session, world.invoice_id)) == 1

  async def test_raises_when_the_lease_is_lost(self, session: AsyncSession, world: World) -> None:
    await insert_work(session, world, str(uuid4()))
    with pytest.raises(RuntimeError, match="Completion receipt not confirmed: INVOICE_COMPLETION_LEASE_LOST"):
      await complete_invoice_rows(
        session, company_id=world.company_id, invoice_id=world.invoice_id, rows=ROWS, trail=world.trail(), completion_worker_id=world.run
      )
    assert await stored_rows(session, world.invoice_id) == []

  async def test_records_a_failure_outcome_without_rows_and_refuses_an_unknown_one(self, session: AsyncSession, world: World) -> None:
    await insert_work(session, world, world.run)
    receipt = await finish_invoice_completion(session, world.company_id, world.run, world.invoice_id, "unmatched")
    assert receipt == {"status": "unmatched", "rows": 0, "headerUpdated": False, "eventId": None}
    other_invoice = await insert_invoice(session, world.company_id, world.user_id)
    with pytest.raises(RpcError, match="INVOICE_COMPLETION_OUTCOME_INVALID"):
      await finish_invoice_completion(session, world.company_id, world.run, other_invoice, "written")
