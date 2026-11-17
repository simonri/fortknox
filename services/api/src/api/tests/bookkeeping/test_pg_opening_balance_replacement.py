"""Port of src/lib/bookkeeping/__tests__/opening-balance-replacement.pg.test.ts (9 cases; 8 ported, 1 dropped): the
commit_opening_balance_replacement RPC, the database half of replaceOpeningBalanceEntry.

The RPC is a python_service owned by import_export (api.sie.service.commit_opening_balance_replacement), a PortStub
until import_export lands, so every case is needs_stub and runs in wave 7. Accounted ran the calls as the
`authenticated` role with JWT claims or as `service_role`; here an end-user caller runs under as_user (the DB context's
user) and the service-role path without one. A refusal is the service's RpcError with the SQL's SQLSTATE.

Dropped: "grants execution only to authenticated and service-role callers" asserted EXECUTE grants on the SQL function;
the RPC is a Python service and there are no Postgres roles or grants (PLAN 4.1 step 4, DECISIONS 2026-11-16
auth.tests.01).
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.journal_rpc import RpcError
from api.sie import service as sie
from api.tests.fixtures.pg import Seeded, as_user, insert_company_member, insert_user, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.sie.service.commit_opening_balance_replacement")]


async def seed_opening_balance(session: AsyncSession, s: Seeded, *, debit: int = 100, link: bool = True) -> tuple[str, list[dict[str, Any]]]:
  """A posted IB voucher (A-series, next number) on 1930/2010, optionally linked as the period's IB, and the
  replacement lines (1930 150 / 2010 150) as buildLineValues writes them."""
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_active)
      VALUES (:u, :c, '1930', 'Bankkonto', 1, 'asset', 'debit', true), (:u, :c, '2010', 'Eget kapital', 2, 'equity', 'credit', true)
      ON CONFLICT (company_id, account_number) DO NOTHING
    """),
    {"u": s.user_id, "c": s.company_id},
  )
  ids = dict(
    (
      await session.execute(
        text("SELECT account_number, id::text FROM chart_of_accounts WHERE company_id = :c AND account_number IN ('1930', '2010')"), {"c": s.company_id}
      )
    ).all()
  )
  old = uuid4()
  number = await session.scalar(
    text("SELECT COALESCE(max(voucher_number), 0)::int + 1 FROM journal_entries WHERE company_id = :c AND fiscal_period_id = :fp AND voucher_series = 'A'"),
    {"c": s.company_id, "fp": s.fiscal_period_id},
  )
  await session.execute(
    text("""
      INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status)
      VALUES (:id, :u, :c, :fp, :n, 'A', '2026-01-01', 'Old opening balance', 'opening_balance', 'posted')
    """),
    {"id": old, "u": s.user_id, "c": s.company_id, "fp": s.fiscal_period_id, "n": number},
  )
  await session.execute(
    text("""
      INSERT INTO journal_entry_lines (journal_entry_id, account_number, account_id, debit_amount, credit_amount, currency, dimensions, sort_order)
      VALUES (:e, '1930', CAST(:a1 AS uuid), :amt, 0, 'SEK', '{}'::jsonb, 0), (:e, '2010', CAST(:a2 AS uuid), 0, :amt, 'SEK', '{}'::jsonb, 1)
    """),
    {"e": old, "a1": ids["1930"], "a2": ids["2010"], "amt": debit},
  )
  await session.execute(
    text("""
      INSERT INTO voucher_sequences (company_id, user_id, fiscal_period_id, voucher_series, last_number) VALUES (:c, :u, :fp, 'A', :n)
      ON CONFLICT (company_id, fiscal_period_id, voucher_series) DO UPDATE SET last_number = GREATEST(voucher_sequences.last_number, :n)
    """),
    {"c": s.company_id, "u": s.user_id, "fp": s.fiscal_period_id, "n": number},
  )
  if link:
    await session.execute(
      text("UPDATE fiscal_periods SET opening_balance_entry_id = :e, opening_balances_set = true WHERE id = :fp"), {"e": old, "fp": s.fiscal_period_id}
    )
  base = {"currency": "SEK", "amount_in_currency": None, "exchange_rate": None, "tax_code": None, "dimensions": {}}
  lines = [
    {"account_number": "1930", "account_id": ids["1930"], "debit_amount": 150, "credit_amount": 0, "line_description": "IB 1930", "sort_order": 0, **base},
    {"account_number": "2010", "account_id": ids["2010"], "debit_amount": 0, "credit_amount": 150, "line_description": "IB 2010", "sort_order": 1, **base},
  ]
  return str(old), lines


