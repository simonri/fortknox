"""Port of tests/pg/definer-function-grants.pg.test.ts (20260901100000_revoke_anon_execute_on_definer_writes.sql).

Accounted's ratchet existed because Supabase granted EXECUTE on every public function to anon and PostgREST published
each as POST /rest/v1/rpc/<name>: a SECURITY DEFINER writer anon could execute was an unauthenticated cross-tenant
write. Fortknox has no PostgREST, no anon/authenticated/service_role roles and no grants (PLAN 4.1 step 4): the
database is reached only through the API's service code, and the numbering and quota RPCs are python_service ports
whose rule for a caller without a user is `app.current_user_id() IS NULL` = the trusted server path (DECISIONS
2026-11-15, api.rate_limit.inbox).

Dropped under PLAN 4.1 step 4 (they assert role grants or a caller that cannot exist): 'leaves no SECURITY DEFINER
writer in public executable by anon', '%s is unreachable for anon and authenticated', '%s keeps authenticated and
service_role but not anon', 'refuses every numbering RPC when the JWT has a role but no sub', 'leaves the
delivery-note and article counters untouched after a refusal' and 'refuses an anon-shaped caller with a role claim
but no sub'. An anon-key request has no Fortknox counterpart: a request without a user never reaches these services
with a company of its choosing.

Kept: the trusted server path still numbers (needs_stub on the invoicing and purchasing ports), and the inbox quota
refuses a signed-in non-member and counts for a member and for the server path (api.rate_limit.inbox, ported).
"""

import re
from uuid import UUID

import pytest
from api.common.db import DBContext
from api.invoices.service import generate_delivery_note_number, peek_next_invoice_number
from api.rate_limit import inbox
from api.supplier_invoices.service import get_next_arrival_number
from api.tests.fixtures.pg import as_user, scalar, seed_company
from api.tests.platform.test_rate_limits import caller_ctx, own_sessions
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

MINUTE_MAX = 30
DAY_MAX = 500


class TestNumberingRpcGuards:
  @pytest.mark.needs_stub("api.invoices.service.peek_next_invoice_number")
  @pytest.mark.needs_stub("api.supplier_invoices.service.get_next_arrival_number")
  @pytest.mark.needs_stub("api.invoices.service.generate_delivery_note_number")
  async def test_still_trusts_a_direct_database_connection_with_no_jwt_at_all(self, session: AsyncSession) -> None:
    # Service-role, cron and seed paths reach these functions without a user. They stay trusted: tightening the
    # guard must not break the numbering that runs from the API-key and MCP surfaces.
    seeded = await seed_company(session)
    await session.execute(
      text("""
        INSERT INTO company_settings (user_id, company_id, invoice_prefix, next_invoice_number)
        VALUES (:u, :c, 'F', 1)
        ON CONFLICT (company_id) DO NOTHING
      """),
      {"u": seeded.user_id, "c": seeded.company_id},
    )

    assert await peek_next_invoice_number(session, seeded.company_id, "invoice") == "F001"
    assert await get_next_arrival_number(session, seeded.company_id) == 1
    assert re.fullmatch(r"FS-\d{4}001", await generate_delivery_note_number(session, seeded.company_id))


async def _minute_count(session: AsyncSession, company_id: UUID) -> int | None:
  return await scalar(session, "SELECT count FROM inbox_rate_counters WHERE company_id = :c AND window_kind = 'minute'", c=company_id)


class TestInboxQuotaGuardMembershipRequired:
  async def test_refuses_an_authenticated_caller_who_is_not_a_member_of_the_target_company(self, session: AsyncSession) -> None:
    victim = await seed_company(session)
    outsider = await seed_company(session)

    # The shape no grant can reach: a real signed-in user of their own company, calling with someone else's company
    # id. The in-body membership check is the only thing in the way.
    with pytest.raises(inbox.QuotaUnauthorizedError, match="(?i)unauthorized"):
      async with as_user(session, outsider.user_id):
        await inbox.check_and_increment_inbox_quota(own_sessions(session), victim.company_id, MINUTE_MAX, DAY_MAX, ctx=caller_ctx(session))

  async def test_still_counts_for_a_member_and_for_the_service_path(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)

    # withUserContext rolled back: the member call runs in a savepoint that is rolled back after it.
    async with session.begin_nested() as member_call:
      async with as_user(session, seeded.user_id):
        member = await inbox.check_and_increment_inbox_quota(own_sessions(session), seeded.company_id, MINUTE_MAX, DAY_MAX, ctx=caller_ctx(session))
      await member_call.rollback()
    assert member["ok"] is True

    # The inbound-email and WhatsApp paths arrive with no user and no membership row to find, so the trusted branch has
    # to keep letting them through.
    service = await inbox.check_and_increment_inbox_quota(own_sessions(session), seeded.company_id, MINUTE_MAX, DAY_MAX, ctx=DBContext())
    assert service["ok"] is True

    # The member call rolled back while the service call stayed, so the one surviving counter row is the service
    # call's: proof it went through the upsert rather than just returning ok.
    assert await _minute_count(session, seeded.company_id) == 1
