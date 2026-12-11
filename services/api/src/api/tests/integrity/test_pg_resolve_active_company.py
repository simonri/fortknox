"""Port of tests/pg/resolve-active-company-rpc.pg.test.ts (migration 20260723161000_resolve_active_company_rpc), with
the role column of 20261012101000 asserted (tenancy.delta.08; resolve-active-company-role.pg.test.ts is tenancy.tests.03's).

resolve_active_company() is api.companies.active_company.resolve_active_company (the ungated arm of the resolver
tenancy.api.01 ported). It mirrors the JS resolution: the validated preference wins, else the earliest non-archived
membership by company_members.created_at, else None; used_fallback is true exactly when the validated preference is
absent; with no signed-in user (app.current_user_id() NULL, Accounted's service-role clients) there is no row.

- The divergence guard compared the RPC with current_active_company_id(), which RLS read. That helper is dropped
  (drop_rls_helper); what scopes a Fortknox request is get_active_company_id (RequestContext, PLAN 4.2), so the case
  asserts the two agree on the same stale-preference shape.
- dropped (1 case): "grants EXECUTE to authenticated but not anon" asserted role grants; Fortknox has no client
  database role (PLAN 4.1 step 4, DECISIONS platform.tests.01).
"""

from uuid import UUID

import pytest
from api.companies.active_company import get_active_company_id, resolve_active_company
from api.tests.fixtures.pg import as_user, insert_company, insert_company_member, insert_user, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _set_prefs(session: AsyncSession, user_id: UUID, active_company_id: UUID | None, locale: str | None = None) -> None:
  if locale is None:
    await session.execute(
      text("""
        INSERT INTO user_preferences (user_id, active_company_id) VALUES (:u, :c)
        ON CONFLICT (user_id) DO UPDATE SET active_company_id = EXCLUDED.active_company_id
      """),
      {"u": user_id, "c": active_company_id},
    )
    return
  await session.execute(
    text("""
      INSERT INTO user_preferences (user_id, active_company_id, locale) VALUES (:u, :c, :l)
      ON CONFLICT (user_id) DO UPDATE SET active_company_id = EXCLUDED.active_company_id, locale = EXCLUDED.locale
    """),
    {"u": user_id, "c": active_company_id, "l": locale},
  )


class TestResolveActiveCompany:
  async def test_resolves_a_valid_preference_with_used_fallback_false_and_the_default_locale(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await _set_prefs(session, s.user_id, s.company_id)
    async with as_user(session, s.user_id):
      row = await resolve_active_company(session)
    assert row is not None
    assert row.company_id == s.company_id
    assert row.used_fallback is False
    # locale is NOT NULL DEFAULT 'sv' (20260521120000): a prefs row always carries a locale.
    assert row.locale == "sv"
    # The caller's role in the resolved company (20261012101000).
    assert row.role == "owner"

  async def test_falls_back_to_the_first_membership_with_used_fallback_true_and_null_locale_without_a_prefs_row(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with as_user(session, s.user_id):
      row = await resolve_active_company(session)
    assert row is not None
    assert row.company_id == s.company_id
    assert row.used_fallback is True
    assert row.locale is None

  async def test_orders_the_fallback_by_company_members_created_at_not_insertion_order(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    first_inserted = await insert_company(session, user_id, name="First Inserted AB")
    backdated = await insert_company(session, user_id, name="Backdated AB")
    await insert_company_member(session, first_inserted, user_id)
    await insert_company_member(session, backdated, user_id)
    # Backdate the SECOND membership: it must win despite later insertion.
    await session.execute(
      text("UPDATE company_members SET created_at = now() - interval '1 day' WHERE company_id = :c AND user_id = :u"),
      {"c": backdated, "u": user_id},
    )
    async with as_user(session, user_id):
      row = await resolve_active_company(session)
    assert row is not None
    assert row.company_id == backdated
    assert row.used_fallback is True

  async def test_ignores_a_preference_pointing_at_an_archived_company_and_falls_back(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    archived = await insert_company(session, user_id, name="Archived AB")
    alive = await insert_company(session, user_id, name="Alive AB")
    await insert_company_member(session, archived, user_id)
    await insert_company_member(session, alive, user_id)
    await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": archived})
    await _set_prefs(session, user_id, archived)
    async with as_user(session, user_id):
      row = await resolve_active_company(session)
    assert row is not None
    assert row.company_id == alive
    assert row.used_fallback is True

  async def test_ignores_a_preference_pointing_at_a_company_the_user_is_not_a_member_of(self, session: AsyncSession) -> None:
    foreign = await seed_company(session)  # someone else's
    own = await seed_company(session)
    await _set_prefs(session, own.user_id, foreign.company_id)
    async with as_user(session, own.user_id):
      row = await resolve_active_company(session)
    assert row is not None
    assert row.company_id == own.company_id
    assert row.used_fallback is True

  async def test_returns_a_null_company_but_the_stored_locale_for_a_user_with_prefs_and_zero_memberships(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    await _set_prefs(session, user_id, None, "en")
    async with as_user(session, user_id):
      row = await resolve_active_company(session)
    assert row is not None
    assert row.company_id is None
    assert row.locale == "en"
    assert row.used_fallback is True
    assert row.role is None

  async def test_reports_the_role_of_the_membership_row_it_resolved_the_preferred_or_the_fallback(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    viewer = await insert_user(session)
    other = await insert_company(session, s.user_id, name="Other AB")
    await insert_company_member(session, other, viewer, "invoicer")
    async with as_user(session, viewer):
      fallback = await resolve_active_company(session)
    assert fallback is not None
    assert (fallback.company_id, fallback.role, fallback.used_fallback) == (other, "invoicer", True)
    await insert_company_member(session, s.company_id, viewer, "viewer")
    # The later membership, so the fallback (still the invoicer row) and the preference name different rows.
    await session.execute(
      text("UPDATE company_members SET created_at = now() + interval '1 minute' WHERE company_id = :c AND user_id = :u"),
      {"c": s.company_id, "u": viewer},
    )
    await _set_prefs(session, viewer, s.company_id)
    async with as_user(session, viewer):
      preferred = await resolve_active_company(session)
    assert preferred is not None
    assert (preferred.company_id, preferred.role, preferred.used_fallback) == (s.company_id, "viewer", False)

  async def test_returns_no_row_without_a_signed_in_user(self, session: AsyncSession) -> None:
    await seed_company(session)
    assert await resolve_active_company(session) is None

  async def test_never_diverges_from_the_company_a_request_is_scoped_to(self, session: AsyncSession) -> None:
    # Stale-pref scenario: the most divergence-prone shape (pref set, but no membership on the preferred company).
    foreign = await seed_company(session)
    own = await seed_company(session)
    await _set_prefs(session, own.user_id, foreign.company_id)
    async with as_user(session, own.user_id):
      row = await resolve_active_company(session)
      scoped = await get_active_company_id(session, own.user_id)
    assert row is not None
    assert row.company_id == scoped
