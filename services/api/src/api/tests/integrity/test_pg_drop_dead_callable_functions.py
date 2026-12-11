"""Port of tests/pg/drop-dead-callable-functions.pg.test.ts (20261012100300_drop_dead_callable_functions.sql).

Accounted dropped seven functions that had no caller left but kept EXECUTE for authenticated. Fortknox never created
them (each is a `dropped` db_objects row in the manifest), so the schema must not carry any of them, in any overload.

'neither authenticated nor anon can execute any of them' is ported without its roles: Fortknox has no
anon/authenticated roles and no grants (PLAN 4.1 step 4), so the call is made as the signed-in user's session
(app.user_id set) and as no one, and must fail with 42883 (undefined_function) either way.

'keeps ensure_user_team, the live team path' runs against the port of the RPC, api.teams.service.ensure_user_team.
"""

from uuid import UUID

import pytest
from api.teams.service import ensure_user_team
from api.tests.fixtures.pg import as_user, insert_user, refused, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

DROPPED: list[tuple[str, str]] = [
  (
    "public.reserve_voucher_range(uuid,uuid,text,integer)",
    "SELECT public.reserve_voucher_range(gen_random_uuid(), gen_random_uuid(), 'A', 10)",
  ),
  (
    "public.release_voucher_range(uuid,uuid,text,integer,integer)",
    "SELECT public.release_voucher_range(gen_random_uuid(), gen_random_uuid(), 'A', 5, 10)",
  ),
  (
    "public.list_peppol_delivery_summaries(uuid,uuid)",
    "SELECT * FROM public.list_peppol_delivery_summaries(gen_random_uuid(), gen_random_uuid())",
  ),
  ("public.create_team_with_owner(text)", "SELECT public.create_team_with_owner('Team')"),
  ("public.validate_version_chain(uuid)", "SELECT * FROM public.validate_version_chain(gen_random_uuid())"),
  ("public.company_has_capability(uuid,text)", "SELECT public.company_has_capability(gen_random_uuid(), 'ai')"),
  ("public.normalize_country_code(text)", "SELECT public.normalize_country_code('Sverige')"),
]

DROPPED_NAMES = [signature.removeprefix("public.").split("(", 1)[0] for signature, _ in DROPPED]


async def _undefined(session: AsyncSession, call: str) -> str | None:
  async with refused(session) as refusal:
    await session.execute(text(call))
  return refusal.sqlstate


class TestDeadCallableFunctionsAreGone:
  @pytest.mark.parametrize("signature", [signature for signature, _ in DROPPED])
  async def test_no_dropped_signature_resolves(self, session: AsyncSession, signature: str) -> None:
    assert await scalar(session, "SELECT to_regprocedure(:s)::text", s=signature) is None

  async def test_no_overload_of_any_dropped_name_is_left_in_public(self, session: AsyncSession) -> None:
    rows = await session.execute(
      text(
        """
          SELECT p.oid::regprocedure::text AS fn
            FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
           WHERE n.nspname = 'public'
             AND p.proname = ANY (:names)
        """
      ),
      {"names": DROPPED_NAMES},
    )
    assert rows.scalars().all() == []

  @pytest.mark.parametrize(("signature", "call"), DROPPED)
  async def test_neither_a_signed_in_user_nor_no_one_can_execute_any_of_them(self, session: AsyncSession, signature: str, call: str) -> None:
    user_id = await insert_user(session)
    async with as_user(session, user_id):
      assert await _undefined(session, call) == "42883", f"{signature} as a signed-in user"
    assert await _undefined(session, call) == "42883", f"{signature} as no one"

  async def test_keeps_ensure_user_team_the_live_team_path(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    async with as_user(session, user_id):
      team_id: UUID = await ensure_user_team(session, user_id)
      role = await scalar(session, "SELECT role FROM team_members WHERE team_id = :t AND user_id = :u", t=team_id, u=user_id)
    assert role == "owner"
