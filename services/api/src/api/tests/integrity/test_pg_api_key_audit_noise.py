"""Port of tests/pg/api-key-audit-noise.pg.test.ts: the api_keys audit trigger skips request telemetry and keeps
security and configuration changes.

Accounted drove the telemetry through validate_and_increment_api_key (python_service, auth). Here the two
UPDATEs that RPC makes (a fresh rate-limit window, then an increment) stand in for it: the WHEN clause of
audit_api_keys_update is what is under test.
"""

from uuid import uuid4

import pytest
from api.tests.fixtures.pg import insert_company, insert_user, step
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# The writes go through step(), so created_at, xmin is their order (see api.tests.fixtures.pg.step).
HISTORY = """
  SELECT action, old_state ->> 'name', new_state ->> 'name' FROM audit_log
  WHERE table_name = 'api_keys' AND record_id = :id ORDER BY created_at, xmin::text::bigint
"""


class TestApiKeyAuditHistory:
  async def test_skips_request_telemetry_while_retaining_security_and_configuration_changes(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    api_key_id = uuid4()
    await step(
      session,
      text("""
        INSERT INTO api_keys (id, user_id, company_id, key_hash, key_prefix, name, scopes)
        VALUES (:id, :u, :c, :hash, 'gnubok_sk_test', 'Audit test key', ARRAY['reports:read'])
      """),
      {"id": api_key_id, "u": user_id, "c": company_id, "hash": uuid4().hex},
    )

    await step(session, text("UPDATE api_keys SET request_count = 1, rate_limit_window_start = now(), last_used_at = now() WHERE id = :id"), {"id": api_key_id})
    await step(session, text("UPDATE api_keys SET request_count = request_count + 1, last_used_at = now() WHERE id = :id"), {"id": api_key_id})
    after_telemetry = await session.execute(text(HISTORY), {"id": api_key_id})
    assert [r[0] for r in after_telemetry] == ["INSERT"]

    await step(
      session,
      text("UPDATE api_keys SET name = 'Renamed audit test key', scopes = ARRAY['reports:read', 'customers:read']::text[] WHERE id = :id"),
      {"id": api_key_id},
    )
    after_change = await session.execute(text(HISTORY), {"id": api_key_id})
    assert [tuple(r) for r in after_change] == [
      ("INSERT", None, "Audit test key"),
      ("UPDATE", "Audit test key", "Renamed audit test key"),
    ]