async def call(session: AsyncSession, s: Seeded, old: str, user_id: UUID, lines: list[dict[str, Any]]) -> dict[str, Any]:
  rows = await sie.commit_opening_balance_replacement(
    session, s.company_id, str(s.fiscal_period_id), old, user_id, "2026-01-01", "Replacement opening balance", "A", lines
  )
  return rows[0]


async def entry_count(session: AsyncSession, s: Seeded) -> int:
  return await session.scalar(text("SELECT count(*)::int FROM journal_entries WHERE company_id = :c"), {"c": s.company_id})


async def expect_unchanged(session: AsyncSession, s: Seeded, old: str, count: int, last_number: int) -> None:
  state = (
    (
      await session.execute(
        text("""
        SELECT fp.opening_balance_entry_id::text AS pointer, fp.opening_balances_set, old.status AS old_status,
               (SELECT count(*)::int FROM journal_entries je WHERE je.company_id = :c) AS entry_count, seq.last_number
          FROM fiscal_periods fp
          JOIN journal_entries old ON old.id = CAST(:old AS uuid)
          JOIN voucher_sequences seq ON seq.company_id = :c AND seq.fiscal_period_id = fp.id AND seq.voucher_series = 'A'
         WHERE fp.id = :fp
      """),
        {"c": s.company_id, "old": old, "fp": s.fiscal_period_id},
      )
    )
    .mappings()
    .one()
  )
  assert dict(state) == {"pointer": old, "opening_balances_set": True, "old_status": "posted", "entry_count": count, "last_number": last_number}


async def member(session: AsyncSession, s: Seeded, role: str) -> UUID:
  user = await insert_user(session)
  await insert_company_member(session, s.company_id, user, role)
  return user


async def test_atomically_replaces_the_ib_for_a_member_without_a_duplicate_balance(session: AsyncSession) -> None:
  s = await seed_company(session)
  member_id = await member(session, s, "member")
  old, lines = await seed_opening_balance(session, s)
  async with as_user(session, member_id, s.company_id):
    outcome = await call(session, s, old, member_id, lines)
  ids = [old, str(outcome["new_entry_id"]), str(outcome["storno_entry_id"])]
  state = {
    r["id"]: r
    for r in (
      await session.execute(
        text(
          "SELECT id::text, status, source_type, reverses_id::text, reversed_by_id::text, user_id FROM journal_entries"
          + " WHERE id = ANY(CAST(:ids AS uuid[]))"
        ),
        {"ids": ids},
      )
    ).mappings()
  }
  assert (state[old]["status"], state[old]["reversed_by_id"]) == ("reversed", ids[2])
  assert (state[ids[1]]["status"], state[ids[1]]["source_type"], state[ids[1]]["user_id"]) == ("posted", "opening_balance", member_id)
  assert (state[ids[2]]["status"], state[ids[2]]["source_type"], state[ids[2]]["reverses_id"], state[ids[2]]["user_id"]) == ("posted", "storno", old, member_id)
  pointer = await session.scalar(text("SELECT opening_balance_entry_id::text FROM fiscal_periods WHERE id = :fp"), {"fp": s.fiscal_period_id})
  assert pointer == ids[1]
  net = (
    await session.execute(
      text("""
        SELECT l.account_number, sum(l.debit_amount - l.credit_amount)::float8 AS amount
          FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id
         WHERE e.id = ANY(CAST(:ids AS uuid[])) AND e.status IN ('posted', 'reversed')
         GROUP BY l.account_number ORDER BY l.account_number
      """),
      {"ids": ids},
    )
  ).all()
  assert [tuple(r) for r in net] == [("1930", 150), ("2010", -150)]


async def test_supports_the_service_role_sie_path_with_a_scoped_member_actor(session: AsyncSession) -> None:
  s = await seed_company(session)
  old, lines = await seed_opening_balance(session, s)
  outcome = await call(session, s, old, s.user_id, lines)
  assert outcome["new_entry_id"]
  assert outcome["storno_entry_id"]
  assert (outcome["new_voucher_number"], outcome["storno_voucher_number"]) == (2, 3)


async def test_rejects_a_viewer_before_writing_any_replacement_entries(session: AsyncSession) -> None:
  s = await seed_company(session)
  viewer = await member(session, s, "viewer")
  old, lines = await seed_opening_balance(session, s)
  before = await entry_count(session, s)
  async with as_user(session, viewer, s.company_id):
    with pytest.raises(RpcError) as raised:
      await call(session, s, old, viewer, lines)
  assert raised.value.code == "42501"
  await expect_unchanged(session, s, old, before, 1)


