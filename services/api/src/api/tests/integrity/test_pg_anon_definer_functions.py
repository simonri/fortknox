"""Port of tests/pg/anon-definer-functions.pg.test.ts (20261026210000_revoke_anon_execute_on_definer_readers.sql).

Accounted's ratchet existed because Supabase granted EXECUTE on every public function to anon and PostgREST published
each SECURITY DEFINER reader as POST /rest/v1/rpc/<name>, reachable without signing in. Fortknox has no PostgREST, no
anon/authenticated/service_role roles and no grants (PLAN 4.1 step 4): the database is reached only through the API's
service code, the RLS helpers are api.companies.permissions (user_role_in_company stays SQL, a helper of a kept trigger)
and current_active_company_id is get_active_company_id, and the three delivery RPCs are python_service ports in
api.invoices.

Dropped under PLAN 4.1 step 4 (they assert role grants or an anon caller that cannot exist): 'leaves no non-trigger
SECURITY DEFINER function in public executable by anon', '%s: anon and PUBLIC revoked, authenticated and service_role
kept', 'refuses a direct call to a revoked helper with 42501', 'refuses an anon read of a table whose RLS policy calls
user_company_ids()' and 'still lets anon run the PostgREST pre-request hook' (no PostgREST: the statement timeouts are
api.common.db.statement_timeout).

Kept: what the revoke had to leave working, a signed-in member through the helpers, and the
trusted server path exporting delivery evidence.
"""

from uuid import uuid4

import pytest
from api.companies.active_company import get_active_company_id
from api.companies.permissions import caller_can_write_company, user_company_ids, user_is_company_admin
from api.invoices.delivery_evidence import export_invoice_delivery_evidence
from api.invoices.delivery_summaries import list_invoice_delivery_summaries
from api.tests.fixtures.pg import as_user, scalar, seed_company, set_active_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestSignedInAndServiceCallersKeepWorking:
  async def test_answers_a_member_through_the_helpers_and_the_rls_they_back(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    # list_invoice_delivery_summaries requires the active company, and the active company reads the preference first.
    await set_active_company(session, seeded.user_id, seeded.company_id)

    async with as_user(session, seeded.user_id, seeded.company_id):
      ids = await user_company_ids(session)
      active = await get_active_company_id(session, seeded.user_id)
      admin = await user_is_company_admin(session, seeded.company_id)
      writer = await caller_can_write_company(session, seeded.company_id)
      role = await scalar(session, "SELECT public.user_role_in_company(:c)", c=seeded.company_id)
      deliveries = await list_invoice_delivery_summaries(session, seeded.company_id, uuid4())

    # The companies RLS showed the member (id IN user_company_ids()): companies is not CompanyScoped, the company list
    # reads user_company_ids itself.
    assert seeded.company_id in ids
    assert active == seeded.company_id
    assert admin is True
    assert writer is True
    assert role == "owner"
    assert deliveries == []

  async def test_still_lets_the_service_path_export_delivery_evidence(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    assert await export_invoice_delivery_evidence(session, seeded.company_id) == []
