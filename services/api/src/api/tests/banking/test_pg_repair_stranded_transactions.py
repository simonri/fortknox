"""Port of tests/pg/repair-stranded-transactions.pg.test.ts (5 cases; ported early by banking.script.01, its file row is
banking.tests.02's): the repair_stranded_transactions RPC (issue #2057), api.transactions.stranded_repair.

A row stranded before #1990 (is_business = true, no verifikat anchor in any of the three booking locations, not
ignored) is the only shape the repair touches. `runAsServiceRole` is the Python function called with no user in the
session context, the trusted server path; its `RAISE ... USING ERRCODE` refusals are RpcError with the same SQLSTATE.

Under PLAN 4.1 step 4 (no anon/authenticated/service_role roles, no GRANTs), 'is executable by service_role only'
becomes the Fortknox form of an operator-only RPC: no API route and no module outside the operator command reaches it.
"""

import json
from datetime import date
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.app import app as api_app
from api.tests.fixtures.pg import Line, insert_fiscal_period, insert_posted_journal_entry, insert_transaction, seed_company
from api.transactions.bank_booking_state import RpcError
from api.transactions.stranded_repair import repair_stranded_transactions
from fastapi.routing import APIRoute
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ACTOR = {"type": "user", "id": str(uuid4()), "label": "pg-real"}
_UNSET: Any = object()


async def insert_stranded(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  *,
  on: date = date(2026, 6, 1),
  category: str = "expense_office",
  is_ignored: bool = False,
  is_business: bool | None = True,
) -> UUID:
  tx = await insert_transaction(session, company_id, user_id, transaction_date=on)
  await session.execute(
    text("UPDATE transactions SET is_business = :b, category = :cat, reconciliation_method = 'manual', is_ignored = :ig WHERE id = :id"),
    {"id": tx, "b": is_business, "cat": category, "ig": is_ignored},
  )
  return tx


async def tx_state(session: AsyncSession, tx: UUID) -> dict[str, Any]:
  row = (
    (
      await session.execute(
        text("SELECT is_business, category, reconciliation_method, is_ignored, journal_entry_id FROM transactions WHERE id = :id"), {"id": tx}
      )
    )
    .mappings()
    .one()
  )
  return dict(row)


async def call_repair(session: AsyncSession, company_id: UUID | None, *, dry_run: bool, skip_locked: bool = True, actor: Any = _UNSET) -> list[dict[str, Any]]:
  return [dict(r) for r in await repair_stranded_transactions(session, company_id, dry_run, skip_locked, ACTOR if actor is _UNSET else actor, None)]


async def test_lists_only_the_stranded_shape_and_repairs_it_with_a_behandlingshistorik_record_idempotently(session: AsyncSession) -> None:
  owner = await seed_company(session)
  c, u = owner.company_id, owner.user_id

  stranded = await insert_stranded(session, c, u, category="expense_office")
  untriaged = await insert_transaction(session, c, u)
  ignored = await insert_stranded(session, c, u, is_ignored=True)
  private_row = await insert_stranded(session, c, u, is_business=False)

  entry_id = await insert_posted_journal_entry(session, owner, voucher_number=1, lines=[Line("4000", 100, 0), Line("1930", 0, 100)])
  direct = await insert_stranded(session, c, u)
  await session.execute(text("UPDATE transactions SET journal_entry_id = :e WHERE id = :id"), {"id": direct, "e": entry_id})

  via_junction = await insert_stranded(session, c, u)
  await session.execute(
    text("""INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
            VALUES (:u, :c, :t, :e, -100, 'bank_line')"""),
    {"u": u, "c": c, "t": via_junction, "e": entry_id},
  )

  # Dry run: the stranded row only, nothing written.
  dry = await call_repair(session, c, dry_run=True)
  assert [r["transaction_id"] for r in dry] == [str(stranded)]
  assert dry[0]["company_id"] == str(c)
  assert dry[0]["is_sandbox"] is False
  assert dry[0]["lock_state"] == "open"
  assert dry[0]["previous_category"] == "expense_office"
  assert dry[0]["repaired"] is False
  assert (await tx_state(session, stranded))["is_business"] is True

  # Write: the storno triple is reset, is_ignored stays, the rest untouched.
  written = await call_repair(session, c, dry_run=False)
  assert len(written) == 1
  assert written[0]["transaction_id"] == str(stranded) and written[0]["repaired"] is True
  assert await tx_state(session, stranded) == {
    "is_business": None,
    "category": None,
    "reconciliation_method": None,
    "is_ignored": False,
    "journal_entry_id": None,
  }
  assert (await tx_state(session, untriaged))["is_business"] is None
  assert (await tx_state(session, ignored))["is_business"] is True
  assert (await tx_state(session, private_row))["is_business"] is False
  assert (await tx_state(session, direct))["is_business"] is True
  assert (await tx_state(session, direct))["journal_entry_id"] == entry_id
  assert (await tx_state(session, via_junction))["is_business"] is True

  # The journal entry is untouched.
  status = (await session.execute(text("SELECT status FROM journal_entries WHERE id = :id"), {"id": entry_id})).scalar_one()
  assert status == "posted"

  # One event per repaired row, ids and the previous triple only.
  history = (
    (
      await session.execute(
        text(
          "SELECT aggregate_type, company_id, payload, actor FROM processing_history"
          + " WHERE event_type = 'BankTransactionStrandedRepaired' AND aggregate_id = :id"
        ),
        {"id": stranded},
      )
    )
    .mappings()
    .all()
  )
  assert len(history) == 1
  assert history[0]["aggregate_type"] == "BankTransaction"
  assert history[0]["company_id"] == c
  payload = history[0]["payload"] if isinstance(history[0]["payload"], dict) else json.loads(history[0]["payload"])
  assert payload["issue"] == 2057 and payload["previous"]["category"] == "expense_office"
  assert history[0]["actor"]["type"] == "user"

  # Idempotent: a second write finds nothing.
  assert await call_repair(session, c, dry_run=False) == []


