"""Port of src/lib/pending-operations/__tests__/actor-and-risk.pg.test.ts.

Schema smoke tests for the AI-native streams: the actor model and risk columns of pending_operations, audit_log's
actor columns, the idempotency_keys table (scoped uniqueness, 24h default expiry, response_status CHECK, NOT NULL
company), and pending_operations' compare-and-set claim and post-commit immutability (BFL 7 kap.) triggers.
"""

from typing import Any
from uuid import UUID

import pytest
from api.tests.fixtures.pg import refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _insert_op(session: AsyncSession, user_id: UUID, company_id: UUID, *, columns: str = "", values: str = "", **params: Any) -> UUID:
  return await scalar(
    session,
    f"""
    INSERT INTO pending_operations (user_id, company_id, operation_type, title, params, preview_data{columns})
    VALUES (:u, :c, :op, :title, CAST(:params AS jsonb), '{{}}'{values}) RETURNING id
    """,
    u=user_id,
    c=company_id,
    **{"op": "create_customer", "title": "pg-real test", "params": "{}", **params},
  )


async def _insert_status_op(session: AsyncSession, status: str, *, params: str = "{}", resolved: bool = False) -> UUID:
  s = await seed_company(session)
  return await scalar(
    session,
    f"""
    INSERT INTO pending_operations (user_id, company_id, operation_type, status, title, params, preview_data, resolved_at)
    VALUES (:u, :c, 'create_customer', :status, 'imm-test', CAST(:params AS jsonb), '{{}}', {"now()" if resolved else "NULL"}) RETURNING id
    """,
    u=s.user_id,
    c=s.company_id,
    status=status,
    params=params,
  )


