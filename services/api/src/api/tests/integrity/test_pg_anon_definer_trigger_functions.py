"""Port of tests/pg/anon-definer-trigger-functions.pg.test.ts (20261028041247_revoke_anon_execute_on_definer_trigger_functions.sql).

Accounted revoked EXECUTE from PUBLIC and anon on 52 SECURITY DEFINER trigger functions, left migration 017's two
enforcement functions as they were, and proved that a trigger still fires for a role that cannot EXECUTE its function.
Fortknox has no anon/authenticated/service_role roles and no grants (PLAN 4.1 step 4), so every case about a role's
EXECUTE privilege is dropped: '%s: anon and PUBLIC revoked, authenticated and service_role kept', 'refuses anon a
direct call to a revoked trigger function with 42501' and 'fires for %s' (anon, authenticated, service_role).

Kept: the half of '%s: migration 017 function left as it was' that is not a grant. Migration 017's enforcement
functions exist under their own signatures, still attached to the tables they guard.
"""

import pytest
from api.tests.fixtures.pg import scalar
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ENFORCEMENT_KEPT = {"block_document_deletion()": "document_attachments", "enforce_retention_journal_entries()": "journal_entries"}


class TestEnforcementFunctionsLeftAsTheyWere:
  @pytest.mark.parametrize("signature", ENFORCEMENT_KEPT)
  async def test_migration_017_function_left_as_it_was(self, session: AsyncSession, signature: str) -> None:
    assert await scalar(session, "SELECT to_regprocedure(:s) IS NOT NULL", s=f"public.{signature}") is True
    table = await scalar(
      session,
      """
        SELECT t.tgrelid::regclass::text FROM pg_trigger t
         WHERE t.tgfoid = to_regprocedure(:s) AND NOT t.tgisinternal AND t.tgenabled <> 'D'
      """,
      s=f"public.{signature}",
    )
    assert table == ENFORCEMENT_KEPT[signature]