async def test_names_the_lock_state_skips_locked_rows_by_default_and_resets_them_only_on_request(session: AsyncSession) -> None:
  owner = await seed_company(session)
  c, u = owner.company_id, owner.user_id
  await insert_fiscal_period(session, u, c, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), is_closed=True)
  in_closed = await insert_stranded(session, c, u, on=date(2025, 3, 10))
  in_open = await insert_stranded(session, c, u, on=date(2026, 3, 10))
  no_period = await insert_stranded(session, c, u, on=date(2020, 3, 10))

  dry = await call_repair(session, c, dry_run=True)
  by_id = {r["transaction_id"]: r["lock_state"] for r in dry}
  assert by_id[str(in_closed)] == "closed"
  assert by_id[str(in_open)] == "open"
  assert by_id[str(no_period)] == "no_period"

  # Default write: only the open row moves; closed and no-period rows stay.
  written = await call_repair(session, c, dry_run=False)
  assert [r["transaction_id"] for r in written if r["repaired"]] == [str(in_open)]
  assert (await tx_state(session, in_closed))["is_business"] is True
  assert (await tx_state(session, no_period))["is_business"] is True
  assert (await tx_state(session, in_open))["is_business"] is None

  # Explicit skip_locked = False resets the rest as well.
  forced = await call_repair(session, c, dry_run=False, skip_locked=False)
  assert sorted(r["transaction_id"] for r in forced if r["repaired"]) == sorted([str(in_closed), str(no_period)])
  assert (await tx_state(session, in_closed))["is_business"] is None
  assert (await tx_state(session, no_period))["is_business"] is None


async def test_scopes_a_write_to_one_company_and_flags_sandbox_companies(session: AsyncSession) -> None:
  a = await seed_company(session)
  b = await seed_company(session)
  await session.execute(
    text("""INSERT INTO company_settings (user_id, company_id, is_sandbox) VALUES (:u, :c, true)
            ON CONFLICT (company_id) DO UPDATE SET is_sandbox = true"""),
    {"u": b.user_id, "c": b.company_id},
  )
  row_a = await insert_stranded(session, a.company_id, a.user_id)
  row_b = await insert_stranded(session, b.company_id, b.user_id)

  everything = await call_repair(session, None, dry_run=True)
  assert next(r for r in everything if r["transaction_id"] == str(row_a))["is_sandbox"] is False
  assert next(r for r in everything if r["transaction_id"] == str(row_b))["is_sandbox"] is True

  await call_repair(session, a.company_id, dry_run=False)
  assert (await tx_state(session, row_a))["is_business"] is None
  assert (await tx_state(session, row_b))["is_business"] is True


async def test_refuses_a_write_without_a_company_id_or_without_an_actor(session: AsyncSession) -> None:
  owner = await seed_company(session)
  with pytest.raises(RpcError) as no_company:
    await call_repair(session, None, dry_run=False)
  assert no_company.value.code == "22023"
  with pytest.raises(RpcError) as no_actor:
    await call_repair(session, owner.company_id, dry_run=False, actor=None)
  assert no_actor.value.code == "22023"


async def test_is_reachable_only_from_the_operator_command(session: AsyncSession) -> None:
  # Fortknox form of 'is executable by service_role only': no route serves it and only the operator command imports it.
  assert not any("stranded" in route.path for route in api_app.routes if isinstance(route, APIRoute))
  root = Path(__file__).resolve().parents[2]
  allowed = {root / "transactions" / "stranded_repair.py", root / "cli" / "banking.py"}
  callers = [
    p for p in root.rglob("*.py") if "tests" not in p.relative_to(root).parts and p not in allowed and "stranded_repair" in p.read_text(encoding="utf-8")
  ]
  assert callers == []
  # The trusted server path itself runs (a dry run of an empty company).
  owner = await seed_company(session)
  assert await call_repair(session, owner.company_id, dry_run=True) == []