async def test_rejects_authenticated_and_service_role_writes_to_an_archived_company(session: AsyncSession) -> None:
  s = await seed_company(session)
  member_id = await member(session, s, "member")
  old, lines = await seed_opening_balance(session, s)
  await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": s.company_id})
  before = await entry_count(session, s)
  for as_member in (True, False):
    with pytest.raises(RpcError) as raised:
      if as_member:
        async with as_user(session, member_id, s.company_id):
          await call(session, s, old, member_id, lines)
      else:
        await call(session, s, old, member_id, lines)
    assert raised.value.code == "42501"
    await expect_unchanged(session, s, old, before, 1)


async def test_rejects_a_locked_period_before_writing_any_replacement_entries(session: AsyncSession) -> None:
  s = await seed_company(session)
  old, lines = await seed_opening_balance(session, s)
  await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :fp"), {"fp": s.fiscal_period_id})
  before = await entry_count(session, s)
  async with as_user(session, s.user_id, s.company_id):
    with pytest.raises(RpcError, match="locked/closed fiscal period"):
      await call(session, s, old, s.user_id, lines)
  await session.execute(text("UPDATE fiscal_periods SET locked_at = NULL WHERE id = :fp"), {"fp": s.fiscal_period_id})
  await expect_unchanged(session, s, old, before, 1)


async def test_rejects_a_company_lock_date_before_writing_any_replacement_entries(session: AsyncSession) -> None:
  s = await seed_company(session)
  old, lines = await seed_opening_balance(session, s)
  await session.execute(
    text("""
      INSERT INTO company_settings (user_id, company_id, bookkeeping_locked_through) VALUES (:u, :c, '2026-01-01')
      ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = EXCLUDED.bookkeeping_locked_through
    """),
    {"u": s.user_id, "c": s.company_id},
  )
  before = await entry_count(session, s)
  async with as_user(session, s.user_id, s.company_id):
    with pytest.raises(RpcError, match="Bookkeeping is locked through"):
      await call(session, s, old, s.user_id, lines)
  await session.execute(text("UPDATE company_settings SET bookkeeping_locked_through = NULL WHERE company_id = :c"), {"c": s.company_id})
  await expect_unchanged(session, s, old, before, 1)


async def test_uses_compare_and_swap_protection_when_the_period_pointer_changed(session: AsyncSession) -> None:
  s = await seed_company(session)
  old, lines = await seed_opening_balance(session, s)
  competing, _ = await seed_opening_balance(session, s, debit=125, link=False)
  await session.execute(text("UPDATE fiscal_periods SET opening_balances_set = false WHERE id = :fp"), {"fp": s.fiscal_period_id})
  await session.execute(
    text("UPDATE fiscal_periods SET opening_balance_entry_id = :e, opening_balances_set = true WHERE id = :fp"), {"e": competing, "fp": s.fiscal_period_id}
  )
  before = await entry_count(session, s)
  async with as_user(session, s.user_id, s.company_id):
    with pytest.raises(RpcError) as raised:
      await call(session, s, old, s.user_id, lines)
  assert raised.value.code == "40001"
  state = (
    (
      await session.execute(
        text("""
        SELECT fp.opening_balance_entry_id::text AS pointer, original.status AS original_status,
               (SELECT count(*)::int FROM journal_entries WHERE company_id = :c) AS entry_count
          FROM fiscal_periods fp JOIN journal_entries original ON original.id = CAST(:old AS uuid) WHERE fp.id = :fp
      """),
        {"c": s.company_id, "old": old, "fp": s.fiscal_period_id},
      )
    )
    .mappings()
    .one()
  )
  assert dict(state) == {"pointer": competing, "original_status": "posted", "entry_count": before}


async def test_rolls_back_vouchers_storno_pointer_status_and_sequence_on_a_late_failure(session: AsyncSession) -> None:
  s = await seed_company(session)
  old, lines = await seed_opening_balance(session, s)
  before = await entry_count(session, s)
  await session.execute(
    text("""
      CREATE FUNCTION pg_temp.test_fail_atomic_ib_pointer_swap() RETURNS trigger LANGUAGE plpgsql AS $trigger$
      BEGIN
        IF NEW.opening_balance_entry_id IS DISTINCT FROM OLD.opening_balance_entry_id THEN
          RAISE EXCEPTION 'forced late pointer failure';
        END IF;
        RETURN NEW;
      END;
      $trigger$
    """)
  )
  await session.execute(
    text(
      "CREATE TRIGGER test_fail_atomic_ib_pointer_swap BEFORE UPDATE ON fiscal_periods FOR EACH ROW EXECUTE FUNCTION pg_temp.test_fail_atomic_ib_pointer_swap()"
    )
  )
  async with as_user(session, s.user_id, s.company_id):
    with pytest.raises(RpcError, match="forced late pointer failure"):
      await call(session, s, old, s.user_id, lines)
  await expect_unchanged(session, s, old, before, 1)
