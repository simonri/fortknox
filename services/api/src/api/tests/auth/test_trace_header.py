"""Port of src/lib/supabase/__tests__/trace-header.test.ts against the migrated database.

Accounted's withTraceHeader added the trace id to PostgREST requests; the database read it as the default of
audit_log.trace_id. Here apply_trace_id writes the same header into the transaction, and the cases assert what the
audit rows record. Three cases have no counterpart (a fetch's Request input, storage/auth/edge-function URLs, the
global fetch of the moment): there is no fetch between the API and the database.
"""

import json
from uuid import UUID

import pytest
from api.auth.trace_header import TRACE_HEADER, apply_trace_id, trace_header_value
from api.tests.auth.api_key_pg import insert_api_key
from api.tests.fixtures.pg import scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
OTHER = "0af7651916cd43dd8448eb211c80319c"


async def audited_trace(session: AsyncSession, record_id: UUID) -> str | None:
  return await scalar(session, "SELECT trace_id FROM audit_log WHERE table_name = 'api_keys' AND record_id = :r ORDER BY created_at DESC LIMIT 1", r=record_id)


class TestApplyTraceId:
  async def test_passes_a_transaction_outside_any_trace_scope_through_untouched(self, session: AsyncSession) -> None:
    assert await apply_trace_id(session, None) is False
    assert await scalar(session, "SELECT current_setting('request.headers', true)") in (None, "")
    seeded = await seed_company(session)
    key_id, _ = await insert_api_key(session, seeded.user_id, seeded.company_id)
    assert await audited_trace(session, key_id) is None

  async def test_adds_the_scope_trace_id_and_keeps_the_other_headers(self, session: AsyncSession) -> None:
    await session.execute(text("SELECT set_config('request.headers', :h, true)"), {"h": json.dumps({"user-agent": "fortknox-api"})})
    assert await apply_trace_id(session, TRACE) is True
    headers = json.loads(await scalar(session, "SELECT current_setting('request.headers', true)"))
    assert headers == {"user-agent": "fortknox-api", TRACE_HEADER: TRACE}

  async def test_sends_nothing_for_a_scope_id_that_is_not_a_trace_id(self, session: AsyncSession) -> None:
    for not_one in ("", "not-a-trace", TRACE.upper(), TRACE[1:], TRACE + "0"):
      assert trace_header_value(not_one) is None
      assert await apply_trace_id(session, not_one) is False
    assert await scalar(session, "SELECT public.request_trace_id()") is None


class TestEveryAuditedRowNamesTheTrace:
  async def test_an_audited_write_carries_the_trace(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await apply_trace_id(session, TRACE)
    key_id, _ = await insert_api_key(session, seeded.user_id, seeded.company_id)
    assert await audited_trace(session, key_id) == TRACE

  async def test_names_the_trace_of_whoever_writes_at_the_time(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await apply_trace_id(session, TRACE)
    first, _ = await insert_api_key(session, seeded.user_id, seeded.company_id)
    await apply_trace_id(session, OTHER)
    second, _ = await insert_api_key(session, seeded.user_id, seeded.company_id)
    assert (await audited_trace(session, first), await audited_trace(session, second)) == (TRACE, OTHER)