class TestActorModelAndRisk:
  async def test_accepts_the_expanded_actor_type_and_risk_level_enums(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    op_id = await _insert_op(
      session, s.user_id, s.company_id, columns=", actor_type, actor_id, actor_label, risk_level", values=", 'api_key', NULL, 'Claude Desktop', 'low'"
    )
    row = (await session.execute(text("SELECT actor_type, risk_level FROM pending_operations WHERE id = :id"), {"id": op_id})).one()
    assert (row[0], row[1]) == ("api_key", "low")

  async def test_rejects_invalid_actor_type_via_check_constraint(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session, match="(?i)check constraint|actor_type"):
      await _insert_op(session, s.user_id, s.company_id, columns=", actor_type, risk_level", values=", 'martian', 'low'", title="x")

  async def test_rejects_invalid_risk_level_via_check_constraint(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session, match="(?i)check constraint|risk_level"):
      await _insert_op(session, s.user_id, s.company_id, columns=", actor_type, risk_level", values=", 'user', 'critical'", title="x")

  async def test_accepts_the_expanded_operation_type_enum(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    expanded = [
      "close_period",
      "lock_period",
      "unlock_period",
      "run_year_end",
      "set_opening_balances",
      "run_currency_revaluation",
      "explain_voucher_gap",
      "uncategorize_transaction",
      "approve_supplier_invoice",
      "credit_supplier_invoice",
      "credit_invoice",
      "convert_invoice",
      "import_sie",
      "create_voucher",
      "correct_entry",
      "reverse_entry",
      "create_supplier",
      "create_supplier_invoice_from_inbox",
      "post_annual_depreciation",
    ]
    for op in expanded:
      assert await _insert_op(session, s.user_id, s.company_id, op=op)


class TestAuditLogActorColumns:
  async def test_accepts_insert_with_actor_type_and_actor_label(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    audit_id = await scalar(
      session,
      """
      INSERT INTO audit_log (user_id, action, table_name, actor_type, actor_label, description)
      VALUES (:u, 'INSERT', 'pending_operations', 'api_key', 'Claude Desktop', 'pg-real test') RETURNING id
      """,
      u=s.user_id,
    )
    assert audit_id


INSERT_KEY = """
  INSERT INTO idempotency_keys (user_id, company_id, key, request_hash, scope, response_status, response_body)
  VALUES (:u, :c, :key, :hash, 'mcp_tool', :status, '{}')
"""


class TestIdempotencyKeys:
  async def test_enforces_unique_user_key_and_24h_default_expiry(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await session.execute(text(INSERT_KEY), {"u": s.user_id, "c": s.company_id, "key": "dup-key", "hash": "hash-1", "status": "success"})
    async with refused(session, match="(?i)duplicate key|unique"):
      await session.execute(text(INSERT_KEY), {"u": s.user_id, "c": s.company_id, "key": "dup-key", "hash": "hash-2", "status": "success"})
    hours = await scalar(
      session,
      "SELECT extract(epoch FROM expires_at - created_at) / 3600 FROM idempotency_keys WHERE user_id = :u AND key = 'dup-key'",
      u=s.user_id,
    )
    # The default ~24h gap (±1 minute, as Accounted allowed).
    assert 23.95 < float(hours) < 24.05

  async def test_rejects_invalid_response_status(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session, match="(?i)check constraint|response_status"):
      await session.execute(text(INSERT_KEY), {"u": s.user_id, "c": s.company_id, "key": "bad-status", "hash": "hash-x", "status": "maybe"})

  async def test_rejects_null_company_id(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session, match="(?i)null value|not.null"):
      await session.execute(text(INSERT_KEY), {"u": s.user_id, "c": None, "key": "k1", "hash": "h1", "status": "success"})

  async def test_allows_the_same_key_across_two_companies(self, session: AsyncSession) -> None:
    s1 = await seed_company(session)
    s2 = await seed_company(session)
    await session.execute(text(INSERT_KEY), {"u": s1.user_id, "c": s1.company_id, "key": "shared-key-abc", "hash": "h1", "status": "success"})
    # Same user and key, different company: no collision.
    await session.execute(text(INSERT_KEY), {"u": s1.user_id, "c": s2.company_id, "key": "shared-key-abc", "hash": "h2", "status": "success"})
    assert await scalar(session, "SELECT count(*) FROM idempotency_keys WHERE key = 'shared-key-abc'") == 2


class TestCasAndPostCommitImmutability:
  async def test_accepts_the_committing_transient_status(self, session: AsyncSession) -> None:
    op_id = await _insert_status_op(session, "committing")
    assert await scalar(session, "SELECT status FROM pending_operations WHERE id = :id", id=op_id) == "committing"

  async def test_cas_update_only_claims_unclaimed_rows(self, session: AsyncSession) -> None:
    op_id = await _insert_status_op(session, "pending")
    claim = text("UPDATE pending_operations SET status = 'committing' WHERE id = :id AND status = 'pending' RETURNING id")
    assert len((await session.execute(claim, {"id": op_id})).all()) == 1
    # A second claim sees 'committing' and gets no row.
    assert len((await session.execute(claim, {"id": op_id})).all()) == 0

  async def test_blocks_update_on_rows_in_terminal_status_committed(self, session: AsyncSession) -> None:
    op_id = await _insert_status_op(session, "committed", resolved=True)
    async with refused(session, match="(?i)terminal state|BFL 7"):
      await session.execute(text("UPDATE pending_operations SET title = 'tampered' WHERE id = :id"), {"id": op_id})

  async def test_blocks_update_on_rows_in_terminal_status_rejected(self, session: AsyncSession) -> None:
    op_id = await _insert_status_op(session, "rejected", resolved=True)
    async with refused(session, match="(?i)terminal state|BFL 7"):
      await session.execute(text("UPDATE pending_operations SET params = CAST(:p AS jsonb) WHERE id = :id"), {"id": op_id, "p": '{"x":1}'})

  async def test_blocks_delete_on_rows_in_terminal_status(self, session: AsyncSession) -> None:
    op_id = await _insert_status_op(session, "committed", resolved=True)
    async with refused(session, match="(?i)terminal state|BFL 7"):
      await session.execute(text("DELETE FROM pending_operations WHERE id = :id"), {"id": op_id})

  async def test_blocks_update_of_params_on_non_terminal_rows(self, session: AsyncSession) -> None:
    op_id = await _insert_status_op(session, "pending", params='{"name":"original"}')
    async with refused(session, match="(?i)frozen|underlag"):
      await session.execute(text("UPDATE pending_operations SET params = CAST(:p AS jsonb) WHERE id = :id"), {"id": op_id, "p": '{"name":"tampered"}'})

  async def test_blocks_update_of_operation_type_on_non_terminal_rows(self, session: AsyncSession) -> None:
    op_id = await _insert_status_op(session, "pending")
    async with refused(session, match="(?i)frozen"):
      await session.execute(text("UPDATE pending_operations SET operation_type = 'send_invoice' WHERE id = :id"), {"id": op_id})

  async def test_allows_committing_to_committed_transition(self, session: AsyncSession) -> None:
    op_id = await _insert_status_op(session, "committing")
    rows = (
      await session.execute(
        text("UPDATE pending_operations SET status = 'committed', resolved_at = now(), result_data = CAST(:r AS jsonb) WHERE id = :id RETURNING id"),
        {"id": op_id, "r": '{"ok":true}'},
      )
    ).all()
    assert len(rows) == 1
